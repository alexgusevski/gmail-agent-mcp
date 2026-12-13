"""gmail-cli: Gmail reads and mailbox maintenance from the shell.

Thin argument parsing over gmail.gmail_compact, the same functions the MCP
tools call, so text and JSON output are identical to the tools'.

    gmail-cli search  -a ops@example.org "from:jane newer_than:30d" [--threads] [--json]
    gmail-cli thread  -a ops@example.org THREAD_ID [--last-n 3] [--keep-quotes] [--json]
    gmail-cli message -a ops@example.org MESSAGE_ID [--json]
    gmail-cli attachment -a ops@example.org MESSAGE_ID att#0
    gmail-cli query   -a ops@example.org -a support@example.org -q "from:jane" \
                      --read-last-n 3 --state our_turn [--json]

Accounts need stored credentials (same env as the MCP server:
WORKSPACE_MCP_CREDENTIALS_DIR, GOOGLE_CLIENT_SECRET_PATH). Search/query use registry defaults. Also: python -m gmail.cli
"""

import argparse
import asyncio
import json
import os
import sys
from typing import List, Optional

from gmail import gmail_compact as gc, mailboxes as mb


async def get_service(account: str):
    """Service factory (tests replace this)."""
    return await gc.account_service(account, tool_name="gmail-cli")


def _default_accounts() -> List[str]:
    account = os.getenv("GMAIL_CLI_ACCOUNT") or os.getenv("USER_GOOGLE_EMAIL")
    return [account] if account else mb.defaults()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gmail-cli",
        description=__doc__.split("\n")[0],
        epilog="For triage use state=our_turn, only=humans.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p, multi=False):
        p.add_argument(
            "-a",
            "--account",
            action="append",
            help="mailbox" + (" (repeat for several)" if multi else ""),
        )
        p.add_argument("--json", action="store_true", help="JSON instead of text")

    def wait_budget(p):
        p.add_argument(
            "--wait-budget-seconds",
            type=float,
            default=45,
            help="Quota retry wait budget (default 45s)",
        )

    p = sub.add_parser("mailboxes", help="inbox capacity, aliases, and DNS status")
    p.add_argument("--json", action="store_true")
    p.add_argument(
        "--refresh",
        action="store_true",
        help="refresh send-as aliases and DNS and check warmup delivery",
    )
    p.add_argument("--details", action="store_true")
    wait_budget(p)

    p = sub.add_parser(
        "warmup-brake", help="check delivery and hold affected warmup seats"
    )
    p.add_argument(
        "--dry-run", action="store_true", help="show which seats would be held"
    )
    wait_budget(p)

    p = sub.add_parser("ignore", help="tag threads or ignore sender patterns")
    common(p)
    p.add_argument("-t", "--thread-id", action="append")
    p.add_argument("--sender", action="append")
    p.add_argument(
        "--automated",
        action="store_true",
        help="Classify senders as automated without ignoring them",
    )
    p.add_argument("--undo", action="store_true")

    p = sub.add_parser("search", help="search messages, with thread context")
    common(p, multi=True)
    p.add_argument("--only", choices=gc.ONLY_FILTERS, default="all")
    p.add_argument("--include-ignored", action="store_true")
    p.add_argument(
        "--expand-automated",
        action="store_true",
        help="Show full automated rows in text",
    )
    p.add_argument("query")
    p.add_argument("-n", "--max-results", type=int, default=10)
    p.add_argument("--threads", action="store_true", help="one row per thread")
    p.add_argument("--page-token")
    wait_budget(p)

    p = sub.add_parser("thread", help="read a thread")
    common(p)
    p.add_argument("thread_id")
    p.add_argument("--last-n", type=int)
    p.add_argument("--max-body-chars", type=int, default=gc.DEFAULT_MAX_BODY_CHARS)
    p.add_argument("--keep-quotes", action="store_true")
    p.add_argument("--no-drafts", action="store_true")

    p = sub.add_parser("message", help="read one message with its thread context")
    common(p)
    p.add_argument("message_id")
    p.add_argument("--max-body-chars", type=int, default=gc.DEFAULT_MAX_BODY_CHARS)
    p.add_argument("--keep-quotes", action="store_true")

    p = sub.add_parser("attachment", help="download a message attachment")
    p.add_argument("-a", "--account", action="append")
    p.add_argument("message_id")
    p.add_argument("selector", help="zero-based index, att#N or Gmail ID")
    p.add_argument("--return-base64", action="store_true")

    p = sub.add_parser("query", help="search + group + read in one go")
    common(p, multi=True)
    p.add_argument("--only", choices=gc.ONLY_FILTERS, default="all")
    p.add_argument("--include-ignored", action="store_true")
    p.add_argument(
        "--expand-automated",
        action="store_true",
        help="Show full automated rows in text",
    )
    p.add_argument("-q", "--query", action="append", default=[])
    p.add_argument("-t", "--thread-id", action="append", default=[])
    p.add_argument("-n", "--max-results", type=int, default=10)
    p.add_argument("--next-page")
    wait_budget(p)
    p.add_argument("--read-last-n", type=int, default=0)
    p.add_argument("--include-unreplyable", action="store_true")
    p.add_argument("--state", choices=gc.STATE_FILTERS, default="any")
    p.add_argument("--max-body-chars", type=int, default=1500)
    p.add_argument("--max-output-chars", type=int, default=gc.DEFAULT_MAX_OUTPUT_CHARS)
    p.add_argument("--keep-quotes", action="store_true")
    p.add_argument("--no-drafts", action="store_true")
    return parser


