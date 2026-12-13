"""Offline registry, overview, fan-out and ignore behavior."""

import asyncio
import json
from base64 import b64encode
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from cryptography.hazmat.primitives.asymmetric.rsa import generate_private_key
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from dns import resolver
from googleapiclient.errors import HttpError
from httplib2 import Response

from gmail import (
    cli,
    domain_dns,
    gmail_compact as gc,
    gmail_tools,
    mailboxes as mb,
    sdk,
)
from gmail.mailbox_io import execute
from tests.gmail import compact_fixtures as fx
from tests.gmail.test_compact_views import _unwrap


@pytest.fixture(autouse=True)
def sent_mail():
    """Exercise the actual batch reader against mock services only."""


def registry(n=3, **options):
    boxes = [
        {
            "address": f"box{i}@example.org",
            "purpose": f"Support {i}",
            "default": i != 2,
            "send_as": [],
            "notes": "private",
        }
        for i in range(n)
    ]
    mb.registry_path().write_text(json.dumps({"mailboxes": boxes, **options}))
    return boxes


def test_missing_and_invalid_registry():
    assert mb.defaults() == []
    assert not mb.registry_path().exists()
    mb.registry_path().write_text(
        '{"mailboxes":[{"address":"a@example.org","default":"no"}]}'
    )
    with pytest.raises(ValueError):
        mb.load_registry()


def test_registry_optional_fields_round_trip():
    boxes = registry(1)
    fields = {
        "receive_addresses": ["relay@inbound.example"],
        "warmup": {"start_date": "2026-12-15"},
        "heavy_project": "Operations",
    }
    boxes[0].update(fields)
    mb.registry_path().write_text(json.dumps({"mailboxes": boxes}))
    assert mb.load_registry()["mailboxes"] == boxes
    assert "relay@inbound.example" in gc.our_addresses()


@pytest.mark.asyncio
async def test_refresh_keeps_metadata_and_failed_cache(monkeypatch):
    boxes = registry(ignore_senders=["digest"])
    service = fx.build_service([], {})
    aliases = service.users().settings().sendAs()
    aliases.list.return_value.execute.return_value = {
        "sendAs": [
            {
                "sendAsEmail": "help@Site.test",
                "displayName": "Desk",
                "isDefault": True,
                "signature": "private",
            },
            {"sendAsEmail": "alias@gmail.com"},
        ]
    }

    async def get(account):
        if account == boxes[1]["address"]:
            raise RuntimeError("offline")
        return service

    data, errors = await mb.refresh(get)
    assert errors == ["box1@example.org: RuntimeError: offline"]
    assert data == mb.load_registry() and data["refreshed_at"]
    assert data["mailboxes"][1] == boxes[1]
    other = data["mailboxes"][2]
    assert other["notes"] == "private" and not other["default"]
    assert other["send_as"][0] == {
        "address": "help@site.test",
        "display_name": "Desk",
        "is_default": True,
    }
    assert data["ignore_senders"] == ["digest"]
    assert mb.registry_path().stat().st_mode & 0o777 == 0o600
    monkeypatch.setenv("GMAIL_OUR_ADDRESSES", "me@elsewhere.test")
    ours = gc.our_addresses("a@external.test")
    assert {
        "box2@example.org",
        "help@site.test",
        "@site.test",
        "me@elsewhere.test",
        "alias@gmail.com",
    } <= ours
    assert "@gmail.com" not in ours
    msg = fx.msg("m", "t", 1, 8, "sales@site.test", fx.US, ["INBOX"], "ok")
    assert gc.message_view(msg, fx.US, ours)["kind"] == "ours_other"


@pytest.mark.asyncio
async def test_defaults_all_interfaces(monkeypatch):
    registry()
    expected = ["box0@example.org", "box1@example.org"]
    mock = AsyncMock(side_effect=lambda *a, **kw: fx.build_service([], {}))
    monkeypatch.setattr(gc, "account_service", mock)
    monkeypatch.setattr(sdk, "_idle_services", {a: [] for a in expected})
    for tool in [gmail_tools.gmail_query, gmail_tools.search_gmail_messages]:
        result = await _unwrap(tool)(
            service=fx.build_service([], {}),
            user_google_email=expected[0],
            query="x",
            output="json",
        )
        assert json.loads(result)["accounts"] == expected
    assert (await sdk.aquery("x"))["accounts"] == expected
    assert (await sdk.asearch("x"))["accounts"] == expected
    for args in [["query", "-q", "x"], ["search", "x"]]:
        assert json.loads(await cli.run([*args, "--json"]))["accounts"] == expected
    assert all(c.args[0] in expected for c in mock.await_args_list)


