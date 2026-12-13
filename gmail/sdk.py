"""Gmail scripting (read-only except ignore tags and local registry refresh) with plain Python views and compact text output.

For triage use state=our_turn, only=humans.
Use search(), thread(), message(), query(), and drafts() from synchronous code.
In async code, use their a-prefixed twins and await gather() for bounded fan-out.
Run a script with python -m gmail.sdk script.py or python -m gmail.sdk -c 'code'.
"""

import argparse
import asyncio
import json
import sys
import tokenize
from collections import defaultdict
from contextlib import AsyncExitStack, asynccontextmanager
from functools import wraps
from pathlib import Path
from threading import Lock

from gmail import gmail_compact as _gc, mailboxes as _mb
from gmail.mailbox_io import execute as _execute, mailbox_slot as _slot

__all__ = [
    "mailboxes",
    "amailboxes",
    "ignore",
    "aignore",
    "search",
    "thread",
    "message",
    "attachment",
    "query",
    "drafts",
    "render",
    "asearch",
    "athread",
    "amessage",
    "aattachment",
    "aquery",
    "adrafts",
    "gather",
]

_CONCURRENCY = 4
_idle_services = defaultdict(list)
_idle_lock = Lock()


def _account(account):
    if account is not None:
        return account.strip().lower()
    defaults = _mb.defaults()
    if not defaults:
        raise ValueError("Specify an account or enable a default mailbox")
    return defaults[0]


@asynccontextmanager
async def _service(account):
    # Each operation has exclusive use of its httplib2 transport while requests
    # run in worker threads. Idle clients can be reused across event loops.
    with _idle_lock:
        idle = _idle_services[account]
        service = idle.pop() if idle else None
    if service is None:
        service = await _gc.account_service(account, tool_name="gmail-py")

    # Only recycle completed operations. A cancelled to_thread may still be running.
    yield service
    with _idle_lock:
        if len(idle) < _CONCURRENCY:
            idle.append(service)
            return
    service.close()


@asynccontextmanager
async def _services():
    async with AsyncExitStack() as stack:
        services = {}

        async def get_service(account):
            if account not in services:
                services[account] = await stack.enter_async_context(_service(account))
            return services[account]

        yield get_service


async def amailboxes(details=False, refresh=False, wait_budget_seconds=45):
    """Get inbox capacity and DNS status. Refresh saves aliases and public DNS checks."""
    async with _services() as get_service:
        return await _mb.overview(get_service, details, refresh, wait_budget_seconds)


async def aignore(
    thread_ids=None, senders=None, *, account=None, undo=False, automated=False
):
    """Tag threads in one mailbox or edit global sender patterns."""
    if isinstance(thread_ids, str):
        thread_ids = [thread_ids]
    if isinstance(senders, str):
        senders = [senders]
    if thread_ids and automated:
        raise ValueError("automated accepts sender patterns only")
    if thread_ids and not account:
        raise ValueError("Specify account for thread labels")
    async with _slot():
        service = (
            await _gc.account_service(
                _account(account), tool_name="gmail_ignore", modify=True
            )
            if thread_ids
            else None
        )
        try:
            return await _mb.ignore(
                service, thread_ids, senders, undo, automated=automated
            )
        finally:
            if service is not None:
                service.close()


async def asearch(
    query,
    account=None,
    max_results=10,
    threads=False,
    page_token=None,
    *,
    accounts=None,
    include_ignored=False,
    wait_budget_seconds=45,
    expand_automated=False,
    only="all",
):
    """One page per default mailbox. Use account for a single page token."""
    if account is not None and accounts is not None:
        raise ValueError("Use account or accounts")
    if account is not None:
        accounts = [account]
    if isinstance(accounts, str):
        accounts = [accounts]
    async with _services() as get_service:
        result = await _gc.search_many(
            get_service,
            [_account(a) for a in accounts] if accounts is not None else None,
            query,
            max_results,
            page_token,
            include_ignored,
            wait_budget_seconds,
            only=only,
        )
    return {**result, "group_by_thread": threads, "expand_automated": expand_automated}


async def athread(
    thread_id,
    account=None,
    last_n=None,
    keep_quotes=False,
    max_body_chars=_gc.DEFAULT_MAX_BODY_CHARS,
    include_drafts=True,
):
    """Read a thread and its reply state, with selected messages oldest first."""
    account = _account(account)
    async with _slot(), _service(account) as service:
        view = await _gc.read_thread(
            service, account, thread_id, keep_quotes=keep_quotes
        )
    return _gc.limit_thread(view, last_n, max_body_chars, include_drafts)


async def amessage(message_id, account=None):
    """Read one message with its position and reply state in the thread."""
    account = _account(account)
    async with _slot(), _service(account) as service:
        view, msg = await _gc.read_message(service, account, message_id)
    if msg is None:
        raise ValueError(f"Message {message_id} not in its thread")
    return {
        "account": account,
        "subject": view["subject"],
        "context": _gc.format_message_context(view, message_id),
        "message": msg,
    }


async def aattachment(
    message_id,
    attachment_index=None,
    account=None,
    *,
    attachment_id=None,
    return_base64=False,
):
    """Download by zero-based index, att#N handle or Gmail ID. Returns MCP text."""
    from gmail.gmail_tools import _download_attachment

    if isinstance(attachment_index, str):
        if attachment_id is not None:
            raise ValueError("Specify one attachment selector")
        attachment_id, attachment_index = attachment_index, None
    account = _account(account)
    async with _slot(), _service(account) as service:
        return await _download_attachment(
            service,
            message_id,
            attachment_id,
            return_base64,
            attachment_index,
            account=account,
        )


