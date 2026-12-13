"""Compact, thread-aware Gmail views shared by the MCP tools and gmail-cli.

One code path builds a JSON-able *view* of a thread (who wrote, who wrote last,
what we already sent, pending drafts) and one set of formatters renders it as
tight text. Search, thread read, message context, the gmail_query plan runner
and the CLI all go through these functions, so their output never diverges.

Nothing here writes to Gmail.
"""

import base64
import hashlib
import html
import json
import logging
import os
import re
from datetime import datetime, timezone
from email.utils import getaddresses, parseaddr
from typing import Any, Awaitable, Callable, Dict, List, Optional

from gmail import mailboxes
from gmail.mailbox_io import (
    THREAD,
    across,
    batch_size,
    error_lines,
    execute,
    failure,
    rate_limited,
    read_batch,
    retry_budget,
    run_mailbox,
)
from gmail.gmail_helpers import (
    _normalize_email,
    _parse_date_header,
    fetch_attachment_backed_bodies,
)

logger = logging.getLogger(__name__)

THREAD_METADATA_HEADERS = [
    "Subject",
    "From",
    "To",
    "Cc",
    "Delivered-To",
    "X-Original-To",
    "List-Unsubscribe",
    "List-Id",
    "Precedence",
    "Auto-Submitted",
    "Reply-To",
    "Date",
    "Message-ID",
]
SHOWN_LABELS = ("UNREAD", "INBOX", "STARRED", "SPAM", "TRASH")
PUBLIC_MAIL_DOMAINS = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "outlook.com",
        "hotmail.com",
        "live.com",
        "yahoo.com",
        "icloud.com",
        "me.com",
        "proton.me",
        "protonmail.com",
    }
)
DEFAULT_MAX_BODY_CHARS = 4000
DEFAULT_MAX_OUTPUT_CHARS = 20000
MAX_CROSS_CHECKS = 10
SNIPPET_CHARS = 110

ServiceGetter = Callable[[str], Awaitable[Any]]


# --------------------------------------------------------------------------
# Who is "us"
# --------------------------------------------------------------------------


def our_addresses(*accounts: str) -> set:
    """Addresses/domains that count as us: registered mailboxes, aliases, explicit accounts, their private
    domains, and GMAIL_OUR_ADDRESSES (comma list of addresses or @domains)."""
    ours = set()
    registered = [
        address
        for box in mailboxes.load_registry()["mailboxes"]
        for address in [
            box["address"],
            *box.get("receive_addresses", []),
            *(alias["address"] for alias in box["send_as"]),
        ]
    ]
    for account in (*accounts, *registered):
        norm = _normalize_email(account or "")
        if "@" not in norm:
            continue
        ours.add(norm)
        domain = norm.rsplit("@", 1)[1]
        if domain not in PUBLIC_MAIL_DOMAINS:
            ours.add("@" + domain)
    for item in os.getenv("GMAIL_OUR_ADDRESSES", "").split(","):
        item = item.strip().lower()
        if item:
            ours.add(item if item.startswith("@") else _normalize_email(item))
    return ours


def _is_ours(email: str, ours: set) -> bool:
    return bool(email) and (email in ours or "@" + email.rsplit("@", 1)[-1] in ours)


# --------------------------------------------------------------------------
# Quote / signature stripping
# --------------------------------------------------------------------------

_WROTE_RE = re.compile(
    r"^\s*(?:On\b.{4,300}\bwrote|(?:Den|Am|Le|El|Il|Op)\b.{4,300}\b"
    r"(?:skrev|schrieb|a écrit|escribió|ha scritto|schreef)\b.{0,120}):\s*$",
    re.IGNORECASE | re.DOTALL,
)
_ORIGINAL_RE = re.compile(
    r"^\s*-{2,}\s*(?:Original Message|Ursprungligt meddelande|"
    r"Ursprüngliche Nachricht)\s*-{2,}\s*$",
    re.IGNORECASE,
)
_OUTLOOK_FROM_RE = re.compile(r"^\s*\*?(?:From|Från|Von)\*?:\s*\S", re.IGNORECASE)
_OUTLOOK_NEXT_RE = re.compile(
    r"^\s*\*?(?:Sent|Date|Skickat|Datum|Gesendet|To|Till|Subject|Ämne)\*?:",
    re.IGNORECASE,
)
_FORWARD_RE = re.compile(
    r"^\s*(?:-{2,}\s*(?:Forwarded message|Vidarebefordrat meddelande)\s*-{2,}|"
    r"Begin forwarded message:)\s*$",
    re.IGNORECASE,
)
_MOBILE_SIG_RE = re.compile(
    r"^\s*(?:Sent from my \w+|Skickat från min \w+|Get Outlook for \w+)\b.*$",
    re.IGNORECASE,
)


def _quote_head(lines: List[str], i: int) -> int:
    """Number of lines forming a quote attribution at ``i`` (0 if none)."""
    line = lines[i]
    if _ORIGINAL_RE.match(line):
        return 1
    if _WROTE_RE.match(line):
        return 1
    # "On … <addr>\nwrote:" wrapped over two or three lines.
    if re.match(r"^\s*(?:On|Den|Am|Le|El|Il|Op)\b", line, re.IGNORECASE):
        for extra in (1, 2):
            if i + extra < len(lines) and _WROTE_RE.match(
                " ".join(lines[i : i + extra + 1])
            ):
                return extra + 1
    if i > 0 and _OUTLOOK_FROM_RE.match(line):
        following = [ln for ln in lines[i + 1 : i + 5] if ln.strip()]
        if sum(1 for ln in following if _OUTLOOK_NEXT_RE.match(ln)) >= 2:
            return 1
    return 0


def strip_quotes_and_signature(text: str) -> tuple:
    """Remove quoted history and signatures. Returns (clean_text, removed_chars).

    Removed: "On … wrote:" attributions (also Swedish/German/French/…), ``>``
    lines, "-----Original Message-----" and Outlook From:/Sent: blocks to the
    end, a "-- " signature block, and "Sent from my iPhone" lines. Text typed
    between ``>`` quotes (inline replies) is kept. Forwarded content is kept.
    """
    original = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = original.split("\n")
    out: List[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if _FORWARD_RE.match(line):
            out.extend(lines[i:])  # a forward's content is the message: keep it
            break
        head = _quote_head(lines, i)
        if head:
            rest = lines[i + head :]
            has_marks = any(ln.lstrip().startswith(">") for ln in rest)
            if has_marks and not _ORIGINAL_RE.match(line):
                i += head  # drop the attribution; ">" lines are dropped below
                continue
            break  # unmarked quote (HTML-derived / Outlook): cut to the end
        if line.lstrip().startswith(">"):
            i += 1
            continue
        if line.rstrip() == "--" and any(ln.strip() for ln in out):
            break
        if _MOBILE_SIG_RE.match(line):
            i += 1
            continue
        out.append(line)
        i += 1
    retained = "\n".join(out).strip()
    removed = len(original.strip()) - len(retained)
    cleaned = re.sub(r"\n{3,}", "\n\n", retained)
    return cleaned, max(removed, 0)


# --------------------------------------------------------------------------
# Views
# --------------------------------------------------------------------------


def _fmt_date(dt: Optional[datetime], now: Optional[datetime] = None) -> str:
    if dt is None:
        return "?"
    now = now or datetime.now(timezone.utc)
    if dt.tzinfo:
        dt = dt.astimezone(timezone.utc)
    if now.tzinfo:
        now = now.astimezone(timezone.utc)
    year = f" {dt.year}" if dt.year != now.year else ""
    return f"{dt.day} {dt.strftime('%b')}{year} {dt.strftime('%H:%M')}"


def _addr_list(value: str, limit: int = 3) -> str:
    emails = [addr for _n, addr in getaddresses([value or ""]) if addr]
    shown = ", ".join(emails[:limit])
    return shown + (f" +{len(emails) - limit}" if len(emails) > limit else "")


def _base_subject(subject: str) -> str:
    return re.sub(
        r"^(?:\s*(?:re|fwd?|sv|vs|aw)\s*:\s*)+", "", subject or "", flags=re.I
    ).strip()


_INVISIBLE = re.compile(r"[\u200b-\u200f\u2060-\u2064\ufeff\u034f\u00ad\u180e]")
_NO_REPLY = re.compile(
    r"(?:no-?reply|do-?not-?reply|mailer-daemon|postmaster|notifications|bounce)"
    r"(?:[+].*)?@",
    re.I,
)


def clean_text(text: str) -> str:
    """Remove email preview padding before applying any body/snippet budget."""
    newline = "\r\n" if "\r\n" in text else "\n"
    text = _INVISIBLE.sub("", text).replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \xa0]{4,}", " ", text)
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", text).replace("\n", newline)


