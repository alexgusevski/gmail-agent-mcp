"""Read recent Gmail delivery signals for one warmup mailbox."""

import re
from datetime import timedelta

from gmail import gmail_send_caps as caps
from gmail.gmail_helpers import (
    fetch_attachment_backed_bodies,
    html_to_text_preserving_breaks,
)
from gmail.mailbox_io import batch_size, execute, read_batch

_BOUNCE_SENDERS = {"mailer-daemon", "postmaster"}
_BOUNCE_SUBJECT = re.compile(
    r"\b(?:delivery status notification|undeliverable|mail delivery failed|address not found)\b",
    re.IGNORECASE,
)
_COMPLAINT = re.compile(
    r"\b(?:spam|unsubscribe|remove\s+me|stop\s+emailing|reported)\b", re.IGNORECASE
)
_HEADERS = ["From", *caps.RECIPIENT_HEADERS, "Subject", "In-Reply-To", "References"]


def trip_reason(sent, bounces, complaints):
    if complaints:
        noun = "complaint" if complaints == 1 else "complaints"
        return f"{complaints} {noun} in 7 days"
    if sent >= 10 and 100 * bounces > 3 * sent:
        noun = "bounce" if bounces == 1 else "bounces"
        return f"{bounces} {noun} / {sent} sent recipients in 7 days ({bounces / sent:.2%})"
    if bounces >= 3:
        return f"{bounces} bounces in 7 days"
    return None


async def _recent_ids(messages, after):
    ids = []
    token = None
    seen_tokens = set()
    while True:
        page = await execute(
            lambda: messages.list(
                userId="me",
                q=f"after:{int(after.timestamp()) - 1} -in:drafts",
                includeSpamTrash=True,
                maxResults=500,
                pageToken=token,
                fields="messages(id),nextPageToken",
            )
        )
        ids.extend(item["id"] for item in page.get("messages", []))
        token = page.get("nextPageToken")
        if not token:
            return list(dict.fromkeys(ids))
        if token in seen_tokens:
            raise ValueError("Gmail returned a repeated warmup search page token")
        seen_tokens.add(token)


async def _read_messages(service, ids, **options):
    messages = service.users().messages()
    size = batch_size()
    for start in range(0, len(ids), size):
        results = await read_batch(
            service,
            ids[start : start + size],
            lambda mid: messages.get(userId="me", id=mid, **options),
            single=True,
        )
        for item in results.values():
            if item["error"] is not None:
                raise item["error"]
            yield item["data"]


async def delivery_counts(service, now):
    # Import lazily because Gmail's body and compact views import mailboxes.
    from gmail.gmail_compact import strip_quotes_and_signature
    from gmail.gmail_tools import _extract_message_bodies

    after = now - timedelta(days=7)
    ids = await _recent_ids(service.users().messages(), after)
    earliest, latest = after.timestamp() * 1000, now.timestamp() * 1000
    sent = bounces = complaints = 0
    reply_ids = []
    async for message in _read_messages(
        service,
        ids,
        format="metadata",
        metadataHeaders=_HEADERS,
        fields="id,labelIds,internalDate,payload(headers)",
    ):
        labels = message.get("labelIds", [])
        if "DRAFT" in labels or not earliest <= int(message["internalDate"]) <= latest:
            continue
        if "SENT" in labels:
            sent += len(
                caps._addresses(caps._header_values(message, "to", "cc", "bcc"))
            )
            continue
        senders = caps._addresses(caps._header_values(message, "from"))
        subject = " ".join(caps._header_values(message, "subject"))
        if _BOUNCE_SUBJECT.search(subject) or any(
            sender.split("@", 1)[0] in _BOUNCE_SENDERS for sender in senders
        ):
            bounces += 1
        elif senders and any(caps._header_values(message, "in-reply-to", "references")):
            if _COMPLAINT.search(subject):
                complaints += 1
            else:
                reply_ids.append(message["id"])

    async for reply in _read_messages(
        service, reply_ids, format="full", fields="id,payload"
    ):
        errors = await fetch_attachment_backed_bodies(service, [reply])
        bodies = _extract_message_bodies(reply.get("payload") or {})
        # Preserve attribution lines in HTML so the quote stripper can see them.
        body = bodies["text"] or html_to_text_preserving_breaks(
            bodies["html"], skip_blockquotes=True
        )
        authored, _ = strip_quotes_and_signature(body)
        if _COMPLAINT.search(authored):
            complaints += 1
        elif errors:
            raise ValueError("Could not read a reply body for the warmup check")
    return sent, bounces, complaints
