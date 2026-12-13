"""Domain quotas, mailbox warmup and Workspace limits for Gmail sends."""

import asyncio
import fcntl
import json
import os
import sqlite3
import stat
import tempfile
from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from email.utils import getaddresses
from pathlib import Path
from time import monotonic, time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastmcp.exceptions import ToolError
from googleapiclient.errors import HttpError

from auth.credential_store import LocalDirectoryCredentialStore
from auth.google_auth import (
    build_google_service,
    get_default_credentials_dir,
    recycling,
)
from gmail.mailbox_io import MESSAGE, batch_size, execute, pace
from gmail.gmail_helpers import (
    AmbiguousGmailSendError,
    _fetch_with_retry,
    _get_send_as_entries,
    _send_as_entry_is_usable,
)

DEFAULT_CAPS_FILE = "~/.local/share/workspace-mcp/caps.json"
RECIPIENT_HEADERS = ("To", "Cc", "Bcc")
CAPS_TTL = 60
WORKSPACE_WINDOW = 24 * 3600
CAPS_METADATA = {
    "window_hours",
    "timezone",
    "workspace_messages_24h",
    "default",
    "domains",
    "exempt",
}

# Optional mailbox warmup uses this schedule unless the registry supplies a ramp.
# Per-domain caps apply independently.
DEFAULT_WARMUP_RAMP = tuple(
    (day, cold, 15 if day <= 20 else 30)
    for day, cold in enumerate(
        (
            0,
            0,
            1,
            2,
            3,
            3,
            4,
            5,
            5,
            0,
            3,
            4,
            5,
            5,
            0,
            5,
            5,
            6,
            7,
            8,
            8,
            9,
            10,
            10,
            11,
            11,
            12,
            14,
            15,
            15,
        ),
        1,
    )
)


@dataclass(frozen=True)
class SendCaps:
    window_hours: int = 24
    default: tuple[int, int] = (20, 60)
    domains: dict[str, tuple[int, int]] = field(default_factory=dict)
    exempt: frozenset[str] = frozenset()
    source: str = "Built-in defaults"
    timezone: ZoneInfo = ZoneInfo("UTC")
    workspace_messages_24h: int = 2000
    dns: dict[str, dict] = field(default_factory=dict)

    def limits(self, domain: str) -> tuple[int, int]:
        return self.domains.get(domain, self.default)


_loaded_caps = None


@dataclass(frozen=True)
class WarmupHold:
    day: int
    reason: str
    since: date


@dataclass(frozen=True)
class Warmup:
    start_date: date
    ramp: tuple[tuple[int, int, int], ...] | None = None
    weekends: bool = False
    hold: WarmupHold | None = None

    def day(self, today):
        elapsed = (today - self.start_date).days + 1
        if elapsed <= 0:
            return 0
        if self.weekends:
            return elapsed
        weeks, extra = divmod(elapsed, 7)
        start_weekday = self.start_date.weekday()
        return weeks * 5 + sum((start_weekday + i) % 7 < 5 for i in range(extra))

    def limits(self, today):
        day = self.day(today)
        if self.hold is not None:
            day = min(day, self.hold.day)
        ramp_day = day
        if self.ramp is None and not self.weekends and self.start_date.weekday() < 5:
            # Skip elapsed slots in the plan's first Mon–Fri week on a midweek
            # start. The displayed warmup day still counts from start_date.
            ramp_day += self.start_date.weekday()
        _, cold, total = next(
            step
            for step in reversed(self.ramp or DEFAULT_WARMUP_RAMP)
            if step[0] <= max(1, ramp_day)
        )
        return (cold if day and (self.weekends or today.weekday() < 5) else 0), total


def _warmup_date(value, field):
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError(f"Expected a YYYY-MM-DD warmup {field}")
    return parsed


def _parse_warmup_hold(data):
    if not isinstance(data, dict):
        raise ValueError("Expected a warmup hold object")
    reason = data["reason"]
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("Expected a nonempty warmup hold reason")
    return WarmupHold(
        _integer(data["day"]), reason, _warmup_date(data["since"], "hold since")
    )