def _unreplyable(sender, reply_to):
    return bool(_NO_REPLY.match(sender)) and not any(
        re.fullmatch(r"[^\s@]+@[^\s@]+", addr) and not _NO_REPLY.match(addr)
        for _, addr in getaddresses([reply_to])
    )


_RECIPIENT_HEADERS = ("to", "cc", "delivered-to", "x-original-to")


def _send_as(account, registry=None):
    addresses = {account.lower()}
    for box in (registry or mailboxes.load_registry())["mailboxes"]:
        if box["address"] == account.lower():
            addresses.update(a["address"].strip().lower() for a in box["send_as"])
    return addresses


def _reply_from(headers, account, send_as):
    recipients = [
        addr.lower()
        for key in _RECIPIENT_HEADERS
        for _, addr in getaddresses([headers.get(key, "")])
        if "@" in addr
    ]
    for addr in recipients:
        if addr in send_as:
            return addr
    if not recipients:
        return f"? (recipient unknown, possibly Bcc; suggest {account})"
    target = recipients[0]
    support = "support@" + target.rsplit("@", 1)[1]
    suggestion = support if support in send_as else account
    return f"? (sent to {target}, not a send-as alias; suggest {suggestion})"


def _automated(sender, headers):
    submitted = headers.get("auto-submitted", "").partition(";")[0].strip().lower()
    return (
        bool(_NO_REPLY.match(sender))
        or "list-unsubscribe" in headers
        or "list-id" in headers
        or headers.get("precedence", "").strip().lower() in {"bulk", "list", "junk"}
        or submitted not in ("", "no")
    )


def message_view(
    message: Dict[str, Any], account: str, ours: set, send_as=None, automated_senders=()
) -> Dict[str, Any]:
    """JSON-able summary of one Gmail API message (metadata or full format)."""
    payload = message.get("payload") or {}
    headers: Dict[str, str] = {}
    for header in payload.get("headers") or []:
        key, value = str(header.get("name", "")).lower(), header.get("value", "")
        if key in (*_RECIPIENT_HEADERS, "reply-to") and headers.get(key):
            headers[key] += ", " + value  # repeated recipient fields are combined
        else:
            headers.setdefault(key, value)
    reply_to = _addr_list(headers.get("reply-to", ""))
    labels = list(message.get("labelIds") or [])
    name, email = parseaddr(headers.get("from", ""))
    sender = email.strip().lower()
    email = _normalize_email(email) if email else ""
    _iso, dt = _parse_date_header(headers.get("date", ""), message.get("internalDate"))
    if "DRAFT" in labels:
        kind = "draft"
    elif "SENT" in labels:
        kind = "sent"
    elif _is_ours(email, ours):
        kind = "ours_other"  # written by us from another account, received here
    else:
        kind = "received"
    via = (
        _reply_from(headers, account, send_as or _send_as(account))
        if kind == "received"
        else sender or f"? (sender unknown; suggest {account})"
    )
    pending = [payload]
    count = 0
    while pending:
        part = pending.pop()
        count += bool(part.get("filename"))
        pending.extend(part.get("parts") or [])
    if not count and "HAS_ATTACHMENT" in labels:
        count = 1  # lower bound when only the label is present
    return {
        "via": via,
        **(
            {"automated_sender": name or email or "?"}
            if kind == "received"
            and (
                _automated(email, headers)
                or mailboxes.matches_sender(email, automated_senders)
            )
            else {}
        ),
        **({"attachment_count": count} if count else {}),
        "id": message.get("id", ""),
        "thread_id": message.get("threadId", ""),
        "date": dt.isoformat() if dt else None,
        "from": f"{name} <{email}>" if name and email else (email or name or "?"),
        "from_email": email,
        "unreplyable": kind == "received"
        and _unreplyable(email, headers.get("reply-to", "")),
        "to": _addr_list(headers.get("to", "")),
        "cc": _addr_list(headers.get("cc", "")),
        "reply_to": reply_to if reply_to and reply_to != email else "",
        "subject": headers.get("subject", "") or "(no subject)",
        "labels": [label for label in SHOWN_LABELS if label in labels],
        "kind": kind,
        "by_us": kind != "received",
        "trashed": "TRASH" in labels,
        "snippet": " ".join(
            clean_text(html.unescape(message.get("snippet") or "")).split()
        ),
        "rfc_id": headers.get("message-id", "").strip(),
    }


def thread_view(
    thread: Dict[str, Any],
    account: str,
    ours: Optional[set] = None,
    with_bodies: bool = False,
    keep_quotes: bool = False,
    include_links: bool = False,
    send_as=None,
    registry=None,
) -> Dict[str, Any]:
    """JSON-able view of a thread with reply state. Works on metadata or full."""
    ours = ours if ours is not None else our_addresses(account)
    raw_messages = thread.get("messages") or []
    registry = registry or mailboxes.load_registry()
    automated_senders = registry["automated_senders"]
    send_as = send_as or _send_as(account, registry)
    messages = [
        message_view(m, account, ours, send_as, automated_senders) for m in raw_messages
    ]
    total = len(messages)
    for index, (view, raw) in enumerate(zip(messages, raw_messages), 1):
        view["i"] = index
        view["n"] = total
        if with_bodies:
            _attach_body(view, raw, keep_quotes, include_links)

    live = [m for m in messages if m["kind"] != "draft" and not m["trashed"]]
    drafts = [m for m in messages if m["kind"] == "draft" and not m["trashed"]]
    ours_live = [m for m in live if m["by_us"]]
    theirs_live = [m for m in live if not m["by_us"]]
    last = live[-1] if live else None
    if last is None:
        state = "draft_only" if drafts else "empty"
    elif last["by_us"]:
        state = "we_replied_last" if theirs_live else "we_wrote_no_reply"
    else:
        state = "they_replied_last" if ours_live else "they_wrote_no_reply_from_us"
    source = last or (drafts[-1] if drafts else None)
    reply_from = source["via"] if source else f"? (no live messages; suggest {account})"
    inbound = theirs_live[-1] if theirs_live else None
    automated = bool(inbound and inbound.get("automated_sender"))
    attachment_count = sum(m.get("attachment_count", 0) for m in messages)
    return {
        "reply_from": reply_from,
        "via": reply_from,
        "automated": automated,
        **({"automated_sender": inbound["automated_sender"]} if automated else {}),
        **({"attachment_count": attachment_count} if attachment_count else {}),
        "account": account,
        "thread_id": thread.get("id") or (messages[0]["thread_id"] if messages else ""),
        "subject": messages[0]["subject"] if messages else "(no subject)",
        "count": total,
        "by_us": len(ours_live),
        "by_them": len(theirs_live),
        "unreplyable": bool(theirs_live and theirs_live[-1]["unreplyable"]),
        "drafts": len(drafts),
        "state": state,
        "turn": "theirs" if last and last["by_us"] else ("ours" if last else None),
        "last": (
            {k: last[k] for k in ("id", "date", "from_email", "kind", "by_us")}
            if last
            else None
        ),
        "messages": messages,
    }