@pytest.mark.asyncio
async def test_overview_six_large_mailboxes(tmp_path, monkeypatch):
    boxes = registry(6)
    (tmp_path / "caps.json").write_text(
        '{"domains":{"shop.example":{"cold":14,"reply":38}}}'
    )
    services = {}
    stamp = int(datetime.now().timestamp() * 1000)
    for i, box in enumerate(boxes):
        m = fx.msg(
            "s",
            "t",
            1,
            8,
            "from@shop.example",
            "a@example.org, b@example.org",
            ["SENT"],
            "sent",
        )
        m["internalDate"] = str(stamp + i * 1000)
        svc = fx.build_service(
            [{"id": "s", "threadId": "t"}], {"t": {"id": "t", "messages": [m]}}
        )
        svc.users().settings().sendAs().list.return_value.execute.return_value = {
            "sendAs": [{"sendAsEmail": box["address"], "isDefault": True}]
            + [{"sendAsEmail": f"support@site{i}-{j}.example"} for j in range(82)]
        }
        services[box["address"]] = svc
    monkeypatch.setattr(
        gc,
        "account_service",
        AsyncMock(side_effect=lambda account, **kw: services[account]),
    )
    monkeypatch.setattr(sdk, "_idle_services", {a: [] for a in services})
    monkeypatch.setattr(mb, "refresh_dns", AsyncMock(return_value=[]))
    result = await sdk.amailboxes(refresh=True)
    assert not result["errors"]
    assert result["domains"]["shop.example"] == {
        "today": 12,
        "rolling": 12,
        "next_slot_utc": datetime.fromtimestamp(
            stamp / 1000 + 86400, timezone.utc
        ).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "cap": 14,
        "reply_cap": 38,
        "exempt": False,
    }
    assert all(b["today"] == 2 and b["alias_count"] == 82 for b in result["mailboxes"])
    text = sdk.render(result)
    assert len(text) < 3000 and text.count("82 aliases") == 6 and "details=true" in text
    assert "shop.example · 12/14 (38)" in text
    assert "sent last 24h / cold cap (reply cap)" in text and "all times UTC" in text
    assert "cold/total today 2/2 used" in text and "support@site" not in text
    assert all("aliases" not in b for b in result["mailboxes"])
    address = boxes[0]["address"]
    assert text == await _unwrap(gmail_tools.gmail_mailboxes)(
        service=services[address], user_google_email=address
    )
    full = json.loads(await cli.run(["mailboxes", "--details", "--json"]))
    assert len(full["mailboxes"][0]["aliases"]) == 82 and not full["omitted_domains"]


