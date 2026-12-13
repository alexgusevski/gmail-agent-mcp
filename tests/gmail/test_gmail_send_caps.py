import asyncio
import json
import sqlite3
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from fastmcp.exceptions import ToolError

from gmail import gmail_send_caps as caps, gmail_tools, mailboxes
from gmail.gmail_drafts import encode_draft_mime, parse_draft_mime
from tests.gmail.test_draft_gmail_message import _unwrap

PRIMARY, SUPPORT = "ops@acme.test", "support@acme.test"
ALIAS = "support@site.com"
READY_DNS = {"spf": "pass", "dkim": "pass", "dmarc": "pass"}
send = _unwrap(gmail_tools.send_gmail_message)
draft = _unwrap(gmail_tools.manage_gmail_draft)
send_as = _unwrap(gmail_tools.manage_gmail_send_as)


@pytest.fixture(autouse=True)
def sent_mail(two_mailboxes):
    """Use the real quota reader with mock Gmail services in this module."""


@pytest.fixture
def caps_file(tmp_path):
    return tmp_path / "caps.json"


@pytest.mark.parametrize(
    ("config", "cold_reply"),
    [
        ({"site.com": 40}, (40, 120)),
        ({"domains": {"site.com": 40}}, (40, 120)),
        (
            {
                "domains": {"Site.com": {"cold": 40, "reply": 98}},
                "timezone": "Asia/Bangkok",
                "workspace_messages_24h": 2000,
            },
            (40, 98),
        ),
    ],
)
def test_load_formats_and_reload(caps_file, config, cold_reply):
    caps_file.write_text(json.dumps(config))
    assert caps.load_send_caps().limits("site.com") == cold_reply
    caps_file.write_text(
        '{"window_hours": 48, "default": {"cold": 5, "reply": 9}, "exempt": ["Other.com"]}'
    )
    updated = caps.load_send_caps()
    assert updated.window_hours == 48
    assert updated.limits("site.com") == (5, 9)
    assert updated.exempt == {"other.com"}


def test_missing_and_invalid_caps_file(caps_file):
    assert caps.load_send_caps().source == "Built-in defaults (caps file missing)"
    caps_file.write_text('{"domains": {"site.com": true}}')
    limits = caps.load_send_caps()
    assert "unreadable or invalid" in limits.source
    assert limits.default == (20, 60)
    assert not limits.exempt
    caps_file.unlink()
    caps_file.mkdir()
    assert "unreadable or invalid" in caps.load_send_caps().source


def test_default_warmup_counts_weekdays_in_caps_timezone(caps_file):
    caps_file.write_text(
        json.dumps(
            {
                "default": {"cold": 20, "reply": 80},
                "timezone": "Asia/Bangkok",
                "domains": {"site.com": {"dns": READY_DNS}},
            }
        )
    )
    policy = caps.load_send_caps()
    warmup = caps.parse_warmup({"start_date": "2026-12-15"})
    assert warmup.day(date(2026, 12, 14)) == 0
    assert warmup.day(date(2026, 12, 18)) == warmup.day(date(2026, 12, 20)) == 4
    assert warmup.day(date(2026, 12, 21)) == 5
    quota = caps.MailboxQuota(policy, warmup)
    friday = datetime(2026, 12, 18, 16, 59, tzinfo=timezone.utc)
    saturday = friday.replace(minute=59, hour=17)
    assert caps.effective_cap(quota, "site.com", friday)["cold"] == 3
    assert caps.effective_cap(quota, "site.com", saturday) == {
        "cold": 0,
        "total": 15,
        "reason": "warmup_weekend",
    }
    assert warmup.limits(date(2026, 12, 25)) == (0, 15)
    assert warmup.limits(date(2026, 12, 28)) == (3, 15)
    assert warmup.limits(date(2027, 1, 8)) == (8, 15)
    assert warmup.limits(date(2027, 1, 11)) == (8, 30)
    assert warmup.limits(date(2027, 3, 1)) == (15, 30)