def _attach_body(
    view: Dict[str, Any], raw: Dict[str, Any], keep_quotes: bool, include_links: bool
) -> None:
    # Imported lazily: gmail_tools imports this module at load time.
    from gmail import gmail_tools as gt

    payload = raw.get("payload") or {}
    bodies = gt._extract_message_bodies(payload)
    body = gt._format_body_content(
        bodies.get("text", ""),
        bodies.get("html", ""),
        body_format="text",
        include_links=include_links,
    )
    body = _INVISIBLE.sub("", body)
    removed = 0
    if not keep_quotes:
        body, removed = strip_quotes_and_signature(body)
    body += gt._render_attached_messages(payload, "text", include_links=include_links)
    view["body"] = clean_text(body).strip()
    view["cut"] = removed
    view["attachments"] = [
        {
            "index": index,
            "filename": att["filename"],
            "mime": att["mimeType"],
            "kb": round(att["size"] / 1024, 1),
            "attachment_id": att["attachmentId"],
        }
        for index, att in enumerate(gt._extract_attachments(payload))
    ]


# --------------------------------------------------------------------------
# Formatting (the only place output text is produced)
# --------------------------------------------------------------------------

_STATE_TEXT = {
    "we_replied_last": "WE replied last",
    "we_wrote_no_reply": "WE wrote last, no reply yet",
    "they_replied_last": "THEY replied last",
    "they_wrote_no_reply_from_us": "THEY wrote last, no reply from us",
    "draft_only": "only an unsent draft",
    "empty": "empty",
}


def _when(iso: Optional[str], now: Optional[datetime] = None) -> str:
    return _fmt_date(datetime.fromisoformat(iso) if iso else None, now)


def _who(msg: Dict[str, Any], account: str) -> str:
    """How a sender is shown; our own messages can never look like theirs."""
    if msg["kind"] == "draft":
        return "DRAFT by us (unsent)"
    if msg["kind"] == "sent":
        alias = msg.get("from_email") or ""
        via = f" as {alias}" if alias and alias != _normalize_email(account) else ""
        return f"SENT by us{via}"
    if msg["kind"] == "ours_other":
        return f"by us from other account {msg.get('from_email')}"
    return f"from {msg.get('from_email') or msg.get('from')}"


def state_text(
    view: Dict[str, Any], now: Optional[datetime] = None, skip_last: bool = False
) -> str:
    """`last: SENT by us 11 Dec 15:40 · WE replied last · 1 DRAFT pending`."""
    parts = []
    last = view.get("last")
    if last and not skip_last:
        parts.append(f"last: {_who(last, view['account'])} {_when(last['date'], now)}")
    parts.append(_STATE_TEXT[view["state"]])
    if view.get("unreplyable"):
        parts.append("no reply possible")
    if view.get("also_in"):
        parts.append("also in: " + ", ".join(view["also_in"]))
    if view["drafts"] and view["state"] != "draft_only":
        parts.append(f"{view['drafts']} DRAFT pending (unsent)")
    for link in view.get("also") or []:
        if link["account"] in view.get("also_in", []):
            continue
        parts.append(
            f"ALSO in {link['account']} thread {link['thread_id']}: "
            f"{_STATE_TEXT[link['state']]}"
            + (f" {_when(link['last_date'], now)}" if link.get("last_date") else "")
        )
    return " · ".join(parts)


def _counts(view: Dict[str, Any]) -> str:
    bits = [f"{view['by_us']} by us", f"{view['by_them']} by them"]
    if view["drafts"]:
        bits.append(f"{view['drafts']} draft")
    trashed = sum(1 for m in view["messages"] if m["trashed"])
    if trashed:
        bits.append(f"{trashed} in trash")
    noun = "msg" if view["count"] == 1 else "msgs"
    return f"{view['count']} {noun} ({', '.join(bits)})"


_SNIP_QUOTE_RE = re.compile(
    r"\s(?:On\s.{5,120}?\swrote:|Den\s.{5,120}?\sskrev\s|Sent from my \w+|"
    r"-{2,}\s?Original Message).*$",
    re.IGNORECASE,
)


def _snip(text: str, limit: int = SNIPPET_CHARS) -> str:
    text = " ".join((text or "").split())
    text = _SNIP_QUOTE_RE.sub("", text) or text
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _labels(msg: Dict[str, Any]) -> str:
    return " ".join(msg["labels"])


def _badges(row, thread=None):
    reply = (thread or row).get("reply_from") or row.get("via", "?")
    clip = f" · 📎{row['attachment_count']}" if row.get("attachment_count") else ""
    return f" · reply from: {reply}" + clip


def format_message_row(
    msg: Dict[str, Any],
    view: Optional[Dict[str, Any]],
    now: Optional[datetime] = None,
    same_as: Optional[int] = None,
) -> str:
    """One search hit: who/what line, snippet, and where it sits in its thread.
    `same_as` is the number of an earlier row that already carries this thread's
    state, so it is not repeated."""
    if view and view.get("also_in"):
        view = {**view, "also_in": msg.get("also_in", [])}
    account = view["account"] if view else ""
    sender = msg["from"] if msg["kind"] == "received" else _who(msg, account)
    head = (
        f"{_when(msg['date'], now)} · {sender} → {msg['to'] or '?'} · {msg['subject']}"
    )
    head += _badges(msg, view)
    if _labels(msg):
        head += f" [{_labels(msg)}]"
    lines = [("[ignored] " if view and view.get("ignored") else "") + head]
    if msg["snippet"]:
        lines.append(f"   {_snip(msg['snippet'])}")
    where = (
        f"   id {msg['id']} · msg {msg['i']}/{msg['n']} in thread {msg['thread_id']}"
    )
    if same_as and view:
        where += f" · {state_text(view, now, skip_last=True)} (details: #{same_as})"
    elif view:
        is_last = (view.get("last") or {}).get("id") == msg["id"]
        where += (" (latest)" if is_last else "") + " · "
        where += state_text(view, now, skip_last=is_last)
    lines.append(where)
    return "\n".join(lines)


def format_thread_row(view: Dict[str, Any], now: Optional[datetime] = None) -> str:
    """One row per thread: subject, counts, reply state, newest message."""
    newest = view.get("newest") or (view["messages"][-1] if view["messages"] else None)
    unread = view.get("unread")
    if unread is None:
        unread = any("UNREAD" in m["labels"] for m in view["messages"])
    line = (
        f"thread {view['thread_id']} · {view['subject']} · {_counts(view)}{_badges(view)}"
        f"{' [UNREAD]' if unread else ''}\n   {state_text(view, now)}"
    )
    if newest and newest["snippet"]:
        line += f"\n   newest {newest['id']}: {_snip(newest['snippet'])}"
    return ("[ignored] " if view.get("ignored") else "") + line


ONLY_FILTERS = ("all", "humans", "automated")


def _validate_only(only):
    if only not in ONLY_FILTERS:
        raise ValueError(f"only must be one of {', '.join(ONLY_FILTERS)}")


def _matches_only(view, only):
    return only == "all" or (
        view is not None and view["automated"] == (only == "automated")
    )


def _hidden(result):
    text = f" · {result['hidden']} hidden as ignored" if result.get("hidden") else ""
    if result.get("only", "all") != "all":
        excluded = "automated" if result["only"] == "humans" else "humans"
        text += f" · only={result['only']}: hid {result['only_hidden']} {excluded}"
    return text