@pytest.mark.asyncio
async def test_cli_refresh_checks_dns_and_preserves_caps(tmp_path, monkeypatch):
    (box,) = registry(1)
    box["warmup"] = {"start_date": "2026-12-15"}
    box["heavy_project"] = "Operations"
    mb.registry_path().write_text(json.dumps({"mailboxes": [box]}))
    path = tmp_path / "caps.json"
    path.write_text(
        json.dumps(
            {
                "timezone": "Asia/Bangkok",
                "default": {"cold": 20, "reply": 50},
                "domains": {
                    "ONLY.test": {"cold": 9, "reply": 16, "notes": "keep"},
                    "legacy.test": 8,
                },
                "exempt": [],
            }
        )
    )
    path.chmod(0o640)
    service = fx.build_service([], {})
    service.users().settings().sendAs().list.return_value.execute.return_value = {
        "sendAs": [{"sendAsEmail": "hello@alias.test", "isDefault": True}],
    }
    monkeypatch.setattr(cli, "get_service", AsyncMock(return_value=service))
    clock = Mock()
    clock.now.return_value = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(mb, "datetime", clock)
    public_key = generate_private_key(public_exponent=65537, key_size=2048).public_key()
    key = b64encode(
        public_key.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    )

    def lookup(name, kind, *, search):
        assert not search
        if kind == "MX":
            mx = (
                "route1.mx.cloudflare.net."
                if name == "legacy.test"
                else "smtp.google.com."
            )
            return [SimpleNamespace(exchange=mx)]
        if name.startswith("google._domainkey."):
            return [SimpleNamespace(strings=(b"v=DKIM1; p=" + key[:150], key[150:]))]
        if name.startswith("_dmarc."):
            if name.endswith("only.test"):
                raise resolver.NXDOMAIN()
            return [SimpleNamespace(strings=(b"v=DMARC1; p=none",))]
        if name == "legacy.test":
            return [SimpleNamespace(strings=(b"v=spf1 -all",))]
        return [SimpleNamespace(strings=(b"v=spf1 include:_spf.google.com ~all",))]

    dns = Mock()
    dns.resolve.side_effect = lookup
    monkeypatch.setattr(domain_dns.resolver, "Resolver", Mock(return_value=dns))
    text = await cli.run(["mailboxes", "--refresh", "--details"])
    assert "warmup day 4 · Operations" in text and "0/0 used, 3/15 cap" in text
    assert "spf✓ dkim✓ dmarc✓ mx:google" in text
    assert "spf:fail dkim✓ dmarc✓ mx:cloudflare" in text
    assert "dmarc:missing" in text

    saved = json.loads(path.read_text())
    assert list(saved) == ["timezone", "default", "domains", "exempt"]
    entries = saved["domains"]
    assert list(entries) == ["ONLY.test", "legacy.test", "alias.test", "example.org"]
    assert list(entries["ONLY.test"]) == ["cold", "reply", "notes", "dns"]
    assert entries["ONLY.test"]["notes"] == "keep"
    assert entries["legacy.test"]["cold"] == 8
    assert mb.caps.load_send_caps().limits("legacy.test") == (8, 24)
    assert list(entries["alias.test"]) == ["dns"]
    assert mb.caps.load_send_caps().limits("alias.test") == (20, 50)
    assert datetime.fromisoformat(entries["alias.test"]["dns"]["checked_at"]).tzinfo
    assert path.stat().st_mode & 0o777 == 0o640
    assert dns.resolve.call_count == 16


@pytest.mark.parametrize(("key_size", "accepted"), [(1024, False), (3072, True)])
def test_dkim_checks_key_size(key_size, accepted):
    key = generate_private_key(public_exponent=65537, key_size=key_size).public_key()
    encoded = b64encode(
        key.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    )
    assert domain_dns._valid_dkim(f"v=DKIM1; p={encoded.decode()}") is accepted


@pytest.mark.asyncio
async def test_global_limit_across_queries_and_partial_failure():
    active = peak = 0

    async def get(account):
        nonlocal active, peak
        active += 1
        peak = max(active, peak)
        await asyncio.sleep(0.01)
        active -= 1
        if account.startswith("bad"):
            raise RuntimeError("unavailable")
        return fx.build_service(
            [{"id": "s1", "threadId": "t-s1"}], {"t-s1": fx.single(1)}
        )

    accounts = [f"box{i}@example.org" for i in range(6)] + ["bad@example.org"]
    results = await asyncio.gather(
        *(gc.run_query(get, accounts, ["x"], cross_check=False) for _ in range(2))
    )
    assert peak == 4
    for result in results:
        assert result["matched"] == 6 and len(result["errors"]) == 1
        assert result["merged"] == 5 and len(result["threads"]) == 1
        assert result["threads"][0]["also_in"] == accounts[1:6]
        assert "bad@example.org" in result["errors"][0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,reason,attempts",
    [
        (429, "busy", 6),
        (503, "busy", 6),
        (403, "rateLimitExceeded", 6),
        (403, "forbidden", 1),
    ],
)
async def test_backoff(monkeypatch, status, reason, attempts):
    err = HttpError(Response({"status": str(status)}), reason.encode())
    request = Mock()
    request.return_value.execute.side_effect = err
    sleeper = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleeper)
    with pytest.raises(HttpError):
        await execute(request)
    assert request.call_count == attempts
    assert sleeper.await_count == attempts - 1
    for i, c in enumerate(sleeper.await_args_list):
        assert 2**i <= c.args[0] <= 2**i + 0.5