def parse_warmup(data):
    if data is None:
        return None
    start = _warmup_date(data["start_date"], "start_date")
    weekends = bool(data.get("weekends", False))
    hold = _parse_warmup_hold(data["hold"]) if "hold" in data else None
    if "ramp" not in data:
        return Warmup(start, None, weekends, hold)
    ramp = tuple(
        (_integer(step["from_day"], 1), _integer(step["cold"]), _integer(step["total"]))
        for step in data["ramp"]
    )
    if (
        not ramp
        or ramp[0][0] != 1
        or any(a[0] >= b[0] for a, b in zip(ramp, ramp[1:]))
        or any(cold > total for _, cold, total in ramp)
    ):
        raise ValueError(
            "Warmup ramp needs increasing days starting at 1 and cold <= total"
        )
    return Warmup(start, ramp, weekends, hold)


@dataclass(frozen=True)
class MailboxQuota:
    """Inputs for a single mailbox and From domain at one point in time."""

    policy: SendCaps
    warmup: Warmup | None = None
    workspace_sent: int = 0
    domain_sent: int = 0
    daily_sent: int = 0
    daily_cold: int = 0


def effective_cap(mailbox: MailboxQuota, from_domain: str, now: datetime) -> dict:
    """Return the remaining cold and total capacity given a mailbox's policy and usage."""
    policy = mailbox.policy
    domain = from_domain.strip().lower()
    workspace = max(0, policy.workspace_messages_24h - mailbox.workspace_sent)
    cold = total = workspace
    reason = "workspace_limit" if not workspace else None
    if domain not in policy.exempt:
        domain_cold, domain_total = policy.limits(domain)
        cold = min(cold, domain_cold - mailbox.domain_sent)
        total = min(total, domain_total - mailbox.domain_sent)
    if mailbox.warmup is not None:
        today = now.astimezone(policy.timezone).date()
        ramp_cold, ramp_total = mailbox.warmup.limits(today)
        cold = min(cold, ramp_cold - mailbox.daily_cold)
        total = min(total, ramp_total - mailbox.daily_sent)
        if not mailbox.warmup.day(today):
            reason = reason or "warmup_not_started"
        elif today.weekday() >= 5 and not mailbox.warmup.weekends:
            reason = reason or "warmup_weekend"
    # Preserve sends on legacy registries. Adding DNS data or opting an inbox
    # into warmup requires verified DNS for subsequent cold sends.
    dns = policy.dns.get(domain, {})
    if (policy.dns or mailbox.warmup) and any(
        dns.get(record) != "pass" for record in ("spf", "dkim", "dmarc")
    ):
        cold, reason = 0, "dns_not_ready"
    total = max(0, total)
    return {"cold": max(0, min(cold, total)), "total": total, "reason": reason}