def _group_counts(views):
    automated = sum(bool(v and v.get("automated")) for v in views)
    return f"{len(views) - automated} people · {automated} automated"


def _automated_row(view, now):
    sender = " ".join(view["automated_sender"].split())
    subject = _snip(view["subject"], 70)
    date = _when(view["last"]["date"], now)
    flags = " [ignored]" if view.get("ignored") else ""
    if view.get("unreplyable"):
        flags += " · no reply possible"
    return (
        f"[{view['account']}] {sender} · {subject} · {date} · thread {view['thread_id']}"
        f" · reply from: {view['reply_from']}{flags}"
    )


def format_search(
    result: Dict[str, Any],
    group_by_thread: bool = False,
    now: Optional[datetime] = None,
    expand_automated: bool = False,
) -> str:
    """Group across mailboxes, preserving mailbox and hit order within groups."""
    multi = "results" in result
    results = result.get("results", [result])
    views = {}
    rows = []
    for part in results:
        for hit in part["hits"]:
            tid = hit["thread_id"]
            key = (part["account"], tid)
            view = part["threads"].get(tid)
            automated = bool(view and view.get("automated"))
            if key in views and (
                group_by_thread or (automated and not expand_automated)
            ):
                continue
            views[key] = view
            rows.append((automated, key, hit))
    count = len(views)
    total = sum(len(part["hits"]) for part in results)
    accounts = result["accounts"] if multi else [result["account"]]
    where = ", ".join(accounts)
    head = f"{total} msgs in {count} threads for '{result['query']}' in {where} (UTC)"
    if not total:
        head = f"0 results for '{result['query']}' in {where}"
    if result.get("incomplete"):
        complete = sum(not part.get("incomplete") for part in results)
        head = f"{count} threads found in {complete} of {len(accounts)} mailboxes · INCOMPLETE · {where} (UTC)"
    if count:
        head += " · " + _group_counts(views.values())
    if result.get("merged"):
        head += f" · {result['merged']} merged"
    head += _hidden(result)
    for part in results:
        if part.get("next_page_token"):
            mailbox = f" {part['account']}" if multi else ""
            head += f" · more{mailbox}: page_token={part['next_page_token']}"
    lines = error_lines(result.get("errors", [])) + [head]
    first_row = {}
    has_automated = any(row[0] for row in rows)
    previous = None
    for number, (automated, key, hit) in enumerate(sorted(rows, key=lambda r: r[0]), 1):
        if has_automated and automated != previous:
            lines.append("automated" if automated else "people")
        previous = automated
        account, tid = key
        view = views[key]
        if automated and not expand_automated:
            lines.append(_automated_row(view, now))
            continue
        prefix = f"{number}. " + (f"[{account}] " if multi else "")
        if group_by_thread:
            row = (
                format_thread_row(view, now)
                if view
                else f"thread {tid} · details unavailable"
            )
        else:
            msg = _find_message(view, hit["id"])
            if msg is None:
                row = f"id {hit['id']} · thread {tid} · details unavailable"
            else:
                row = format_message_row(msg, view, now, first_row.get(key))
                first_row.setdefault(key, number)
        lines.append(prefix + row)
    return "\n".join(lines)


def _find_message(view: Optional[Dict[str, Any]], message_id: str):
    for msg in (view or {}).get("messages", []):
        if msg["id"] == message_id:
            return msg
    return None


def format_message_block(
    msg: Dict[str, Any],
    view: Dict[str, Any],
    max_body_chars: int = DEFAULT_MAX_BODY_CHARS,
    now: Optional[datetime] = None,
) -> str:
    """`[i/N] date · from → to · labels · id` followed by the body."""
    sender = msg["from"] if msg["kind"] == "received" else _who(msg, view["account"])
    to = msg["to"] or "?"
    if msg["cc"]:
        to += f" cc {msg['cc']}"
    if msg.get("reply_to"):
        to += f" · reply-to {msg['reply_to']}"
    head = f"[{msg['i']}/{msg['n']}] {_when(msg['date'], now)} · {sender} → {to}"
    if _labels(msg):
        head += f" · {_labels(msg)}"
    head += f" · id {msg['id']}"
    if _base_subject(msg["subject"]) != _base_subject(view["subject"]):
        head += f" · subject: {msg['subject']}"
    if "body" in msg:
        head += " · " + (
            ", ".join(
                f"att#{att['index']} {att['filename']} ({att['mime']}, {att['kb']} KB)"
                for att in msg.get("attachments") or []
            )
            or "att: none"
        )
    lines = [head]
    limited = _limit_body(msg, max_body_chars)
    body = limited.get("body")
    if body is None:
        if msg["snippet"]:
            lines.append(_snip(msg["snippet"], 200))
    else:
        if over := limited.get("truncated", 0):
            body = body.rstrip() + f"\n(+{over} chars truncated)"
        lines.append(body or "(no text body)")
        if msg.get("cut", 0) >= 80:
            lines.append(f"(cut: {msg['cut']} chars of quoted history/signature)")
    return "\n".join(lines)


def _split_messages(messages, last_n, include_drafts):
    shown = (
        messages if include_drafts else [m for m in messages if m["kind"] != "draft"]
    )
    if last_n and last_n > 0:
        return shown[:-last_n], shown[-last_n:]
    return [], shown


def _limit_body(message, max_body_chars):
    body = message.get("body")
    if body and max_body_chars and 0 < max_body_chars < len(body):
        return {
            **message,
            "body": body[:max_body_chars],
            "truncated": len(body) - max_body_chars + message.get("truncated", 0),
        }
    return message


def limit_thread(
    view: Dict[str, Any],
    last_n: Optional[int] = None,
    max_body_chars: int = DEFAULT_MAX_BODY_CHARS,
    include_drafts: bool = True,
) -> Dict[str, Any]:
    """Select messages and cap bodies while keeping the full thread summary."""
    messages = view["messages"]
    earlier, shown = _split_messages(messages, last_n, include_drafts)
    result = {**view, "messages": [_limit_body(m, max_body_chars) for m in shown]}
    if len(shown) < len(messages):
        newest = messages[-1]
        result["newest"] = {key: newest[key] for key in ("id", "snippet")}
        result["unread"] = any("UNREAD" in m["labels"] for m in messages)
    if earlier:
        result["earlier_count"] = len(earlier)
        result["earlier"] = [{"i": m["i"], "id": m["id"]} for m in earlier[-8:]]
    return result


def format_thread(
    view: Dict[str, Any],
    last_n: Optional[int] = None,
    max_body_chars: int = DEFAULT_MAX_BODY_CHARS,
    include_drafts: bool = True,
    now: Optional[datetime] = None,
) -> str:
    """Summary line, then one block per message (oldest first)."""
    if not view["count"]:
        return f"thread {view['thread_id']} in {view['account']}: no messages{_badges(view)}"
    lines = [
        f"thread {view['thread_id']} · {view['subject']} · {view['account']} · "
        f"{_counts(view)}{_badges(view)} · {state_text(view, now)}"
    ]
    if view.get("ignored"):
        lines[0] = "[ignored] " + lines[0]
    skipped, shown = _split_messages(view["messages"], last_n, include_drafts)
    earlier_count = view.get("earlier_count", 0) + len(skipped)
    if earlier_count:
        tail = (view.get("earlier", []) + skipped[-8:])[-8:]
        lines.append(
            f"({earlier_count} earlier not shown: "
            + ", ".join(f"{m['i']}:{m['id']}" for m in tail)
            + ")"
        )
    for msg in shown:
        lines.append(format_message_block(msg, view, max_body_chars, now))
    return "\n".join(lines)