@pytest.mark.asyncio
async def test_ignore_last_label_all_senders_and_real_reply():
    registry(
        1,
        ignore_label="private/quiet",
        ignore_senders=["@robot.test", "digest", "noreply@vendor.test"],
    )
    threads, hits = {}, []
    for tid, senders in {
        "tag": ["real@vendor.test"],
        "back": ["auto@robot.test", "buyer@vendor.test"],
        "bots": ["job@robot.test", "digest-news@other.test", "noreply@vendor.test"],
        "mixed": ["person@vendor.test", "job@robot.test"],
    }.items():
        messages = [
            fx.msg(
                tid + str(i),
                tid,
                1,
                8 + i,
                a,
                fx.US,
                ["Label_5"] if i == 0 and tid in ("tag", "back") else [],
                "hi",
            )
            for i, a in enumerate(senders)
        ]
        threads[tid] = {"id": tid, "messages": messages}
        hits.append({"id": messages[0]["id"], "threadId": tid})
    svc = fx.build_service(hits, threads)
    svc.users().labels().list.return_value.execute.return_value = {
        "labels": [{"name": "private/quiet", "id": "Label_5"}]
    }
    get = AsyncMock(return_value=svc)
    result = await gc.run_query(
        get, queries=["x", "y"], thread_ids=list(threads), state="our_turn"
    )
    assert {t["thread_id"] for t in result["threads"]} == {"back", "mixed"}
    assert "2 hidden as ignored" in gc.format_query(result)
    assert len(svc.calls["thread_get"]) == len(threads)
    assert svc.users().labels().list.call_count == 1
    visible = await gc.run_query(
        get, thread_ids=list(threads), include_ignored=True, read_last_n=1
    )
    assert gc.format_query(visible, read_last_n=1).count("[ignored]") == 2
    search = await gc.search(svc, fx.US, "x")
    assert (
        "2 hidden as ignored" in gc.format_search(search) and len(search["hits"]) == 2
    )
    shown = await gc.search(svc, fx.US, "x", include_ignored=True)
    for grouped in (False, True):
        assert gc.format_search(shown, grouped).count("[ignored]") == 2


@pytest.mark.asyncio
async def test_ignore_tool_sdk_cli_and_undo(monkeypatch):
    svc = fx.build_service([], {})
    labels = svc.users().labels()
    labels.create.return_value.execute.return_value = {"id": "L"}
    tool = _unwrap(gmail_tools.gmail_ignore)
    result = await tool(
        service=svc,
        user_google_email=fx.US,
        thread_ids=["t", "t"],
        senders=["@Bot.test", "digest"],
    )
    assert result["thread_ids"] == ["t"] and not result["errors"]
    labels.create.assert_called_once_with(userId="me", body={"name": "agent/ignore"})
    modify = svc.users().threads().modify
    modify.assert_called_once_with(userId="me", id="t", body={"addLabelIds": ["L"]})
    labels.list.return_value.execute.return_value = {
        "labels": [{"name": "agent/ignore", "id": "L"}]
    }
    factory = AsyncMock(return_value=svc)
    monkeypatch.setattr(gc, "account_service", factory)
    await sdk.aignore(senders="DIGEST")
    factory.assert_not_awaited()
    assert mb.load_registry()["ignore_senders"] == ["@bot.test", "digest"]
    await cli.run(["ignore", "-a", fx.US, "-t", "t", "--sender", "@bot.test", "--undo"])
    factory.assert_awaited_once_with(fx.US, tool_name="gmail_ignore", modify=True)
    modify.assert_called_with(userId="me", id="t", body={"removeLabelIds": ["L"]})
    assert mb.load_registry()["ignore_senders"] == ["digest"]
    await tool(service=svc, user_google_email=fx.US, senders=["digest"], undo=True)
    assert not mb.load_registry()["ignore_senders"]
    svc.users().threads().delete.assert_not_called()


