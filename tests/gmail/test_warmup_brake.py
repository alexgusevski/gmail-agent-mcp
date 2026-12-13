"""Offline tests for the warmup brake and its registry writes."""

import json
from base64 import urlsafe_b64encode
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock

import pytest

from gmail import cli, gmail_send_caps as caps, mailbox_io, mailboxes as mb
from gmail import warmup_brake as brake
from tests.gmail import compact_fixtures as fx

NOW = datetime(2026, 12, 18, 18, tzinfo=timezone.utc)
START = "2026-12-15"
OLD_HOLD = {"day": 1, "since": START, "reason": "Existing hold"}


@pytest.mark.parametrize(
    ("sent", "bounces", "complaints", "reason"),
    [
        (9, 2, 0, None),
        (10, 1, 0, "10.00%"),
        (33, 1, 0, "3.03%"),
        (34, 1, 0, None),
        (99, 3, 0, "3.03%"),
        (100, 3, 0, "3 bounces in 7 days"),
        (0, 3, 0, "3 bounces in 7 days"),
        (0, 0, 1, "1 complaint in 7 days"),
    ],
)
def test_trip_thresholds(sent, bounces, complaints, reason):
    actual = brake.trip_reason(sent, bounces, complaints)
    if reason is None:
        assert actual is None
    else:
        assert reason in actual


def test_hold_freezes_custom_ramp_with_current_day_and_weekends():
    warmup = caps.parse_warmup(
        {
            "start_date": START,
            "ramp": [
                {"from_day": 1, "cold": 1, "total": 10},
                {"from_day": 2, "cold": 2, "total": 20},
                {"from_day": 3, "cold": 3, "total": 30},
            ],
            "hold": {**OLD_HOLD, "day": 2},
        }
    )
    assert warmup.limits(date(2026, 12, 15)) == (1, 10)
    assert warmup.limits(date(2026, 12, 16)) == (2, 20)
    assert warmup.limits(date(2026, 12, 19)) == (0, 20)
    assert warmup.limits(date(2026, 12, 21)) == (2, 20)


def test_hold_preserves_default_ramp_midweek_offset_and_day_zero():
    base = caps.parse_warmup({"start_date": START})
    held = caps.parse_warmup({"start_date": START, "hold": {**OLD_HOLD, "day": 3}})
    assert held.limits(date(2026, 12, 28)) == base.limits(date(2026, 12, 17)) == (2, 15)
    pending = caps.parse_warmup({"start_date": START, "hold": {**OLD_HOLD, "day": 0}})
    assert pending.limits(date(2026, 12, 28)) == (0, 15)


@pytest.mark.parametrize(
    "hold",
    [
        None,
        {**OLD_HOLD, "day": -1},
        {**OLD_HOLD, "day": True},
        {**OLD_HOLD, "reason": " "},
        {**OLD_HOLD, "reason": 4},
        {**OLD_HOLD, "since": "20261215"},
        {"day": 1, "reason": "No date"},
    ],
)
def test_invalid_hold_rejected_in_registry(hold):
    mb.registry_path().write_text(
        json.dumps(
            {
                "mailboxes": [
                    {"address": fx.US, "warmup": {"start_date": START, "hold": hold}}
                ]
            }
        )
    )
    with pytest.raises(ValueError, match="Invalid warmup"):
        mb.load_registry()


@pytest.fixture
def test_clock(monkeypatch):
    monkeypatch.setattr(mb, "datetime", Mock(now=Mock(return_value=NOW)))
    caps.caps_path().write_text('{"timezone":"Asia/Bangkok"}')


def _message(
    mid,
    *,
    subject="Project",
    body="",
    sender=fx.THEM,
    labels=(),
    reply=False,
    age=timedelta(),
    html=False,
):
    message = fx.msg(
        mid, "thread", 18, 18, sender, fx.US, labels, body, subject=subject
    )
    message["internalDate"] = str(int((NOW - age).timestamp() * 1000))
    if reply:
        message["payload"]["headers"].append(
            {"name": "In-Reply-To", "value": "<outreach@example.org>"}
        )
    if html:
        message["payload"]["mimeType"] = "text/html"
    return message