def format_message_context(
    view: Dict[str, Any], message_id: str, now: Optional[datetime] = None
) -> str:
    """`message 3 of 6 in thread T; 2 before (ids…), 3 after (ids…); last: …`."""
    msg = _find_message(view, message_id)
    if msg is None:
        return ""

    def ids(items):
        text = ", ".join(
            m["id"] + ("(DRAFT)" if m["kind"] == "draft" else "") for m in items[:6]
        )
        return text + (" …" if len(items) > 6 else "")

    before = view["messages"][: msg["i"] - 1]
    after = view["messages"][msg["i"] :]
    parts = [f"message {msg['i']} of {msg['n']} in thread {view['thread_id']}"]
    parts.append(f"{len(before)} before ({ids(before)})" if before else "0 before")
    parts.append(f"{len(after)} after ({ids(after)})" if after else "0 after")
    text = "; ".join(parts) + f" · this one: {_who(msg, view['account'])}"
    return f"{text} · {state_text(view, now)} · reply from: {view['reply_from']}"


# --------------------------------------------------------------------------
# Fetching (read-only)
# --------------------------------------------------------------------------


def _thread_request(service, thread_id: str, full: bool):
    kwargs: Dict[str, Any] = {"userId": "me", "id": thread_id}
    if full:
        kwargs["format"] = "full"
    else:
        kwargs["format"] = "metadata"
        kwargs["metadataHeaders"] = THREAD_METADATA_HEADERS
    return service.users().threads().get(**kwargs)


async def fetch_threads(
    service,
    thread_ids: List[str],
    full: bool = False,
    log_prefix: str = "gmail",
    *,
    account=None,
    errors=None,
) -> Dict[str, Optional[Dict[str, Any]]]:
    """Fetch unique threads, retaining successful rows on partial quota failure."""
    found: Dict[str, Optional[Dict[str, Any]]] = {}
    ids = list(dict.fromkeys(tid for tid in thread_ids if tid))

    def build(tid):
        return _thread_request(service, tid, full)

    size = batch_size()
    for start in range(0, len(ids), size):
        chunk = ids[start : start + size]
        results = await read_batch(
            service, chunk, build, units=THREAD, account=account, single=True
        )
        limited = None
        for tid, item in results.items():
            if rate_limited(item["error"]):
                limited = item["error"]
                continue
            if item["error"]:
                logger.warning(
                    "[%s] thread %s failed: %s", log_prefix, tid, item["error"]
                )
            found[tid] = item["data"] if isinstance(item["data"], dict) else None
        if limited:
            if errors is None:
                raise limited
            errors.append(failure(account, limited))
            break
    if full:
        await fetch_attachment_backed_bodies(
            service,
            [m for t in found.values() if t for m in t.get("messages") or []],
            account=account,
        )
    return found


def _activity(view):
    last = view.get("last") or {}
    return (
        last.get("date") or "",
        bool(last.get("by_us")),
        view["drafts"],
        view["count"],
    )


def _also_in(row, account):
    accounts = row.setdefault("also_in", [])
    if account not in accounts:
        accounts.append(account)


def _merge_search(results):
    """Keep the hit in the mailbox with the most recent conversation."""
    copies = {}
    for result in results:
        for hit in result["hits"]:
            view = result["threads"].get(hit["thread_id"])
            msg = _find_message(view, hit["id"])
            if msg and msg["rfc_id"]:
                copies.setdefault(msg["rfc_id"], []).append((view, msg))

    dropped = set()
    for group in copies.values():
        if len(group) < 2:
            continue
        primary, message = max(group, key=lambda pair: _activity(pair[0]))
        for view, msg in group:
            if view["account"] != primary["account"]:
                _also_in(message, view["account"])
                _also_in(primary, view["account"])
                dropped.add((view["account"], msg["id"]))
    for result in results:
        result["hits"] = [
            h for h in result["hits"] if (result["account"], h["id"]) not in dropped
        ]
        kept = {h["thread_id"] for h in result["hits"]}
        result["threads"] = {k: v for k, v in result["threads"].items() if k in kept}
    return len(dropped)


def _filter_search(result, only):
    if only == "all":
        return result
    hidden = 0
    for part in result.get("results", [result]):
        threads = part["threads"]
        kept = {tid: v for tid, v in threads.items() if _matches_only(v, only)}
        hidden += sum(v is not None for v in threads.values()) - len(kept)
        part["threads"] = kept
        part["hits"] = [h for h in part["hits"] if h["thread_id"] in kept]
    result.update(only=only, only_hidden=hidden)
    return result


async def search_many(
    get_service,
    accounts,
    query,
    max_results=10,
    page_token=None,
    include_ignored=False,
    wait_budget_seconds=45,
    only="all",
):
    _validate_only(only)
    accounts = (
        mailboxes.defaults()
        if accounts is None
        else list(dict.fromkeys(a.strip().lower() for a in accounts if a))
    )
    if not accounts:
        raise ValueError("Specify an account or enable a default mailbox")
    if page_token and len(accounts) != 1:
        raise ValueError("Specify one account for a search page token")
    ours = our_addresses(*accounts)

    async def one(account):
        return await search(
            await get_service(account),
            account,
            query,
            max_results,
            page_token,
            ours=ours,
            include_ignored=include_ignored,
        )

    with retry_budget(wait_budget_seconds):
        if len(accounts) == 1:
            try:
                return _filter_search(await run_mailbox(accounts[0], one), only)
            except Exception as error:
                if not rate_limited(error):
                    raise
                return {
                    "account": accounts[0],
                    "query": query,
                    "hits": [],
                    "threads": {},
                    "incomplete": True,
                    "errors": [failure(accounts[0], error)],
                }
        results, errors = await across(accounts, one)
    for result in results.values():
        errors.extend(result.pop("errors", []))
    merged = _merge_search(results.values())
    result = {
        "incomplete": bool(errors),
        "merged": merged,
        "query": query,
        "accounts": accounts,
        "results": list(results.values()),
        "hidden": sum(r["hidden"] for r in results.values()),
        "errors": errors,
    }
    return _filter_search(result, only)


async def _ignore_rules(service, registry):
    label = await mailboxes.label_id(service, registry["ignore_label"])
    return label, registry["ignore_senders"]


async def _search_hits(service, query, max_results, page_token, all_pages):
    params: Dict[str, Any] = {"userId": "me", "q": query, "maxResults": max_results}
    if page_token:
        params["pageToken"] = page_token
    hits = []
    seen_tokens = {page_token} if page_token else set()
    while True:
        response = await execute(lambda: service.users().messages().list(**params))
        response = response if isinstance(response, dict) else {}
        hits.extend(
            {"id": m["id"], "thread_id": m.get("threadId") or ""}
            for m in response.get("messages") or []
            if isinstance(m, dict) and m.get("id")
        )
        next_page_token = response.get("nextPageToken")
        if not all_pages or not next_page_token:
            break
        if next_page_token in seen_tokens:
            raise ValueError("Gmail returned a repeated search page token")
        seen_tokens.add(next_page_token)
        params["pageToken"] = next_page_token
    return hits, next_page_token


async def _search_views(
    service,
    account,
    ids,
    ours,
    full,
    keep_quotes,
    include_ignored,
    ignore_rules=None,
    cache=None,
    errors=None,
):
    if cache is None:
        cache = {}
    missing = [tid for tid in ids if tid not in cache]
    raw = await fetch_threads(
        service,
        missing,
        full=full,
        log_prefix="gmail_search",
        account=account,
        errors=errors,
    )
    # -label: would lose matches on earlier messages after a new reply, and
    # Gmail's estimate cannot give an exact count of hidden threads.
    registry = mailboxes.load_registry()
    rules = ignore_rules or (
        await _ignore_rules(service, registry) if raw else (None, [])
    )
    threads, hidden = {tid: cache[tid] for tid in ids if tid in cache}, set()
    send_as = _send_as(account, registry)
    for tid, data in raw.items():
        if data:
            data.setdefault("id", tid)
        view = (
            thread_view(
                data,
                account,
                ours,
                with_bodies=full,
                keep_quotes=keep_quotes,
                send_as=send_as,
                registry=registry,
            )
            if data
            else None
        )
        cache[tid] = view
        if view and mailboxes.ignored(data, view, *rules):
            if not include_ignored:
                hidden.add(tid)
                continue
            view["ignored"] = True
        threads[tid] = view
    return threads, hidden