@pytest.mark.asyncio
async def test_ignore_rejects_system_labels_and_undo_never_creates():
    registry(1, ignore_label="TRASH")
    service = fx.build_service([], {})
    labels = service.users().labels()
    await mb.ignore(service, ["t"], undo=True)
    labels.create.assert_not_called()
    labels.list.return_value.execute.return_value = {
        "labels": [{"name": "TRASH", "type": "system", "id": "TRASH"}]
    }
    with pytest.raises(ValueError, match="user label"):
        await mb.ignore(service, ["t"])
    service.users().threads().modify.assert_not_called()


@pytest.mark.asyncio
async def test_partial_overview_and_retrying_batch_item(monkeypatch):
    monkeypatch.setattr("gmail.mailbox_io._reserve", Mock(return_value=0))
    boxes = registry(2)
    service = fx.build_service([], {})
    request = service.users().messages().list
    request.side_effect = None
    request.return_value.execute.return_value = {"messages": [{"id": "s"}]}
    message = fx.msg("s", "t", 1, 8, "hello@shop.example", fx.US, ["SENT"], "hi")
    message["internalDate"] = str(int(datetime.now().timestamp() * 1000))
    meta = service.users().messages().get
    meta.side_effect = None
    meta.return_value.execute.side_effect = [
        HttpError(Response({"status": "429"}), b"quota"),
        message,
    ]
    sleeper = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleeper)

    async def get(account):
        if account == boxes[1]["address"]:
            raise RuntimeError("offline")
        return service

    result = await mb.overview(get)
    assert result["partial"] and "offline" in result["errors"][0]
    assert result["mailboxes"][1]["today"] is None
    assert result["domains"]["shop.example"]["rolling"] == 1
    assert meta.call_count == 2 and sleeper.await_count == 1


@pytest.mark.asyncio
async def test_calendar_day_differs_from_rolling_window(monkeypatch):
    registry(1)
    now = datetime(2026, 12, 12, 12, tzinfo=timezone.utc)
    clock = Mock()
    clock.now.return_value = now
    monkeypatch.setattr(mb, "datetime", clock)
    service = fx.build_service([], {})
    sent = {}
    for i, hours_ago in enumerate([1, 13, 25]):
        m = fx.msg(str(i), "t", 1, 8, "help@store.example", fx.US, ["SENT"], "hi")
        m["internalDate"] = str(int(now.timestamp() - hours_ago * 3600) * 1000)
        sent[str(i)] = m
    monkeypatch.setattr(mb.caps, "_fetch_sent", AsyncMock(return_value=sent))
    result = await mb.overview(AsyncMock(return_value=service))
    assert result["mailboxes"][0]["today"] == 1
    assert result["mailboxes"][0]["rolling"] == 2
    assert result["domains"]["store.example"]["today"] == 1
    assert result["domains"]["store.example"]["rolling"] == 2


@pytest.mark.asyncio
async def test_overview_lists_all_active_domains_without_alias_lists(monkeypatch):
    registry(1)
    sent = {}
    for i in range(27):
        m = fx.msg(str(i), "t", 1, 8, f"help@store{i}.example", fx.US, ["SENT"], "hi")
        m["internalDate"] = str(int(datetime.now().timestamp() * 1000))
        sent[str(i)] = m
    monkeypatch.setattr(mb.caps, "_fetch_sent", AsyncMock(return_value=sent))
    result = await mb.overview(AsyncMock())
    text = mb.format_overview(result)
    assert len(result["domains"]) == 27
    assert all(f"store{i}.example · 1/" in text for i in range(27))
    assert "+" not in text and result["date"].endswith("UTC")