def test_effective_cap_min_and_legacy_defaults(caps_file):
    caps_file.write_text(
        json.dumps(
            {
                "timezone": "Asia/Bangkok",
                "default": {"cold": 9, "reply": 50},
                "site.com": {"cold": 2, "reply": 30, "dns": READY_DNS},
                "other.com": {"dns": READY_DNS},
            }
        )
    )
    policy = caps.load_send_caps()
    now = datetime(2026, 12, 15, tzinfo=timezone.utc)
    warmup = caps.parse_warmup(
        {
            "start_date": "2026-12-15",
            "ramp": [{"from_day": 1, "cold": 3, "total": 15}],
        }
    )
    quota = caps.MailboxQuota(policy, warmup)
    assert caps.effective_cap(quota, "site.com", now) == {
        "cold": 2,
        "total": 15,
        "reason": None,
    }
    assert caps.effective_cap(replace(quota, warmup=None), "other.com", now) == {
        "cold": 9,
        "total": 50,
        "reason": None,
    }
    assert caps.effective_cap(
        replace(quota, workspace_sent=1999), "other.com", now
    ) == {
        "cold": 1,
        "total": 1,
        "reason": None,
    }
    assert caps.effective_cap(
        replace(quota, daily_cold=1, daily_sent=14, domain_sent=1), "site.com", now
    ) == {"cold": 1, "total": 1, "reason": None}


def _message(sender, *, labels=(), **headers):
    return {
        "labelIds": labels,
        "payload": {
            "headers": [
                {"name": name, "value": value}
                for name, value in {"From": sender, **headers}.items()
            ]
        },
    }


def _gmail(account=PRIMARY, sent=None, *, alias_default=True):
    service = Mock()
    sent = sent or {}
    messages = service.users().messages()
    messages.list.return_value.execute.return_value = {
        "messages": [{"id": message_id} for message_id in sent]
    }
    messages.get.side_effect = lambda **kwargs: Mock(
        execute=Mock(return_value=sent[kwargs["id"]])
    )
    messages.send.return_value.execute.return_value = {"id": f"new-{account}"}
    service.users().settings().sendAs().list.return_value.execute.return_value = {
        "sendAs": [
            {"sendAsEmail": account, "isPrimary": True, "isDefault": not alias_default},
            {
                "sendAsEmail": ALIAS,
                "verificationStatus": "accepted",
                "isDefault": alias_default,
            },
        ]
    }

    def batch(callback):
        callbacks = []
        return Mock(
            add=Mock(
                side_effect=lambda request, request_id: callbacks.append(
                    (request, request_id)
                )
            ),
            execute=Mock(
                side_effect=lambda: [
                    callback(message_id, request.execute(), None)
                    for request, message_id in callbacks
                ]
            ),
        )

    service.new_batch_http_request.side_effect = batch
    return service


@pytest.mark.asyncio
async def test_quota_counts_both_mailboxes_and_caches_metadata(caps_file, monkeypatch):
    caps_file.write_text(
        '{"window_hours": 2, "exempt": ["acme.test"], "domains": {"site.com": 5, "unused.com": 6}}'
    )
    first = _gmail(
        sent={
            "a": _message(
                "Brand <SUPPORT@site.com>",
                To='"Family, The" <to@example.com>, other@example.com',
                Cc="copy@example.com",
                Bcc="blind@example.com",
            )
        }
    )
    second = _gmail(
        SUPPORT,
        sent={
            "b": _message(ALIAS, To="to@example.com"),
            "c": _message(SUPPORT, To="to@example.com"),
            "d": _message("owner@other.com", To="other@example.com"),
        },
    )
    directory, _ = caps._mailbox_scope(PRIMARY)
    (directory / f"{PRIMARY}.json").touch()
    (directory / f"{SUPPORT}.json").touch()

    @contextmanager
    def clients(service, account, mailbox, directory):
        assert service is {PRIMARY: first, SUPPORT: second}[account]
        yield {PRIMARY: first, SUPPORT: second}[mailbox]

    monkeypatch.setattr(caps, "_mailbox_service", clients)
    monkeypatch.setattr(caps, "time", lambda: 10000)
    clock = Mock(return_value=1)
    monkeypatch.setattr(caps, "monotonic", clock)
    assert (await send_as(first, PRIMARY, "quota")).splitlines() == [
        f"Caps file: {caps_file} | rolling 2h",
        "acme.test  1/exempt",
        "other.com  1/20  (reply cap 60)",
        "site.com  5/5  (reply cap 15)",
        "unused.com  0/6  (reply cap 18)",
    ]
    assert (await send_as(second, SUPPORT, "quota", domain=" SITE.COM ")).splitlines()[
        1:
    ] == ["site.com  5/5  (reply cap 15)"]
    for service in (first, second):
        messages = service.users().messages()
        assert messages.list.call_count == 1
        assert messages.list.call_args.kwargs["q"] == "in:sent after:2800"
        assert messages.get.call_args.kwargs["metadataHeaders"] == [
            "From",
            "To",
            "Cc",
            "Bcc",
        ]
        assert messages.get.call_args.kwargs["format"] == "metadata"
        service.new_batch_http_request.assert_called_once()
    clock.return_value = 62
    await send_as(first, PRIMARY, "quota")
    assert first.users().messages().list.call_count == 2