def _integer(value, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError("Expected an integer")
    return value


def _limits(value):
    if isinstance(value, dict):
        cold = _integer(value["cold"])
        return cold, _integer(value.get("reply", 3 * cold))
    cold = _integer(value)
    return cold, 3 * cold


def _domain(value):
    if not isinstance(value, str) or not value.strip() or "@" in value:
        raise ValueError("Expected a domain name")
    return value.strip().lower()


def caps_path():
    return Path(os.getenv("GMAIL_SEND_CAPS_FILE", DEFAULT_CAPS_FILE)).expanduser()


def _domain_entries(data):
    return (
        data["domains"]
        if "domains" in data
        else {name: value for name, value in data.items() if name not in CAPS_METADATA}
    )


def load_send_caps() -> SendCaps:
    global _loaded_caps
    path = caps_path()
    try:
        stat = path.stat()
        key = (path, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino)
    except FileNotFoundError:
        return SendCaps(source="Built-in defaults (caps file missing)")
    except (OSError, ValueError):
        return SendCaps(source="Built-in defaults (caps file unreadable)")

    if _loaded_caps and _loaded_caps[0] == key:
        return _loaded_caps[1]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        domains = _domain_entries(data)
        default = _limits(data.get("default", 20))
        exempt = data.get("exempt", [])
        if not isinstance(exempt, list):
            raise ValueError("Expected a list of exempt domains")
        caps = SendCaps(
            window_hours=_integer(data.get("window_hours", 24), 1),
            default=default,
            domains={
                _domain(name): (
                    default
                    if isinstance(value, dict)
                    and "dns" in value
                    and "cold" not in value
                    else _limits(value)
                )
                for name, value in domains.items()
            },
            exempt=frozenset(_domain(name) for name in exempt),
            source=f"Caps file: {path}",
            timezone=ZoneInfo(data.get("timezone", "UTC")),
            workspace_messages_24h=_integer(data.get("workspace_messages_24h", 2000)),
            dns={
                _domain(name): value["dns"] if isinstance(value["dns"], dict) else {}
                for name, value in domains.items()
                if isinstance(value, dict) and "dns" in value
            },
        )
    except (
        OSError,
        ValueError,
        TypeError,
        AttributeError,
        KeyError,
        RecursionError,
        ZoneInfoNotFoundError,
    ):
        caps = SendCaps(source="Built-in defaults (caps file unreadable or invalid)")
    _loaded_caps = (key, caps)
    return caps


def update_domain_dns(results):
    if not results:
        return
    path = caps_path().resolve()
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            mode = stat.S_IMODE(path.stat().st_mode)
        except FileNotFoundError:
            data, mode = {"domains": {}}, 0o600
        entries = _domain_entries(data)
        target = data.get("domains", data)
        keys = {_domain(name): name for name in entries}
        for domain, dns in results.items():
            name = keys.get(domain, domain)
            value = entries.get(name, {})
            if not isinstance(value, dict):
                value = {"cold": _integer(value)}
            target[name] = {**value, "dns": dns}
        with tempfile.NamedTemporaryFile(
            dir=path.parent, delete=False, mode="w", encoding="utf-8"
        ) as tmp:
            try:
                json.dump(data, tmp, indent=2, ensure_ascii=False)
                tmp.write("\n")
                os.fchmod(tmp.fileno(), mode)
                tmp.close()
                os.replace(tmp.name, path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
    finally:
        os.close(directory)


def _header_values(message, *names):
    return [
        header["value"]
        for header in (message.get("payload") or {}).get("headers", [])
        if header["name"].lower() in names
    ]


def _addresses(values):
    return [
        address.lower()
        for _, address in getaddresses([str(value) for value in values if value])
        if address.rpartition("@")[0] and address.rpartition("@")[2]
    ]


def _sender_domain(address):
    return address.rpartition("@")[2].lower()


def _mailbox_scope(account, boxes=None):
    if boxes is None:
        from gmail.mailboxes import load_registry

        boxes = load_registry()["mailboxes"]
    directory = Path(get_default_credentials_dir()).resolve()
    mailboxes = {account}
    for mailbox in {box["address"] for box in boxes} - {account}:
        try:
            (directory / f"{mailbox}.json").stat()
        except FileNotFoundError:
            continue
        except OSError as error:
            raise ToolError(
                f"Could not check Gmail credentials for {mailbox}."
            ) from error
        mailboxes.add(mailbox)
    return directory, tuple(sorted(mailboxes))


@contextmanager
def _mailbox_service(service, account, mailbox, directory):
    if mailbox == account:
        yield service
        return

    credentials = LocalDirectoryCredentialStore(str(directory)).get_credential(mailbox)
    if credentials is None:
        raise ToolError(f"Could not read stored Gmail credentials for {mailbox}.")
    # The authorized client can refresh in memory. No credential file writes.
    with recycling(build_google_service("gmail", "v1", credentials)) as peer:
        yield peer


def recipient_counts(messages):
    counts = Counter()
    for message in messages:
        senders = _addresses(_header_values(message, "from"))
        if senders:
            counts[_sender_domain(senders[0])] += len(
                _addresses(_header_values(message, "to", "cc", "bcc"))
            )
    return counts


async def _fetch_sent(service, after, *, overview=False):
    """Read Sent IDs and only the sender and recipient headers."""
    messages = service.users().messages()
    ids = []
    page_token = None

    def page_request():
        return messages.list(
            userId="me",
            q=f"in:sent after:{after}",
            maxResults=500,
            pageToken=page_token,
            fields="messages(id),nextPageToken",
        )

    while True:
        if overview:
            page = await execute(page_request)
        else:
            page = await asyncio.to_thread(page_request().execute, num_retries=2)
        ids.extend(message["id"] for message in page.get("messages", []))
        page_token = page.get("nextPageToken")
        if not page_token:
            break

    def request(message_id):
        return messages.get(
            userId="me",
            id=message_id,
            format="metadata",
            metadataHeaders=["From", *RECIPIENT_HEADERS],
            fields="internalDate,payload(headers)",
        )

    results = {}
    size = batch_size() if overview else 10
    for start in range(0, len(ids), size):
        chunk = ids[start : start + size]

        failures = {}

        def collect(message_id, response, error):
            if error is None:
                results[message_id] = response
            else:
                failures[message_id] = error

        batch = service.new_batch_http_request(callback=collect)
        for message_id in chunk:
            batch.add(request(message_id), request_id=message_id)
        try:
            if overview:
                await pace(MESSAGE * len(chunk), requests=len(chunk))
            await asyncio.to_thread(batch.execute)
        except HttpError as error:
            if overview:
                failures.update(dict.fromkeys(chunk, error))
            elif error.resp.status in (401, 403):
                raise
            # Recover below by retrying any missing responses individually.
        for message_id in chunk:
            if message_id not in results:
                if overview:
                    results[message_id] = await execute(
                        lambda: request(message_id),
                        batch_error=failures.get(message_id),
                    )
                    continue
                _, response, error = await _fetch_with_retry(
                    lambda: request(message_id),
                    message_id,
                    "message",
                    "gmail_send_caps",
                )
                if error:
                    raise error
                results[message_id] = response
    return results


_quota_lock = asyncio.Lock()
_sent_cache = {}


@dataclass
class SentUsage:
    by_domain: Counter = field(default_factory=Counter)
    domain_today: Counter = field(default_factory=Counter)
    by_mailbox: Counter = field(default_factory=Counter)
    today: Counter = field(default_factory=Counter)
    cold_today: Counter = field(default_factory=Counter)
    workspace: Counter = field(default_factory=Counter)
    oldest: dict = field(default_factory=dict)

    def quota(self, account, policy, warmup, domain):
        return MailboxQuota(
            policy,
            warmup,
            self.workspace[account],
            self.by_domain[domain],
            self.today[account],
            self.cold_today[account],
        )


@dataclass
class SentSnapshot:
    policy: SendCaps
    now: datetime
    messages: dict = field(default_factory=dict)
    quota_only: bool = False

    @property
    def after(self):
        return int(self.now.timestamp()) - self.policy.window_hours * 3600

    @property
    def workspace_after(self):
        return int(self.now.timestamp()) - WORKSPACE_WINDOW

    @property
    def midnight(self):
        return int(
            self.now.astimezone(self.policy.timezone)
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .timestamp()
        )

    @property
    def fetch_after(self):
        if self.quota_only:
            return self.after
        # Gmail's "after" boundary is exclusive. Include sends at local midnight.
        return min(self.midnight, self.after, self.workspace_after) - 1

    def add(self, account, sent):
        for message_id, message in sent.items():
            stamp = (
                int(message["internalDate"]) / 1000
                if "internalDate" in message
                else self.now.timestamp()
            )
            recipients = recipient_counts([message])
            domain, count = next(iter(recipients.items()), ("", 0))
            self.messages[account, message_id] = (stamp, domain, count)


async def _sent_snapshot(service, account, scope, caps, now, *, quota_only=False):
    directory, mailboxes = scope
    snapshot = SentSnapshot(caps, now, quota_only=quota_only)
    key = (scope, caps.window_hours, quota_only, snapshot.midnight)
    async with _quota_lock:
        cached = _sent_cache.get(key)
        if cached and cached[0] > monotonic():
            snapshot.messages = cached[1]
            return snapshot
        for mailbox in mailboxes:
            try:
                with _mailbox_service(service, account, mailbox, directory) as client:
                    messages = await _fetch_sent(client, snapshot.fetch_after)
                snapshot.add(mailbox, messages)
            except Exception as error:
                raise ToolError(
                    f"Could not verify Gmail send quota for {mailbox}. Check Gmail read access and retry."
                ) from error
        expired = [k for k, entry in _sent_cache.items() if entry[0] <= monotonic()]
        for expired_key in expired:
            _sent_cache.pop(expired_key)
        _sent_cache[key] = (monotonic() + CAPS_TTL, snapshot.messages)
    return snapshot


def _has_reply_column(db):
    return any(
        column[1] == "inbound_reply"
        for column in db.execute("PRAGMA table_info(sends)")
    )


def _status_usage(scope, snapshot, db=None):
    """Reconcile Gmail messages with reservations and known inbound replies."""
    usage = SentUsage()
    after, midnight, workspace_after = (
        snapshot.after,
        snapshot.midnight,
        snapshot.workspace_after,
    )

    def add(mailbox, stamp, domain, count, inbound_reply):
        if stamp >= workspace_after:
            usage.workspace[mailbox] += 1
        if stamp >= after and domain:
            usage.by_domain[domain] += count
            usage.by_mailbox[mailbox] += count
            if count:
                usage.oldest[domain] = min(stamp, usage.oldest.get(domain, stamp))
        if stamp >= midnight and domain:
            usage.domain_today[domain] += count
            usage.today[mailbox] += count
            if not inbound_reply:
                usage.cold_today[mailbox] += count

    replies = set()
    if db is not None:
        reply_column = "inbound_reply" if _has_reply_column(db) else "0"
        for mailbox, message_id, stamp, domain, count, reply in db.execute(
            f"SELECT mailbox, message_id, sent_at, domain, recipients, {reply_column} "
            "FROM sends WHERE sent_at >= ?",
            (snapshot.fetch_after,),
        ):
            if mailbox not in scope[1]:
                continue
            if (mailbox, message_id) in snapshot.messages:
                if reply:
                    replies.add((mailbox, message_id))
            else:
                add(mailbox, stamp, domain, count, reply)
    for key, message in snapshot.messages.items():
        add(key[0], *message, key in replies)
    return usage


def _ledger_path(scope):
    return scope[0] / ".gmail-send-caps.sqlite3"


def _reserve_send(scope, snapshot, account, domain, count, warmup, inbound_reply):
    """Check and reserve in one transaction, even across MCP processes."""
    path = _ledger_path(scope)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(fd)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        now = time()
        snapshot = replace(snapshot, now=datetime.fromtimestamp(now, timezone.utc))
        db.execute(
            "CREATE TABLE IF NOT EXISTS sends ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, mailbox TEXT, message_id TEXT, "
            "sent_at REAL, domain TEXT, recipients INTEGER, inbound_reply INTEGER NOT NULL DEFAULT 0)"
        )
        if not _has_reply_column(db):
            db.execute(
                "ALTER TABLE sends ADD COLUMN inbound_reply INTEGER NOT NULL DEFAULT 0"
            )
        # Retain usage across both rolling windows and any local calendar day.
        db.execute("DELETE FROM sends WHERE sent_at < ?", (snapshot.fetch_after,))
        usage = _status_usage(scope, snapshot, db)
        quota = usage.quota(account, snapshot.policy, warmup, domain)
        allowance = effective_cap(quota, domain, snapshot.now)
        available = allowance["total" if inbound_reply else "cold"]
        if not available or count > available:
            return usage, allowance, None
        reservation = db.execute(
            "INSERT INTO sends (mailbox, sent_at, domain, recipients, inbound_reply) VALUES (?, ?, ?, ?, ?)",
            (account, now, domain, count, inbound_reply),
        ).lastrowid
        return usage, allowance, reservation


def _finish_send(scope, reservation, message_id):
    with closing(sqlite3.connect(_ledger_path(scope))) as db, db:
        if message_id:
            db.execute(
                "UPDATE sends SET message_id = ?, sent_at = ? WHERE id = ?",
                (message_id, time(), reservation),
            )
        else:
            db.execute("DELETE FROM sends WHERE id = ?", (reservation,))


def status_usage(scope, snapshot):
    path = _ledger_path(scope)
    if not path.exists():
        return _status_usage(scope, snapshot)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'sends'").fetchone():
            return _status_usage(scope, snapshot, db)
    return _status_usage(scope, snapshot)


async def _verify_inbound_reply(service, account, scope, thread_id, sender, boxes):
    directory, mailboxes = scope
    try:
        thread = await asyncio.to_thread(
            service.users()
            .threads()
            .get(
                userId="me",
                id=thread_id,
                format="metadata",
                metadataHeaders=["From"],
                fields="messages(labelIds,payload(headers))",
            )
            .execute
        )
    except Exception as error:
        raise ToolError(
            f"Could not read Gmail thread {thread_id} to verify an inbound reply: {error}"
        ) from error
    ours = {*mailboxes, sender.lower()}
    for box in boxes:
        ours.add(box["address"])
        ours.update(box.get("receive_addresses", []))
        ours.update(alias["address"].lower() for alias in box["send_as"])
    for mailbox in mailboxes:
        # Best effort: a mailbox whose send-as list can't be read must not block a reply.
        try:
            with _mailbox_service(service, account, mailbox, directory) as client:
                entries = await _get_send_as_entries(client, verified_for=mailbox)
        except Exception:
            continue
        ours.update(
            entry["sendAsEmail"].lower()
            for entry in entries
            if entry.get("sendAsEmail") and _send_as_entry_is_usable(entry)
        )
    for message in thread.get("messages", []):
        if {"SENT", "DRAFT", "TRASH"} & set(message.get("labelIds", [])):
            continue
        senders = _addresses(_header_values(message, "from"))
        if len(senders) == 1 and senders[0] not in ours:
            return
    raise ToolError(
        f"reply_to_inbound requires an inbound message in Gmail thread {thread_id}. "
        "This thread has no message from outside our Gmail send-as identities."
    )


async def guarded_send(
    service,
    account,
    sender,
    recipients,
    send,
    *,
    reply_to_inbound=False,
    thread_id=None,
):
    from gmail.mailboxes import load_registry

    if reply_to_inbound and not thread_id:
        raise ToolError("reply_to_inbound requires a Gmail thread_id.")
    account = account.strip().lower()
    domain = _sender_domain(sender)
    caps = load_send_caps()
    if not domain:
        raise ToolError("Could not determine the Gmail From domain for the send quota.")
    boxes = load_registry()["mailboxes"]
    box = next((box for box in boxes if box["address"] == account), {})
    warmup = parse_warmup(box.get("warmup"))
    now = datetime.fromtimestamp(time(), timezone.utc)
    ceiling = effective_cap(MailboxQuota(caps, warmup), domain, now)
    if not reply_to_inbound and ceiling["reason"] == "dns_not_ready":
        raise ToolError(f"Gmail cold send refused for {domain}: dns_not_ready.")
    scope = _mailbox_scope(account, boxes)
    if reply_to_inbound:
        await _verify_inbound_reply(service, account, scope, thread_id, sender, boxes)

    count = len(_addresses(recipients))
    snapshot = await _sent_snapshot(service, account, scope, caps, now)
    try:
        usage, left, reservation = await asyncio.to_thread(
            _reserve_send,
            scope,
            snapshot,
            account,
            domain,
            count,
            warmup,
            reply_to_inbound,
        )
    except (OSError, sqlite3.Error) as error:
        raise ToolError(
            f"Could not reserve the Gmail send quota for {domain}."
        ) from error
    if reservation is None:
        kind = "reply" if reply_to_inbound else "cold"
        limit = ceiling["total" if reply_to_inbound else "cold"]
        reply_note = "" if reply_to_inbound else f" (reply cap {ceiling['total']})"
        raise ToolError(
            f"Gmail send cap for {domain}: {usage.by_domain[domain]} recipients sent in the last "
            f"{caps.window_hours}h, {kind} cap {limit}{reply_note}. "
            f"This send would add {count}. "
            f"{left['cold']} cold and {left['total']} total available for {account}."
        )

    async def record_send():
        try:
            result = await send()
        except AmbiguousGmailSendError:
            # The reservation stays until it ages out because mail may have gone out.
            raise
        except Exception:
            await asyncio.to_thread(_finish_send, scope, reservation, None)
            raise
        message_id = result.get("id")
        if isinstance(message_id, str) and message_id:
            try:
                await asyncio.to_thread(_finish_send, scope, reservation, message_id)
            except sqlite3.Error:
                # The reservation still counts. Report the successful delivery.
                pass
        return result

    task = asyncio.create_task(record_send())
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


async def gmail_quota_status(service, account, domain=None):
    account = account.strip().lower()
    caps = load_send_caps()
    scope = _mailbox_scope(account)
    now = datetime.fromtimestamp(time(), timezone.utc)
    snapshot = await _sent_snapshot(service, account, scope, caps, now, quota_only=True)
    try:
        counts = (await asyncio.to_thread(status_usage, scope, snapshot)).by_domain
    except (OSError, sqlite3.Error) as error:
        raise ToolError("Could not read recent Gmail send reservations.") from error
    domains = (
        {domain.strip().lower()} if domain else counts.keys() | caps.domains.keys()
    )
    lines = [f"{caps.source} | rolling {caps.window_hours}h"]
    for name in sorted(domains):
        cold, reply = caps.limits(name)
        limit = "exempt" if name in caps.exempt else f"{cold}  (reply cap {reply})"
        lines.append(f"{name}  {counts[name]}/{limit}")
    if not domains:
        lines.append("No configured domains or sends in the window.")
    return "\n".join(lines)
