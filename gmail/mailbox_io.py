"""Bound Gmail fan-out across callers, including separate gmail-py event loops."""

import asyncio
import fcntl
import hashlib
import json
import math
import os
import random
import time
from collections import deque
from concurrent.futures import Future
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from email.utils import parsedate_to_datetime
from pathlib import Path
from threading import Lock

from googleapiclient.errors import HttpError

from gmail.gmail_helpers import (
    _http_error_status,
    _is_retryable_error,
    _is_quota_or_rate_limit_error,
)

_lock = Lock()
_waiting = deque()
_available = 4


def _release():
    global _available
    with _lock:
        while _waiting:
            waiter = _waiting.popleft()
            if waiter.set_running_or_notify_cancel():
                waiter.set_result(None)
                return
        _available += 1


@asynccontextmanager
async def mailbox_slot(account=None):
    global _available
    waiter = None
    with _lock:
        if _available:
            _available -= 1
        else:
            waiter = Future()
            _waiting.append(waiter)
    if waiter is not None:
        try:
            await asyncio.wrap_future(waiter)
        except asyncio.CancelledError:
            if not waiter.cancel():
                _release()
            raise
    token = _account.set(account or _account.get())
    try:
        yield
    finally:
        _account.reset(token)
        _release()


# Gmail read costs. A batch is charged for each subrequest.
MESSAGE = 5  # messages.list, messages.get, messages.attachments.get
THREAD = 10
_account = ContextVar("gmail_read_account", default=None)


@contextmanager
def _ledger(account):
    """Serialize reservations and quota feedback across SDK and MCP processes."""
    directory = Path(
        os.getenv("GMAIL_QUOTA_DIR", "~/.local/share/workspace-mcp/quota-v2")
    ).expanduser()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = hashlib.sha256(account.strip().lower().encode()).hexdigest()
    with (directory / key).open("a+") as ledger:
        fcntl.flock(ledger, fcntl.LOCK_EX)
        ledger.seek(0)
        state = json.loads(ledger.read() or "{}")
        if isinstance(state, (int, float)):  # previous units-only ledger
            state = {"units": state}
        yield state
        ledger.seek(0)
        ledger.truncate()
        json.dump(state, ledger)
        ledger.flush()


def _slow_down(account):
    with _ledger(account) as state:
        state["slow_until"] = time.time() + 60
        if state.get("recent"):
            state["next"] = max(
                state["next"], state["recent"][-1] + 2 / _request_rate()
            )


def _request_rate():
    rate = float(os.getenv("GMAIL_REQUESTS_PER_SECOND", "4"))
    if not math.isfinite(rate) or rate <= 0:
        raise ValueError("GMAIL_REQUESTS_PER_SECOND must be positive and finite")
    return rate


def batch_size():
    return max(1, min(10, int(_request_rate())))


def _reserve(account, units, requests=1):
    """Charge both Gmail units (195/s, burst 300) and individual queries.
    Space singles evenly and keep a rolling second of batch dispatches so a
    short batch cannot be followed immediately by a full one.
    """
    with _ledger(account) as state:
        now = time.time()
        rate = _request_rate()
        if now < state.get("slow_until", 0):
            rate /= 2
        finish = max(state.get("units", 0), now) + units / 195
        send = max(now, finish - 300 / 195, state.get("next", 0))
        recent = state.get("recent", [])
        capacity = max(1, int(rate))
        # Previous reservations may occupy only the spare slots.
        spare = max(0, capacity - requests)
        if len(recent) > spare:
            send = max(send, recent[-spare - 1] + 1)
        state.update(
            units=finish,
            next=send + requests / rate,
            recent=([t for t in recent if t > send - 1] + [send] * requests)[
                -capacity:
            ],
        )
        return send - now


async def pace(units, account=None, requests=1):
    account = account or _account.get()
    if account and units:
        delay = await asyncio.to_thread(_reserve, account, units, requests)
        if delay:
            await asyncio.sleep(delay)


class RetryBudget:
    """A call shares one deadline from its first quota failure across all tasks."""

    def __init__(self, seconds):
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError("wait_budget_seconds must be nonnegative and finite")
        self.seconds = seconds
        self.deadline = None
        self.waited = {}
        self.exhausted = set()

    async def backoff(self, account, error, attempt, elapsed=0):
        now = time.monotonic()
        if self.deadline is None:
            self.deadline = now + self.seconds
        remaining = min(self.deadline - now, self.seconds - self.waited.get(account, 0))
        minimum = retry_after(error, elapsed)
        if remaining <= 0 or minimum > remaining:
            self.exhausted.add(account)
            raise error
        # A final attempt can use the last of the budget, but never cut
        # Retry-After short. Concurrent mailbox sleeps overlap in wall time.
        delay = max(0, 2 ** min(attempt, 5) - elapsed, minimum)
        delay = min(delay + random.uniform(0, 0.5), remaining)
        self.waited[account] = self.waited.get(account, 0) + delay
        await asyncio.sleep(delay)


_budget = ContextVar("gmail_retry_budget", default=None)