async def aquery(
    queries=None,
    accounts=None,
    max_results=10,
    read_last_n=0,
    state="any",
    *,
    thread_ids=None,
    include_drafts=True,
    keep_quotes=False,
    max_body_chars=1500,
    max_output_chars=_gc.DEFAULT_MAX_OUTPUT_CHARS,
    cross_check=True,
    all_pages=False,
    include_ignored=False,
    include_unreplyable=False,
    next_page=None,
    wait_budget_seconds=45,
    expand_automated=False,
    only="all",
):
    """Search and/or read thread ids across accounts, newest activity first.

    Returns a plan result with threads, matched count, and account errors.
    read_last_n=0 returns metadata. all_pages=True makes max_results a page size.
    max_output_chars limits render() output only.
    """
    accounts = _mb.defaults() if accounts is None else accounts
    accounts = [
        _account(a) for a in ([accounts] if isinstance(accounts, str) else accounts)
    ]
    queries = [queries] if isinstance(queries, str) else queries
    thread_ids = [thread_ids] if isinstance(thread_ids, str) else thread_ids

    async with _services() as get_service:
        result = await _gc.run_query(
            get_service,
            accounts,
            queries,
            thread_ids,
            max_results=max_results,
            read_last_n=read_last_n,
            state=state,
            only=only,
            keep_quotes=keep_quotes,
            cross_check=cross_check,
            all_pages=all_pages,
            include_ignored=include_ignored,
            include_unreplyable=include_unreplyable,
            next_page=next_page,
            wait_budget_seconds=wait_budget_seconds,
        )
    if read_last_n > 0 or not include_drafts:
        result["threads"] = [
            _gc.limit_thread(view, read_last_n, max_body_chars, include_drafts)
            for view in result["threads"]
        ]
    return {
        **result,
        "expand_automated": expand_automated,
        "read_last_n": read_last_n,
        "max_output_chars": max_output_chars,
    }


async def adrafts(account=None, query=None, *, max_results=50, page_token=None):
    """List draft ids and message/thread references. Follow nextPageToken for more."""
    params = {"userId": "me", "maxResults": max_results}
    if query:
        params["q"] = query
    if page_token:
        params["pageToken"] = page_token
    account = _account(account)
    async with _slot(account), _service(account) as service:
        return await _execute(lambda: service.users().drafts().list(**params))


def render(view_or_list):
    """Render a view or list using the shared compact formatters."""
    view = view_or_list
    if isinstance(view, list):
        return "\n".join(render(item) for item in view)
    if "mailboxes" in view:
        return _mb.format_overview(view)
    if "queries" in view:
        return _gc.format_query(
            view,
            expand_automated=view.get("expand_automated", False),
            read_last_n=view.get("read_last_n", 0),
            max_output_chars=view.get("max_output_chars", _gc.DEFAULT_MAX_OUTPUT_CHARS),
            max_body_chars=0,
        )
    if "query" in view:
        return _gc.format_search(
            view,
            group_by_thread=view.get("group_by_thread", False),
            expand_automated=view.get("expand_automated", False),
        )
    if "message" in view:
        return view["context"] + "\n" + _gc.format_message_block(view["message"], view)
    if "thread_id" in view:
        return _gc.format_thread(view, max_body_chars=0)
    return json.dumps(view, ensure_ascii=False)


async def gather(*coros):
    """Await up to four calls at a time. Errors become {error, type} dicts.

    Results stay in input order. Cancellation propagates to the callers.
    """
    pending = iter(enumerate(coros))
    results = [None] * len(coros)

    async def worker():
        for index, coro in pending:
            try:
                results[index] = await coro
            except Exception as error:
                results[index] = {"error": str(error), "type": type(error).__name__}

    workers = [
        asyncio.create_task(worker()) for _ in range(min(len(coros), _CONCURRENCY))
    ]
    try:
        await asyncio.gather(*workers)
    except BaseException:
        for _, coro in pending:
            coro.close()
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        raise
    return results


def _sync(function):
    @wraps(function)
    def run(*args, **kwargs):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise RuntimeError(f"Use await {function.__name__}() inside an event loop")
        return asyncio.run(function(*args, **kwargs))

    run.__name__ = run.__qualname__ = function.__name__[1:]
    return run


mailboxes = _sync(amailboxes)
ignore = _sync(aignore)
search = _sync(asearch)
thread = _sync(athread)
message = _sync(amessage)
attachment = _sync(aattachment)
query = _sync(aquery)
drafts = _sync(adrafts)


def main(argv=None):
    """Run a Python file or snippet with the SDK's public API in scope."""
    from gmail.cli import _configure_logging

    args = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(
        prog="gmail-py", usage="%(prog)s [-c code | script.py] [args ...]"
    )
    parser.add_argument("-c", metavar="code", help="execute Python code")
    parser.add_argument("script", nargs="?", help="Python script to execute")
    count = 2 if args[:1] == ["-c"] else 1
    options = parser.parse_args(args[:count])
    namespace = {name: globals()[name] for name in __all__}
    namespace["__name__"] = "__main__"
    script_path = sys.path
    if options.c is not None:
        source, filename, arg0 = options.c, "<string>", "-c"
    elif options.script is not None:
        path = Path(options.script).absolute()
        filename, arg0 = str(path), options.script
        with tokenize.open(filename) as source_file:
            source = source_file.read()
        namespace["__file__"] = filename
        script_path = [str(path.parent), *sys.path]
    else:
        parser.error("provide a script or -c code")

    _configure_logging()
    old_argv, old_path = sys.argv, sys.path
    try:
        sys.argv, sys.path = [arg0, *args[count:]], script_path
        exec(compile(source, filename, "exec"), namespace)
    finally:
        sys.argv, sys.path = old_argv, old_path
    return 0


if __name__ == "__main__":
    sys.exit(main())