async def search(
    service,
    account: str,
    query: str,
    max_results: int = 10,
    page_token: Optional[str] = None,
    ours: Optional[set] = None,
    full: bool = False,
    keep_quotes: bool = False,
    all_pages: bool = False,
    include_ignored: bool = False,
    ignore_rules=None,
) -> Dict[str, Any]:
    """One page (or all pages) of message hits, with a fetch per distinct thread.

    Returns {account, query, hits: [{id, thread_id}], threads: {tid: view|None},
    next_page_token}. JSON-able.
    """
    hits, next_page_token = await _search_hits(
        service, query, max_results, page_token, all_pages
    )
    errors = []
    threads, hidden = await _search_views(
        service,
        account,
        [h["thread_id"] for h in hits],
        ours if ours is not None else our_addresses(account),
        full,
        keep_quotes,
        include_ignored,
        ignore_rules,
        errors=errors,
    )
    return {
        **({"incomplete": True, "errors": errors} if errors else {}),
        "account": account,
        "query": query,
        "hits": [h for h in hits if h["thread_id"] not in hidden],
        "threads": threads,
        "hidden": len(hidden),
        "next_page_token": next_page_token,
    }


async def read_thread(
    service,
    account: str,
    thread_id: str,
    keep_quotes: bool = False,
    include_links: bool = False,
    ours: Optional[set] = None,
    thread_data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Full thread view with bodies (quotes/signatures stripped by default)."""
    if thread_data is None:
        thread_data = await execute(
            lambda: _thread_request(service, thread_id, True),
            account=account,
            units=THREAD,
        )
        await fetch_attachment_backed_bodies(
            service, thread_data.get("messages", []), account=account
        )
    thread_data = dict(thread_data)
    thread_data.setdefault("id", thread_id)
    return thread_view(
        thread_data,
        account,
        ours,
        with_bodies=True,
        keep_quotes=keep_quotes,
        include_links=include_links,
    )


async def read_message(
    service, account: str, message_id: str, keep_quotes: bool = False
) -> tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    """Load a message and the full thread view used for its compact context."""
    meta = await execute(
        lambda: (
            service.users().messages().get(userId="me", id=message_id, format="minimal")
        ),
        account=account,
    )
    view = await read_thread(
        service, account, meta["threadId"], keep_quotes=keep_quotes
    )
    return view, _find_message(view, message_id)


async def message_context(
    service, account: str, message_id: str, thread_id: Optional[str]
) -> str:
    """Thread-position line for one message; "" when it cannot be determined."""
    if not thread_id or not isinstance(thread_id, str):
        return ""
    try:
        data = await execute(
            lambda: _thread_request(service, thread_id, False),
            account=account,
            units=THREAD,
        )
        if not isinstance(data, dict) or not data.get("messages"):
            return ""
        data.setdefault("id", thread_id)
        return format_message_context(thread_view(data, account), message_id)
    except Exception as error:
        if rate_limited(error):
            return failure(account, error)
        logger.debug(f"[message_context] skipped for {message_id}: {error}")
        return ""


# --------------------------------------------------------------------------
# gmail_query: one declarative plan, one call
# --------------------------------------------------------------------------

STATE_FILTERS = ("any", "our_turn", "their_turn", "draft_pending")


def _matches_state(view: Dict[str, Any], state: str, include_unreplyable=False) -> bool:
    if state in ("our_turn", "their_turn"):
        if state == "our_turn" and view.get("unreplyable") and not include_unreplyable:
            return False
        # A reply from another mailbox only counts if it is newer than this
        # thread's last message (dates are UTC ISO strings, so they sort as text).
        last_here = (view.get("last") or {}).get("date") or ""
        replied_elsewhere = any(
            link["state"].startswith("we_")
            and (link.get("last_date") or "") > last_here
            for link in view.get("also") or []
        )
        if state == "their_turn":
            return view["turn"] == "theirs" or replied_elsewhere
        return view["turn"] == "ours" and not replied_elsewhere
    if state == "draft_pending":
        return view["drafts"] > 0
    return True


def _link(view: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "account": view["account"],
        "thread_id": view["thread_id"],
        "state": view["state"],
        "last_date": (view.get("last") or {}).get("date"),
    }


async def _cross_link(
    views: List[Dict[str, Any]],
    accounts: List[str],
    get_service: ServiceGetter,
    ours: set,
    errors: List[str],
    caches,
    include_unreplyable,
    complete,
) -> None:
    """Mark threads that also exist in another account (same RFC Message-ID),
    so a reply sent from the other mailbox is visible on the row."""
    by_rfc: Dict[str, List[Dict[str, Any]]] = {}
    for view in views:
        for msg in view["messages"]:
            if msg["rfc_id"]:
                by_rfc.setdefault(msg["rfc_id"], []).append(view)

    def add(view, other):
        if other["account"] == view["account"]:
            return
        links = view.setdefault("also", [])
        if not any(
            x["account"] == other["account"] and x["thread_id"] == other["thread_id"]
            for x in links
        ):
            links.append(_link(other))

    for group in by_rfc.values():
        for view in group:
            for other in group:
                add(view, other)

    if not accounts:
        return  # Unfiltered queries only need the links already in hand.

    # A known second delivery does not rule out a reply from a third mailbox.
    # Only check mailboxes not already represented in the results.
    pending = {}
    checks = 0
    for view in views:
        if checks >= MAX_CROSS_CHECKS or not _matches_state(
            view, "our_turn", include_unreplyable
        ):
            continue
        inbound = _find_message(view, view["last"]["id"])
        if not inbound or not inbound["rfc_id"]:
            continue
        rfc_id = inbound["rfc_id"].strip("<>")
        known = {v["account"] for v in by_rfc[inbound["rfc_id"]]}
        known.update(view.get("also_in", []))
        for other_account in accounts:
            if checks >= MAX_CROSS_CHECKS:
                break
            if other_account in known:
                continue
            checks += 1
            pending.setdefault(other_account, []).append((view, rfc_id))

    async def check(other_account):
        service = await get_service(other_account)
        by_id = {}
        for view, rfc_id in pending[other_account]:
            try:
                if rfc_id not in by_id:
                    by_id[rfc_id], _ = await _search_hits(
                        service, f"rfc822msgid:{rfc_id}", 1, None, False
                    )
                hits = by_id[rfc_id]
                found, _ = await _search_views(
                    service,
                    other_account,
                    [h["thread_id"] for h in hits],
                    ours,
                    False,
                    False,
                    True,
                    (None, []),
                    caches[other_account],
                )
                for other in found.values():
                    # Only a thread that really holds that message is a twin.
                    if other and any(
                        m["rfc_id"].strip("<>") == rfc_id for m in other["messages"]
                    ):
                        add(view, other)
                        if other["state"] == view["state"]:
                            _also_in(view, other_account)
            except Exception as error:
                if rate_limited(error):
                    raise
                complete.discard(other_account)
                errors.append(f"{other_account}: cross-check failed: {error}")

    checked, failures = await across(pending, check)
    complete.difference_update(pending.keys() - checked.keys())
    errors.extend(failures)


def _merge_threads(views):
    """Newest first. Absorb a copy only when its latest message is already
    represented, so distinct inbound follow-ups on a shared history survive."""
    seen = {}
    kept = []
    for view in views:
        last = view.get("last") or {}
        msg = _find_message(view, last.get("id"))
        primary = seen.get(msg["rfc_id"]) if msg else None
        if primary and primary["account"] != view["account"]:
            _also_in(primary, view["account"])
            primary.setdefault("also", []).append(_link(view))
            continue
        kept.append(view)
        for message in view["messages"]:
            if (
                message["rfc_id"]
                and not message["trashed"]
                and message["kind"] != "draft"
            ):
                seen.setdefault(message["rfc_id"], view)
    return kept


def _page_cursor(plan, tokens):
    # One Gmail token per active (account, query) pair. Exhausted streams
    # must not restart when another mailbox still has pages.
    data = json.dumps([plan, tokens], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _read_cursor(value, plan):
    offset, _, cursor = str(value or "0").partition(".")
    number, sep, offset_part = offset.partition("-")
    if sep:
        offset = offset_part
    else:
        number = "2" if value else "1"
    try:
        if not offset.isdecimal() or not number.isdecimal() or int(number) < 1:
            raise ValueError
        if not cursor:
            return int(number), int(offset), None
        key, tokens = json.loads(base64.urlsafe_b64decode(cursor + "==="))
        if (
            key != plan
            or not isinstance(tokens, dict)
            or not all(
                isinstance(t, list)
                and len(t) == 2
                and (t[0] is None or isinstance(t[0], str))
                and isinstance(t[1], int)
                and 0 <= t[1] <= 500
                for t in tokens.values()
            )
        ):
            raise ValueError
        return int(number), int(offset), tokens
    except (TypeError, ValueError) as error:
        raise ValueError(
            "Invalid next_page. Repeat the same query and accounts."
        ) from error


def _resume(result, shown, *, people_first=False):
    offset, sep, cursor = str(result.get("page") or "0").partition(".")
    marker = "p" if people_first or offset.startswith("p") else ""
    offset = int(offset.removeprefix("p").split("-")[-1])
    return f"{marker}{result.get('page_number', 1) + 1}-{offset + shown}{sep}{cursor}"


async def run_query(
    get_service: ServiceGetter,
    accounts: Optional[List[str]] = None,
    queries: Optional[List[str]] = None,
    thread_ids: Optional[List[str]] = None,
    max_results: int = 10,
    read_last_n: int = 0,
    state: str = "any",
    keep_quotes: bool = False,
    cross_check: bool = True,
    all_pages: bool = False,
    include_ignored: bool = False,
    include_unreplyable: bool = False,
    next_page: Optional[str] = None,
    wait_budget_seconds: float = 45,
    only: str = "all",
) -> Dict[str, Any]:
    """Run searches (and/or explicit thread ids) on every account, group hits into
    threads, attach reply state, and load bodies when read_last_n > 0.

    Returns {accounts, queries, threads: [view…], matched, errors}. JSON-able.
    """
    if max_results < 1:
        raise ValueError("max_results must be positive")
    _validate_only(only)
    if state not in STATE_FILTERS:
        raise ValueError(f"state must be one of {', '.join(STATE_FILTERS)}")
    accounts = (
        mailboxes.defaults()
        if accounts is None
        else list(dict.fromkeys(a.strip().lower() for a in accounts if a))
    )
    if not accounts:
        raise ValueError("Specify an account or enable a default mailbox")
    queries = [q for q in (queries or []) if q and q.strip()]
    thread_ids = [t for t in (thread_ids or []) if t]
    defaulted = not queries and not thread_ids and state != "any"
    if defaulted:
        queries = ["in:inbox newer_than:14d"]
    if not queries and not thread_ids:
        raise ValueError("Give at least one query or thread id.")
    ours = our_addresses(*accounts)
    full = read_last_n > 0
    queries = list(dict.fromkeys(queries))
    plan = hashlib.sha256(
        json.dumps(
            [accounts, queries, thread_ids, state, max_results]
            + ([only] if only != "all" else [])
        ).encode()
    ).hexdigest()[:12]
    # Text output can stop mid-page in people-first order. JSON cursors
    # keep the original activity order, even if the caller switches formats.
    people_first = str(next_page or "").startswith("p")
    page_number, offset, tokens = _read_cursor(
        next_page[1:] if people_first else next_page, plan
    )
    following = {}
    caches = {a: {} for a in accounts}

    async def collect(account):
        service = await get_service(account)
        # Union overlapping pages, queries and explicit IDs before the HTTP
        # batches. Only one snapshot of a conversation determines its state.
        hits_by_thread: Dict[str, set] = {}
        for index, query in enumerate(queries):
            key = f"{accounts.index(account)}-{index}"
            if tokens is not None and key not in tokens:
                continue
            token, skip = tokens[key] if tokens else (None, 0)
            # Page through distinct thread IDs before fetching their metadata.
            hits, more = await _search_hits(
                service, query, max_results if all_pages else 500, token, all_pages
            )
            grouped = {}
            for hit in hits:
                grouped.setdefault(hit["thread_id"], set()).add(hit["id"])
            ids = list(grouped)
            end = len(ids) if all_pages else skip + max_results
            for tid in ids[skip:end]:
                hits_by_thread.setdefault(tid, set()).update(grouped[tid])
            if more:
                if more == token:
                    raise ValueError("Gmail returned a repeated search page token")
                following[key] = [more, 0]
            if end < len(ids):
                following[key] = [token, end]
        failed = []
        threads, hidden = await _search_views(
            service,
            account,
            [*hits_by_thread, *(thread_ids if tokens is None else [])],
            ours,
            full,
            keep_quotes,
            include_ignored,
            cache=caches[account],
            errors=failed,
        )
        rows = []
        for tid, view in threads.items():
            if view is None:
                # An explicit ID usually exists in only one of the mailboxes.
                if tid in hits_by_thread or len(accounts) == 1:
                    failed.append(f"{account}: thread {tid} could not be read")
                continue
            if tid in hits_by_thread:
                view["hits"] = sorted(hits_by_thread[tid])
            rows.append(view)
        return rows, len(hidden), failed

    with retry_budget(wait_budget_seconds):
        successes, errors = await across(accounts, collect)
        complete = {a for a, (_, _, failed) in successes.items() if not failed}
        views = []
        hidden = 0
        for rows, count, failed in successes.values():
            views.extend(rows)
            hidden += count
            errors.extend(failed)
        views.sort(key=_activity, reverse=True)
        matched = len(views)
        if state == "draft_pending":
            views = [v for v in views if v["drafts"]]
        unique = _merge_threads(views) if len(successes) > 1 else views
        merged = len(views) - len(unique)
        if cross_check and len(successes) > 1:
            available = []
            if state in ("our_turn", "their_turn"):
                available = [a for a in accounts if a in complete]
            await _cross_link(
                unique,
                available,
                get_service,
                ours,
                errors,
                caches,
                include_unreplyable or state == "their_turn",
                complete,
            )
    views = [v for v in unique if _matches_state(v, state, include_unreplyable)]
    only_info = {}
    if only != "all":
        before = len(views)
        views = [v for v in views if _matches_only(v, only)]
        only_info = {"only": only, "only_hidden": before - len(views)}
    if people_first:
        views.sort(key=lambda v: v["automated"])
    views = views[offset:]
    return {
        **only_info,
        "page_number": page_number,
        "complete_mailboxes": len(complete),
        **({"page": str(next_page)} if next_page else {}),
        **(
            {
                "next_page": f"{page_number + 1}-0." + _page_cursor(plan, following),
            }
            if following
            else {}
        ),
        **({"default_query": True} if defaulted else {}),
        "incomplete": bool(errors),
        "drafts": sum(v["drafts"] for v in views),
        "accounts": accounts,
        "queries": queries,
        "state": state,
        "matched": matched,
        "merged": merged,
        "hidden": hidden,
        "threads": views,
        "errors": errors,
    }


def format_query(
    result: Dict[str, Any],
    read_last_n: int = 0,
    max_body_chars: int = 1500,
    include_drafts: bool = True,
    max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
    now: Optional[datetime] = None,
    expand_automated: bool = False,
) -> str:
    """Render run_query output, people first, within max_output_chars.
    Keep a contiguous prefix so next_page resumes at the first omitted row."""
    views = sorted(result["threads"], key=lambda v: v["automated"])
    multi = len(result["accounts"]) > 1
    what = "; ".join(f"'{q}'" for q in result["queries"]) or "thread ids"
    if result.get("default_query"):
        what = "default " + what
    if result.get("incomplete"):
        head = (
            f"{len(views)} threads found in {result['complete_mailboxes']} of "
            f"{len(result['accounts'])} mailboxes · INCOMPLETE · {what} (UTC)"
        )
    else:
        head = (
            f"{len(views)} threads for {what} in {', '.join(result['accounts'])} (UTC)"
        )
    head += " · " + _group_counts(views) + _hidden(result)
    if result.get("merged"):
        head += f" · {result['merged']} merged"
    if result["state"] != "any":
        kept = len(views) + result.get("only_hidden", 0)
        head += f" · filter {result['state']}: kept {kept} of {result['matched']}"
    head += f" · drafts: {result.get('drafts', 0)} unsent"
    lines = error_lines(result["errors"])
    header_index = len(lines)
    lines.append(head)
    used = sum(len(line) + 1 for line in lines)
    shown = 0
    next_page = result.get("next_page")
    reserve = 75 + max(len(next_page or ""), len(_resume(result, len(views))))
    has_automated = any(v["automated"] for v in views)
    previous = None
    for number, view in enumerate(views, 1):
        automated = view["automated"]
        heading = ""
        if has_automated and previous != automated:
            heading = "automated\n" if automated else "people\n"
        previous = automated
        used += len(heading)
        prefix = f"{number}. " + (f"[{view['account']}] " if multi else "")
        compact = automated and not expand_automated
        row = (
            _automated_row(view, now)
            if compact
            else prefix + format_thread_row(view, now)
        )
        block = row
        if read_last_n > 0 and not compact:
            block = prefix + format_thread(
                view, read_last_n, max_body_chars, include_drafts, now
            )
        if block != row and used + len(block) + 1 > max_output_chars - reserve:
            block = row + "\n   (not expanded: output limit)"
        if used + len(block) + 1 > max_output_chars - reserve:
            if shown:
                break
            # Even a pathological subject must not trap the caller on page 0.
            block = (
                prefix
                + "thread "
                + view["thread_id"]
                + f" · reply from: {view['reply_from']} (not expanded: output limit)"
            )
        lines.append(heading + block)
        used += len(block) + 1
        shown += 1
    omitted = len(views) - shown
    if omitted and not result.get("incomplete"):
        lines[header_index] = head.replace(
            f"{len(views)} threads for ", "Threads for ", 1
        )
    paging = f"page {result.get('page_number', 1)} · showing {shown}"
    if omitted or next_page:
        token = _resume(result, shown, people_first=True) if omitted else next_page
        paging += f" · more available: next_page={token}"
    lines.append(paging)
    return "\n".join(lines)


def slim(obj: Any) -> Any:
    """Drop empty values and internal keys so JSON output stays small."""
    if isinstance(obj, dict):
        return {
            key: slim(value)
            for key, value in obj.items()
            if (value not in (None, "", [], {}) or key == "attachments")
            and key not in ("rfc_id", "n")
        }
    if isinstance(obj, list):
        return [slim(item) for item in obj]
    return obj


def query_json(
    result: Dict[str, Any],
    read_last_n: int = 0,
    max_body_chars: int = 1500,
    include_drafts: bool = True,
    max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
) -> Dict[str, Any]:
    """run_query output as a bounded JSON-able dict: only the last read_last_n
    messages per thread (the newest one when 0), bodies capped, and bodies
    dropped from the last threads first when it exceeds max_output_chars."""
    threads = []
    for view in result["threads"]:
        view = dict(view)
        _, messages = _split_messages(
            view["messages"], max(read_last_n, 1), include_drafts
        )
        view["messages"] = [_limit_body(msg, max_body_chars) for msg in messages]
        view["state_text"] = state_text(view)
        threads.append(view)
    out = slim({**result, "threads": threads})
    out.pop("page", None)
    rows = out.get("threads", [])

    def too_big() -> bool:
        return len(json.dumps(out, ensure_ascii=False)) > max_output_chars

    # Shrink from the last (oldest) thread backwards: bodies, then messages,
    # then whole threads (next_page resumes at the first one omitted).
    for index in range(len(rows) - 1, -1, -1):
        if not too_big():
            break
        for msg in rows[index].get("messages", []):
            if msg.pop("body", None) is not None:
                msg["body_omitted"] = "output limit"
            msg.pop("attachments", None)
    for index in range(len(rows) - 1, -1, -1):
        if not too_big():
            break
        rows[index] = {
            key: rows[index][key]
            for key in (
                "account",
                "via",
                "reply_from",
                "automated",
                "attachment_count",
                "thread_id",
                "subject",
                "state_text",
                "also",
                "also_in",
                "unreplyable",
                "ignored",
            )
            if key in rows[index]
        }
    while len(rows) > 1 and too_big():
        rows.pop()
        out["omitted_threads"] = len(threads) - len(rows)
        out["next_page"] = _resume(result, len(rows))
    if rows and too_big():
        rows[0] = {
            k: rows[0][k]
            for k in ("account", "thread_id", "reply_from", "via", "automated")
        }
    return out


async def account_service(
    account: str, tool_name: str = "gmail_query", *, modify=False
):
    """Request modify scope only for explicit ignore label changes."""
    from auth.google_auth import get_authenticated_google_service
    from auth.service_decorator import _resolve_scopes

    service, _email = await get_authenticated_google_service(
        service_name="gmail",
        version="v1",
        tool_name=tool_name,
        user_google_email=account,
        required_scopes=_resolve_scopes("gmail_modify" if modify else "gmail_read"),
    )
    return service


async def query(
    get_service: ServiceGetter,
    accounts: Optional[List[str]] = None,
    queries: Optional[List[str]] = None,
    thread_ids: Optional[List[str]] = None,
    max_results: int = 10,
    read_last_n: int = 0,
    state: str = "any",
    include_drafts: bool = True,
    keep_quotes: bool = False,
    max_body_chars: int = 1500,
    max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
    output: str = "text",
    include_ignored: bool = False,
    include_unreplyable: bool = False,
    next_page: Optional[str] = None,
    wait_budget_seconds: float = 45,
    expand_automated: bool = False,
    only: str = "all",
) -> str:
    """The whole gmail_query operation: run the plan and render it (text or JSON).
    Used unchanged by the MCP tool and by gmail-cli."""
    result = await run_query(
        get_service,
        accounts,
        queries,
        thread_ids,
        max_results=max_results,
        read_last_n=read_last_n,
        state=state,
        only=only,
        keep_quotes=keep_quotes,
        include_ignored=include_ignored,
        include_unreplyable=include_unreplyable,
        next_page=next_page,
        wait_budget_seconds=wait_budget_seconds,
    )
    if output == "json":
        return json.dumps(
            query_json(
                result, read_last_n, max_body_chars, include_drafts, max_output_chars
            ),
            ensure_ascii=False,
        )
    return format_query(
        result,
        read_last_n,
        max_body_chars,
        include_drafts,
        max_output_chars,
        expand_automated=expand_automated,
    )