@pytest.mark.asyncio
async def test_refuses_before_sending_and_reports_default_quota(caps_file):
    service = _gmail(sent={"a": _message(ALIAS, To="old@example.com")})
    caps_file.write_text('{"site.com": 2}')
    with pytest.raises(
        ToolError, match=r"site.com: 1 recipients sent.*cold cap 2.*reply cap 6.*add 2"
    ):
        await send(
            service,
            PRIMARY,
            to="to@example.com",
            bcc="blind@example.com",
            subject="Subject",
            body="Body",
            include_signature=False,
        )
    service.users().messages().send.assert_not_called()
    caps_file.unlink()
    await send(service, PRIMARY, to="to@example.com", subject="Subject", body="Body")
    result = await send_as(service, PRIMARY, "quota", domain="site.com")
    assert result.splitlines() == [
        "Built-in defaults (caps file missing) | rolling 24h",
        "site.com  2/20  (reply cap 60)",
    ]


@pytest.mark.asyncio
async def test_exempt_domain_skips_domain_cap_and_default_alias_is_capped(caps_file):
    caps_file.write_text('{"default": 0, "exempt": ["acme.test"]}')
    service = _gmail()
    options = {"to": "to@example.com", "subject": "Subject", "body": "Body"}
    await send(service, PRIMARY, from_email=PRIMARY, **options)
    service.users().messages().send.assert_called_once()
    with pytest.raises(ToolError, match="site.com:.*cold cap 0"):
        await send(service, PRIMARY, **options)


def _set_thread(service, messages):
    service.users().threads().get.return_value.execute.return_value = {
        "messages": messages
    }


def _set_draft(service, sender):
    message = EmailMessage()
    if sender:
        message["From"] = sender
    message["To"] = "reader@example.com"
    message["Cc"] = "copy@example.com"
    message["Bcc"] = "blind@example.com"
    message["Subject"] = "Re: Subject"
    message["In-Reply-To"] = "<parent@example.com>"
    message["References"] = "<parent@example.com>"
    message.set_content("Body")
    drafts = service.users().drafts()
    drafts.get.return_value.execute.return_value = {
        "message": {"raw": encode_draft_mime(message), "threadId": "thread-a"}
    }
    drafts.send.return_value.execute.return_value = {"id": "sent-draft"}