@pytest.mark.asyncio
async def test_delivery_counts_use_gmail_labels_headers_and_reply_bodies(monkeypatch):
    monkeypatch.setattr(mailbox_io, "pace", AsyncMock())
    sent = _message("sent", subject="Address not found", labels=["SENT"])
    sent["payload"]["headers"].extend(
        {"name": name, "value": ", ".join(f"{name}{i}@example.org" for i in range(n))}
        for name, n in [("To", 4), ("Cc", 3), ("Bcc", 2)]
    )
    attachment = _message("attachment", reply=True)
    attachment["payload"]["body"] = {"attachmentId": "body", "size": 18}
    rows = [
        sent,
        _message(
            "daemon",
            sender="Mail Delivery <Mailer-Daemon@example.org>",
            subject="Delivery Status Notification",
            age=timedelta(days=7),
        ),
        _message("postmaster", sender="Postmaster@example.org", labels=["SPAM"]),
        _message("subject", subject="Undeliverable: Project", labels=["TRASH"]),
        _message("footer", body="unsubscribe"),
        _message("quoted", reply=True, body="Thanks.\n\n> Please remove me."),
        _message(
            "html-quote",
            reply=True,
            body="<div>Thanks.</div><blockquote>Spam</blockquote>",
            html=True,
        ),
        _message(
            "html-reply",
            reply=True,
            body="<div>Please stop <b>emailing</b>.</div>",
            html=True,
        ),
        _message("complaint-subject", reply=True, subject="Re: Reported as Spam"),
        _message("draft", reply=True, subject="spam", labels=["DRAFT"]),
        _message(
            "old", subject="Mail delivery failed", age=timedelta(days=7, milliseconds=1)
        ),
        _message("future", subject="Address not found", age=timedelta(milliseconds=-1)),
        attachment,
    ]
    service = fx.build_service([], {"thread": {"messages": rows}})
    first, second = (
        [{"id": row["id"]} for row in page] for page in (rows[:6], rows[5:])
    )
    listing = service.users().messages().list
    listing.side_effect = [
        Mock(execute=Mock(return_value={"messages": first, "nextPageToken": "next"})),
        Mock(execute=Mock(return_value={"messages": second})),
    ]
    service.users().messages().attachments().get.return_value.execute.return_value = {
        "data": urlsafe_b64encode(b"Please unsubscribe").decode(),
        "size": 18,
    }
    assert await brake.delivery_counts(service, NOW) == (10, 3, 3)
    assert [call.kwargs["pageToken"] for call in listing.call_args_list] == [
        None,
        "next",
    ]
    assert all(call.kwargs["includeSpamTrash"] for call in listing.call_args_list)
    assert [m["id"] for m in service.calls["message_get"] if m["format"] == "full"] == [
        "quoted",
        "html-quote",
        "html-reply",
        "attachment",
    ]


@pytest.mark.asyncio
async def test_cli_dry_run_and_atomic_backup_for_eight_seats(test_clock, monkeypatch):
    seats = [f"seat{i}@example.org" for i in range(8)]
    boxes = [{"address": address, "warmup": {"start_date": START}} for address in seats]
    boxes.append({"address": fx.US})
    boxes.append(
        {"address": fx.OTHER, "warmup": {"start_date": START, "hold": OLD_HOLD}}
    )
    path = mb.registry_path()
    original = json.dumps({"mailboxes": boxes, "ignore_senders": ["keep"]})
    path.write_text(original)
    service = AsyncMock(side_effect=lambda address: address)
    monkeypatch.setattr(cli, "get_service", service)

    async def counts(address, _now):
        if address == seats[7]:
            raise RuntimeError("offline")
        return (10, 1, 0) if address in seats[:2] else (9, 2, 0)

    monkeypatch.setattr(brake, "delivery_counts", counts)
    preview = await cli.run(["warmup-brake", "--dry-run"])
    assert [call.args[0] for call in service.await_args_list] == seats
    assert preview.count("would be held at day 4") == 2
    assert f"ERROR {seats[7]}: RuntimeError: offline" in preview
    assert path.read_text() == original
    assert list(path.parent.glob("mailboxes.json*")) == [path]

    result = await cli.run(["warmup-brake"])
    assert result.count("held at day 4") == 2
    (backup,) = path.parent.glob("mailboxes.json.*.bak")
    assert backup.read_text() == original
    assert path.stat().st_mode & 0o777 == 0o600
    saved = mb.load_registry()["mailboxes"]
    assert (
        saved[0]["warmup"]["hold"]
        == saved[1]["warmup"]["hold"]
        == {
            "day": 4,
            "reason": "1 bounce / 10 sent recipients in 7 days (10.00%)",
            "since": "2026-12-19",
        }
    )
    assert saved[-1]["warmup"]["hold"] == OLD_HOLD
    after = path.read_bytes()
    assert "held at day" not in await cli.run(["warmup-brake"])
    assert path.read_bytes() == after
    assert list(path.parent.glob("*.bak")) == [backup]