@pytest.mark.asyncio
async def test_automated_patterns_edit_without_labels_or_ignoring(monkeypatch):
    registry(ignore_senders=["digest"])
    service = Mock()
    tool = _unwrap(gmail_tools.gmail_ignore)
    await tool(
        service=service,
        user_google_email=fx.US,
        senders=["@Bot.Test", "status@news.test"],
        automated=True,
    )
    service.users.assert_not_called()
    factory = AsyncMock()
    monkeypatch.setattr(gc, "account_service", factory)
    await cli.run(
        ["ignore", "--automated", "--sender", "@bot.test", "--sender", "alert"]
    )
    assert mb.load_registry()["automated_senders"] == [
        "@bot.test",
        "status@news.test",
        "alert",
    ]
    await cli.run(["ignore", "--automated", "--sender", "@BOT.TEST", "--undo"])
    await tool(
        service=service,
        user_google_email=fx.US,
        senders=["ALERT"],
        automated=True,
        undo=True,
    )
    factory.assert_not_awaited()
    assert mb.load_registry()["automated_senders"] == ["status@news.test"]
    assert mb.load_registry()["ignore_senders"] == ["digest"]
    with pytest.raises(ValueError, match="sender patterns only"):
        await cli.run(["ignore", "--automated", "-t", "t"])


@pytest.mark.parametrize("patterns", ["bot", [""], [123]])
def test_invalid_automated_senders(patterns):
    registry(automated_senders=patterns)
    with pytest.raises(ValueError, match="automated_senders"):
        mb.load_registry()


@pytest.mark.parametrize("pattern", ["@BOT.test", "status@bot.test", "statUS"])
def test_automated_pattern_last_inbound(pattern):
    registry(automated_senders=[pattern])
    inbound = fx.msg("a", "t", 1, 1, "status@bot.test", fx.US, ["INBOX"], "News")
    reply = fx.msg("b", "t", 2, 1, fx.US, fx.THEM, ["SENT"], "Thanks")
    thread = {"messages": [inbound, reply]}
    assert gc.thread_view(thread, fx.US)["automated"]
    thread["messages"].append(fx.msg("c", "t", 3, 1, fx.THEM, fx.US, ["INBOX"], "Hi"))
    assert not gc.thread_view(thread, fx.US)["automated"]


@pytest.mark.asyncio
async def test_only_filters_mcp_cli_sdk_by_thread_after_state(monkeypatch):
    from tests.gmail.test_compact_views import _query, _search

    registry(automated_senders=["@bot.test"])
    hits, threads = [], {}
    for tid, sender in [
        ("bot", "status@bot.test"),
        ("person", fx.THEM),
        ("done", "status@bot.test"),
    ]:
        messages = [fx.msg(tid, tid, 1, 1, sender, fx.US, ["INBOX"], "News")]
        if tid == "done":
            messages.append(fx.msg("reply", tid, 2, 1, fx.US, sender, ["SENT"], "OK"))
        if tid == "bot":
            messages.append(fx.msg("more", tid, 2, 1, sender, fx.US, ["INBOX"], "More"))
        threads[tid] = {"id": tid, "messages": messages}
        hits.extend({"id": m["id"], "threadId": tid} for m in messages)
    service = fx.build_service(hits, threads)
    factory = AsyncMock(return_value=service)
    monkeypatch.setattr(gc, "account_service", factory)
    monkeypatch.setattr(cli, "get_service", factory)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    assert "1 people · 2 automated" in await _search(service)
    search = await _search(service, only="humans")
    assert "only=humans: hid 2 automated" in search.splitlines()[0]
    assert "thread person" in search and "thread bot" not in search
    assert search == await cli.run(
        ["search", "-a", fx.US, "--only", "humans", "from:jane"]
    )
    query = await _query(service, state="our_turn", only="humans")
    assert "only=humans: hid 1 automated" in query.splitlines()[0]
    assert "thread person" in query and "thread bot" not in query
    assert query == await cli.run(
        ["query", "-a", fx.US, "--state", "our_turn", "--only", "humans"]
    )
    result = await sdk.asearch("x", account=fx.US, only="automated")
    assert set(result["threads"]) == {"bot", "done"}
    assert {h["thread_id"] for h in result["hits"]} == {"bot", "done"}
    plan = await sdk.aquery(accounts=[fx.US], state="our_turn", only="automated")
    assert [v["thread_id"] for v in plan["threads"]] == ["bot"]
    assert plan["hidden"] == 0 and plan["only_hidden"] == 1
    with pytest.raises(ValueError, match="only must"):
        await sdk.asearch("x", account=fx.US, only="bots")