def _dump(obj) -> str:
    return json.dumps(gc.slim(obj), ensure_ascii=False)


async def run(argv: Optional[List[str]] = None) -> str:
    args = build_parser().parse_args(argv)
    if args.command == "mailboxes":
        result = await mb.overview(
            get_service, args.details, args.refresh, args.wait_budget_seconds
        )
        return (
            json.dumps(result, ensure_ascii=False)
            if args.json
            else mb.format_overview(result)
        )
    if args.command == "warmup-brake":
        return await mb.warmup_brake(
            get_service, args.dry_run, args.wait_budget_seconds
        )
    if args.command == "ignore":
        from gmail import sdk

        if args.account and len(args.account) > 1:
            raise ValueError("Use one mailbox for thread labels")
        return json.dumps(
            await sdk.aignore(
                args.thread_id,
                args.sender,
                account=args.account[0] if args.account else None,
                undo=args.undo,
                automated=args.automated,
            )
        )
    accounts = args.account or (
        mb.defaults() if args.command in ("query", "search") else _default_accounts()
    )
    if not accounts:
        raise SystemExit("gmail-cli: pass -a ACCOUNT or enable a default mailbox")
    account = accounts[0]

    if args.command == "query":
        return await gc.query(
            get_service,
            accounts,
            args.query,
            args.thread_id,
            max_results=args.max_results,
            include_ignored=args.include_ignored,
            read_last_n=args.read_last_n,
            state=args.state,
            only=args.only,
            include_unreplyable=args.include_unreplyable,
            expand_automated=args.expand_automated,
            next_page=args.next_page,
            wait_budget_seconds=args.wait_budget_seconds,
            include_drafts=not args.no_drafts,
            keep_quotes=args.keep_quotes,
            max_body_chars=args.max_body_chars,
            max_output_chars=args.max_output_chars,
            output="json" if args.json else "text",
        )

    if args.command == "search":
        result = await gc.search_many(
            get_service,
            accounts,
            args.query,
            args.max_results,
            args.page_token,
            args.include_ignored,
            args.wait_budget_seconds,
            only=args.only,
        )
        if args.json:
            return _dump(result)
        return gc.format_search(
            result, group_by_thread=args.threads, expand_automated=args.expand_automated
        )

    service = await get_service(account)
    if args.command == "attachment":
        from gmail.gmail_tools import _download_attachment

        selector = args.selector
        return await _download_attachment(
            service,
            args.message_id,
            f"att#{selector}" if selector.isdecimal() else selector,
            args.return_base64,
            account=account,
        )
    if args.command == "thread":
        view = await gc.read_thread(
            service, account, args.thread_id, keep_quotes=args.keep_quotes
        )
        if args.json:
            return _dump(view)
        return gc.format_thread(
            view, args.last_n, args.max_body_chars, not args.no_drafts
        )

    # message: find its thread, then render that one message with context
    view, msg = await gc.read_message(
        service, account, args.message_id, keep_quotes=args.keep_quotes
    )
    if msg is None:
        raise SystemExit(f"gmail-cli: message {args.message_id} not in its thread")
    context = gc.format_message_context(view, args.message_id)
    if args.json:
        return _dump({"context": context, "message": msg})
    return context + "\n" + gc.format_message_block(msg, view, args.max_body_chars)


def _configure_logging() -> None:
    import logging

    # Auth/discovery INFO lines are noise for scripts; GMAIL_CLI_DEBUG=1 brings them back.
    debug = os.environ.get("GMAIL_CLI_DEBUG")
    logging.basicConfig(level=logging.INFO if debug else logging.WARNING, force=True)
    for name in ("auth", "googleapiclient", "core"):
        logging.getLogger(name).setLevel(logging.INFO if debug else logging.ERROR)


def main(argv: Optional[List[str]] = None) -> int:
    _configure_logging()
    try:
        print(asyncio.run(run(argv)))
    except ValueError as error:
        print(f"gmail-cli: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