@pytest.mark.asyncio
@pytest.mark.parametrize("as_draft", [False, True])
async def test_reply_cap_requires_a_non_own_sender(caps_file, as_draft):
    caps_file.write_text('{"domains": {"site.com": {"cold": 0, "reply": 3}}}')
    service = _gmail()
    _set_draft(service, ALIAS)
    _set_thread(
        service,
        [
            _message(ALIAS),
            _message("foreign@example.com", labels=["SENT"]),
            _message("foreign@example.com", labels=["DRAFT"]),
            _message(SUPPORT),
        ],
    )

    async def call():
        if as_draft:
            return await draft(
                service, PRIMARY, "send", "draft-a", reply_to_inbound=True
            )
        return await send(
            service,
            PRIMARY,
            to="reader@example.com",
            subject="Re: Subject",
            body="Body",
            thread_id="thread-a",
            in_reply_to="<parent@example.com>",
            references="<parent@example.com>",
            reply_to_inbound=True,
        )

    with pytest.raises(ToolError, match="requires an inbound message.*thread-a"):
        await call()
    _set_thread(service, [_message("Reader <reader@example.com>")])
    await call()
    assert await send_as(service, PRIMARY, "quota", domain="site.com") == (
        f"Caps file: {caps_file} | rolling 24h\n"
        f"site.com  {3 if as_draft else 1}/0  (reply cap 3)"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_record", ["spf", "dkim", "dmarc", None])
async def test_dns_gate_blocks_cold_and_allows_verified_reply(caps_file, failed_record):
    domains = {"other.com": {"dns": READY_DNS}}
    if failed_record:
        domains["site.com"] = {
            "cold": 3,
            "dns": {**READY_DNS, failed_record: "missing"},
        }
    caps_file.write_text(json.dumps({"domains": domains}))
    service = _gmail()
    options = {"to": "reader@example.com", "subject": "Re: Subject", "body": "Body"}
    with pytest.raises(ToolError, match="dns_not_ready"):
        await send(service, PRIMARY, **options)
    service.users().messages().send.assert_not_called()
    service.users().messages().list.assert_not_called()

    mailboxes.registry_path().write_text(
        json.dumps(
            {
                "mailboxes": [
                    {"address": PRIMARY, "receive_addresses": ["Route@site.com"]}
                ],
            }
        )
    )
    _set_thread(service, [_message("route@site.com")])
    reply = {**options, "thread_id": "thread-a", "reply_to_inbound": True}
    with pytest.raises(ToolError, match="requires an inbound message"):
        await send(service, PRIMARY, **reply)
    _set_thread(service, [_message("reader@example.com")])
    await send(service, PRIMARY, **reply)
    service.users().messages().send.assert_called_once()


@pytest.mark.asyncio
async def test_reply_flag_without_thread_and_forward_are_refused():
    service = _gmail()
    with pytest.raises(ToolError, match="requires a Gmail thread_id"):
        await send(
            service,
            PRIMARY,
            to="to@example.com",
            subject="Subject",
            body="Body",
            reply_to_inbound=True,
        )
    with pytest.raises(ToolError, match="Forwards create a new message"):
        await send(
            service,
            PRIMARY,
            to="to@example.com",
            forward_message_id="original",
            reply_to_inbound=True,
        )
    service.users().messages().send.assert_not_called()


@pytest.mark.asyncio
async def test_forward_uses_cold_cap(caps_file):
    service = _gmail(sent={"original": _message("sender@example.com")})
    caps_file.write_text('{"site.com": 0}')
    with pytest.raises(ToolError, match="site.com:.*cold cap 0"):
        await send(service, PRIMARY, to="to@example.com", forward_message_id="original")
    service.users().messages().send.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored_from,override", [(PRIMARY, ALIAS), (None, None), (ALIAS, None)]
)
async def test_draft_counts_and_sends_the_effective_from_snapshot(
    caps_file, stored_from, override
):
    service = _gmail()
    _set_draft(service, stored_from)
    caps_file.write_text('{"site.com": 2}')
    with pytest.raises(ToolError, match=r"site.com:.*This send would add 3"):
        await draft(service, PRIMARY, "send", "draft-a", from_email=override)
    service.users().drafts().send.assert_not_called()
    caps_file.write_text('{"site.com": 3}')
    await draft(service, PRIMARY, "send", "draft-a", from_email=override)
    outgoing = service.users().drafts().send.call_args.kwargs["body"]["message"]
    assert outgoing["threadId"] == "thread-a"
    assert str(parse_draft_mime(outgoing["raw"])["From"]) == ALIAS