@pytest.mark.asyncio
async def test_brake_preserves_concurrent_registry_changes(test_clock, monkeypatch):
    path = mb.registry_path()
    latest = {
        "mailboxes": [
            {"address": address, "warmup": {"start_date": START}}
            for address in (fx.US, fx.OTHER)
        ]
    }
    path.write_text(json.dumps(latest))
    monkeypatch.setattr(
        cli, "get_service", AsyncMock(side_effect=lambda address: address)
    )

    async def counts(address, _now):
        if address == fx.US:
            latest["mailboxes"][0]["warmup"]["hold"] = OLD_HOLD
            latest["mailboxes"][1]["notes"] = "Added during Gmail scan"
            path.write_text(json.dumps(latest))
        return (0, 3, 0)

    monkeypatch.setattr(brake, "delivery_counts", counts)
    text = await cli.run(["warmup-brake"])
    assert text.splitlines() == [f"{fx.OTHER} · held at day 4 (3 bounces in 7 days)"]
    first, second = mb.load_registry()["mailboxes"]
    assert first["warmup"]["hold"] == OLD_HOLD
    assert second["notes"] == "Added during Gmail scan"
    (backup,) = path.parent.glob("*.bak")
    assert json.loads(backup.read_text()) == latest


@pytest.mark.asyncio
async def test_mailboxes_refresh_trips_once_and_displays_held_cap(
    test_clock, monkeypatch
):
    monkeypatch.setattr(mailbox_io, "pace", AsyncMock())
    mb.registry_path().write_text(
        json.dumps(
            {
                "mailboxes": [{"address": fx.US, "warmup": {"start_date": START}}],
            }
        )
    )
    notice = _message("bounce", subject="Mail delivery failed")
    first = _message("first", sender="postmaster@example.org")
    second = _message("second", sender="mailer-daemon@example.org")
    service = fx.build_service(
        [{"id": msg["id"]} for msg in [notice, first, second]],
        {"thread": {"messages": [notice, first, second]}},
    )
    service.users().settings().sendAs().list.return_value.execute.return_value = {
        "sendAs": []
    }
    monkeypatch.setattr(cli, "get_service", AsyncMock(return_value=service))
    monkeypatch.setattr(mb, "refresh_dns", AsyncMock(return_value=[]))

    refreshed = json.loads(await cli.run(["mailboxes", "--refresh", "--json"]))
    hold = refreshed["warmup_tripped"][fx.US]
    assert hold == refreshed["mailboxes"][0]["warmup_hold"]
    assert hold == {"day": 4, "reason": "3 bounces in 7 days", "since": "2026-12-19"}
    assert (
        mb.format_overview(refreshed).count("held at day 4 (3 bounces in 7 days)") == 1
    )

    later = NOW + timedelta(days=28)
    monkeypatch.setattr(mb, "datetime", Mock(now=Mock(return_value=later)))
    service.users().messages().list.reset_mock()
    text = await cli.run(["mailboxes", "--refresh"])
    assert "held at day 4 (3 bounces in 7 days)" in text
    assert "0/15 cap" in text
    service.users().messages().list.assert_not_called()