@contextmanager
def retry_budget(seconds):
    token = _budget.set(RetryBudget(seconds))
    try:
        yield
    finally:
        _budget.reset(token)


def rate_limited(error):
    return isinstance(error, HttpError) and (
        _http_error_status(error) == 429
        or (_http_error_status(error) == 403 and _is_quota_or_rate_limit_error(error))
    )


def retry_after(error, elapsed=0):
    headers = getattr(error, "resp", {})
    if not hasattr(headers, "get"):
        return 0
    value = headers.get("retry-after") or headers.get("Retry-After")
    if not value:
        return 0
    try:
        return max(0, int(value) - elapsed)
    except (ValueError, TypeError):
        try:
            return max(
                0, math.ceil(parsedate_to_datetime(value).timestamp() - time.time())
            )
        except (TypeError, ValueError, OverflowError):
            return 0


def failure(account, error):
    if rate_limited(error):
        return (
            f"INCOMPLETE: {account} rate-limited, retry in ~{retry_after(error) or 60}s"
        )
    return f"{account}: {type(error).__name__}: {error}"


def error_lines(errors):
    banners = [e for e in errors if e.startswith("INCOMPLETE:")]
    return banners + [f"ERROR {e}" for e in errors if not e.startswith("INCOMPLETE:")]


async def execute(
    build,
    *,
    batch_error=None,
    account=None,
    units=MESSAGE,
    max_retries=5,
    batch_time=None,
):
    """Retry idempotent reads. A failed batch item already used one attempt."""
    started = time.monotonic()
    waited = 0
    account = account or _account.get()
    budget = _budget.get()
    attempt = 0
    while True:
        try:
            if attempt == 0 and batch_error is not None:
                raise batch_error
            await pace(units, account)
            return await asyncio.to_thread(build().execute)
        except Exception as error:
            if not _is_retryable_error(error):
                raise
            limited = rate_limited(error)
            if limited and account:
                await asyncio.to_thread(_slow_down, account)
            elapsed = (
                started - batch_time if not attempt and batch_time is not None else 0
            )
            if limited and budget:
                await budget.backoff(account, error, attempt, elapsed)
            else:
                if attempt >= max_retries:
                    raise
                delay = max(
                    0,
                    max(2**attempt - elapsed, retry_after(error, elapsed))
                    + random.uniform(0, 0.5),
                )
                if max(waited, time.monotonic() - started) + delay > 60:
                    raise
                if delay:
                    await asyncio.sleep(delay)
                    waited += delay
            attempt += 1


async def read_batch(
    service,
    ids,
    build,
    *,
    account=None,
    units=MESSAGE,
    retry_missing=True,
    single=False,
):
    """Retry only missing/transient items. Keep successful callbacks even on transport errors."""
    results = {}

    def collect(key, response, error):
        results[key] = {"data": response, "error": error}

    ids = list(dict.fromkeys(ids))
    if single and len(ids) == 1:
        key = ids[0]
        try:
            collect(
                key,
                await execute(lambda: build(key), account=account, units=units),
                None,
            )
        except Exception as error:
            collect(key, None, error)
        return results
    try:
        batch = service.new_batch_http_request(callback=collect)
        for key in ids:
            batch.add(build(key), request_id=key)
        await pace(units * len(ids), account, len(ids))
        await asyncio.to_thread(batch.execute)
        if not retry_missing:
            for key in ids:
                results.setdefault(key, {"data": None, "error": None})
    except Exception as error:
        if isinstance(error, HttpError):
            for key in ids:
                results.setdefault(key, {"data": None, "error": error})

    batch_time = time.monotonic()
    exhausted = None
    for key in ids:
        item = results.get(key)
        if item and not _is_retryable_error(item["error"]):
            continue
        if exhausted:
            collect(key, None, exhausted)
            continue
        try:
            data = await execute(
                lambda: build(key),
                account=account,
                units=units,
                batch_error=item["error"] if item else None,
                batch_time=batch_time if item else None,
            )
            collect(key, data, None)
        except Exception as error:
            collect(key, None, error)
            if rate_limited(error):
                exhausted = error
    return results


async def run_mailbox(account, operation):
    """Catch quota failures outside execute(), e.g. during service setup."""
    budget = _budget.get()
    attempt = 0
    while True:
        try:
            async with mailbox_slot(account):
                return await operation(account)
        except HttpError as error:
            if not budget or account in budget.exhausted or not rate_limited(error):
                raise
            await asyncio.to_thread(_slow_down, account)
            await budget.backoff(account, error, attempt)
            attempt += 1


async def across(accounts, operation):
    """Return successful values in input order plus mailbox-scoped errors."""

    async def run(account):
        try:
            return await run_mailbox(account, operation)
        except Exception as error:
            return error

    accounts = list(dict.fromkeys(accounts))
    results = await asyncio.gather(*(run(a) for a in accounts))
    good, errors = {}, []
    for account, result in zip(accounts, results):
        if isinstance(result, Exception):
            errors.append(failure(account, result))
        else:
            good[account] = result
    return good, errors