@pytest.mark.asyncio
async def test_recent_send_is_reconciled_with_gmail_and_reservation_is_atomic(
    caps_file,
):
    caps_file.write_text('{"site.com": 1}')
    service = _gmail()
    pending = asyncio.Event()
    finish = asyncio.Event()

    async def deliver():
        pending.set()
        await finish.wait()
        return {"id": "new"}

    first = asyncio.create_task(
        caps.guarded_send(
            service,
            PRIMARY,
            ALIAS,
            ["to@example.com"],
            deliver,
        )
    )
    await pending.wait()
    second = AsyncMock()
    try:
        # Clearing the Gmail cache models an independent MCP server.
        caps._sent_cache.clear()
        with pytest.raises(ToolError, match="cold cap 1"):
            await caps.guarded_send(service, PRIMARY, ALIAS, ["to@example.com"], second)
        second.assert_not_awaited()
    finally:
        finish.set()
        await first
    refreshed = _gmail(sent={"new": _message(ALIAS, To="to@example.com")})
    caps._sent_cache.clear()
    assert (await send_as(refreshed, PRIMARY, "quota", domain="site.com")).splitlines()[
        1
    ] == ("site.com  1/1  (reply cap 3)")
    path = caps._ledger_path(caps._mailbox_scope(PRIMARY))
    assert Path(path).stat().st_mode & 0o777 == 0o600


@pytest.mark.asyncio
async def test_workspace_counts_messages_across_aliases_and_uses_24_hours(
    caps_file, monkeypatch
):
    caps_file.write_text('{"workspace_messages_24h": 2, "window_hours": 2}')
    now = datetime(2026, 12, 15, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(caps, "time", lambda: now)
    recent = _message(PRIMARY, To="a@example.com, b@example.com, c@example.com")
    recent["internalDate"] = str(int((now - 3 * 3600) * 1000))
    expired = _message(PRIMARY, To="a@example.com")
    expired["internalDate"] = str(int((now - 25 * 3600) * 1000))
    service = _gmail(sent={"recent": recent, "expired": expired})
    delivery = AsyncMock(return_value={"id": "new"})
    # The previous ledger format already in users' credential directories.
    with sqlite3.connect(caps._ledger_path(caps._mailbox_scope(PRIMARY))) as db:
        db.execute(
            "CREATE TABLE sends (id INTEGER PRIMARY KEY, mailbox TEXT, message_id TEXT, "
            "sent_at REAL, domain TEXT, recipients INTEGER)"
        )
        db.execute(
            "INSERT INTO sends VALUES (1, ?, 'recent', ?, 'acme.test', 3)",
            (PRIMARY, now - 3 * 3600),
        )
    await caps.guarded_send(service, PRIMARY, ALIAS, ["a@example.com"], delivery)
    with pytest.raises(ToolError, match="0 cold and 0 total available"):
        await caps.guarded_send(service, PRIMARY, PRIMARY, ["a@example.com"], delivery)
    delivery.assert_awaited_once()


@pytest.mark.asyncio
async def test_warmup_budget_shared_across_from_domains(caps_file, monkeypatch):
    caps_file.write_text(
        json.dumps(
            {
                "domains": {
                    domain: {"dns": READY_DNS}
                    for domain in ("site.com", "acme.test", "other.com")
                }
            }
        )
    )
    now = datetime(2026, 12, 15, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(caps, "time", lambda: now)
    mailboxes.registry_path().write_text(
        json.dumps(
            {
                "mailboxes": [
                    {
                        "address": PRIMARY,
                        "warmup": {
                            "start_date": "2026-12-15",
                            "ramp": [{"from_day": 1, "cold": 1, "total": 2}],
                        },
                    }
                ]
            }
        )
    )
    service = _gmail()
    _set_thread(service, [_message("reader@example.com")])
    replies = AsyncMock(return_value={"id": "reply"})
    cold = AsyncMock(return_value={"id": "cold"})
    await caps.guarded_send(
        service,
        PRIMARY,
        ALIAS,
        ["reader@example.com"],
        replies,
        reply_to_inbound=True,
        thread_id="thread-a",
    )
    await caps.guarded_send(service, PRIMARY, PRIMARY, ["reader@example.com"], cold)
    with pytest.raises(ToolError, match="0 cold and 0 total available"):
        await caps.guarded_send(
            service, PRIMARY, "a@other.com", ["reader@example.com"], cold
        )
    cold.assert_awaited_once()
