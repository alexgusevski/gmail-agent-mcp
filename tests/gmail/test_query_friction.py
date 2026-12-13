"""Offline contracts for quota handling, continuations and triage output."""

import asyncio
import json
import re
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock

import pytest
from googleapiclient.errors import HttpError
from httplib2 import Response

from gmail import cli, gmail_compact as gc, mailbox_io as io, mailboxes, sdk
from tests.gmail import compact_fixtures as fx
from tests.gmail.test_compact_views import _query


def quota(seconds=7):
    return HttpError(
        Response({"status": "403", "retry-after": str(seconds)}),
        b"""{"error":{"message":"Quota exceeded for quota metric 'Queries' and limit 'Units per minute per user'"}}""",
    )


@pytest.mark.asyncio
async def test_quota_batch_item_retried_once_and_charged(monkeypatch):
    service = fx.build_service(*fx.mailbox_10())
    original = service.users().threads().get.side_effect
    attempts = []

    def get(**kwargs):
        request = original(**kwargs)
        if kwargs["id"] == "t-kit" and not attempts:
            request.execute.side_effect = quota()
        attempts.append(kwargs["id"])
        return request

    service.users().threads().get.side_effect = get
    sleep = AsyncMock()
    reserve = Mock(return_value=0)
    monkeypatch.setattr(io, "_reserve", reserve)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    result = json.loads(
        await _query(service, query=["x", "y"], thread_ids=["t-kit"], output="json")
    )
    assert not result["incomplete"] and len(result["threads"]) == 7
    assert attempts.count("t-kit") == 2 and len(attempts) == 8
    assert [c.args for c in reserve.call_args_list] == [
        (fx.US, n, count)
        for n, count in [(5, 1), (5, 1), (40, 4), (10, 1), (30, 3), (1, 1)]
    ]
    assert sleep.await_count == 1 and 7 <= sleep.await_args.args[0] <= 7.5


@pytest.mark.asyncio
async def test_exhausted_batch_top_banner_and_partial_json(monkeypatch):
    good = fx.build_service(*fx.mailbox_10())
    bad = fx.build_service(*fx.mailbox_10())
    get = bad.users().threads().get
    get.side_effect = None
    get.return_value.execute.side_effect = quota(3)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    async def service(account):
        return good if account == fx.US else bad

    result = await gc.run_query(service, [fx.US, fx.OTHER], ["x"])
    assert get.call_count == 4 + 6
    assert gc.format_query(result).startswith(
        f"INCOMPLETE: {fx.OTHER} rate-limited, retry in ~3s\n"
    )
    assert gc.query_json(result)["incomplete"] and len(result["threads"]) == 7


@pytest.mark.asyncio
async def test_single_long_retry_after_is_not_retried_early(monkeypatch):
    service = fx.build_service([], {})
    request = service.users().messages().list
    request.side_effect = quota(120)
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    text = await _query(service, state="our_turn")
    assert text.startswith(f"INCOMPLETE: {fx.US} rate-limited, retry in ~120s")
    assert request.call_count == 1 and not sleep.await_count


def test_quota_ledger_is_shared_and_mailbox_scoped(monkeypatch):
    monkeypatch.setattr(io.time, "time", lambda: 1000)
    assert io._reserve(fx.US, 300) == 0
    assert io._reserve(fx.US.upper(), 195) == pytest.approx(1)
    assert io._reserve(fx.OTHER, 300) == 0
    assert sum(io._reserve(fx.US, 195) > 0 for _ in range(58)) == 58
    assert io._reserve(fx.US, 195) == pytest.approx(60)


@pytest.mark.asyncio
async def test_default_and_draft_count():
    service = fx.build_service(*fx.mailbox_10())
    text = await _query(service, state="our_turn", query=" ")
    assert "default 'in:inbox newer_than:14d'" in text.splitlines()[0]
    assert service.calls["list"][0]["q"] == "in:inbox newer_than:14d"
    assert "drafts: 1 unsent" in text.splitlines()[0]
    assert "thread t-done" not in text
    data = json.loads(await _query(service, state="draft_pending", output="json"))
    assert data["drafts"] == 1 and len(data["threads"]) == 1


@pytest.mark.asyncio
async def test_query_continuation_mcp_sdk_cli(monkeypatch):
    service = fx.build_service(*fx.mailbox_10())
    monkeypatch.setattr(sdk, "_idle_services", {fx.US: [service]})
    monkeypatch.setattr(cli, "get_service", AsyncMock(return_value=service))
    first = await _query(service, query="x", max_results=3)
    assert first.splitlines()[-1].startswith(
        "page 1 · showing 3 · more available: next_page="
    )
    assert len(service.calls["thread_get"]) == 3
    page = first.split("next_page=")[1]
    second = await sdk.aquery("x", fx.US, max_results=3, next_page=page)
    last = json.loads(
        await cli.run(
            [
                "query",
                "-a",
                fx.US,
                "-q",
                "x",
                "-n",
                "3",
                "--next-page",
                second["next_page"],
                "--json",
            ]
        )
    )
    assert second["page_number"] == 2 and last["page_number"] == 3
    ids = re.findall(r"\d+\. thread (\S+)", first)
    ids.extend(t["thread_id"] for t in second["threads"] + last["threads"])
    assert len(ids) == len(set(ids)) == 7 and "next_page" not in last


@pytest.mark.asyncio
async def test_output_cap_resumes_contiguous_prefix(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    service = fx.build_service(*fx.mailbox_10())
    for output in ["text", "json"]:
        ids = []
        page = None
        for number in range(1, 8):
            text = await _query(
                service, query="x", output=output, max_output_chars=1000, next_page=page
            )
            assert len(text) <= 1000
            if output == "json":
                data = json.loads(text)
                ids.extend(t["thread_id"] for t in data["threads"])
                assert data["page_number"] == number
                page = data.get("next_page")
            else:
                ids.extend(re.findall(r"\d+\. thread (\S+)", text))
                assert (
                    f"page {number} · showing " in text
                    and "threads not shown" not in text
                )
                page = text.split("next_page=")[1] if "next_page=" in text else None
            if not page:
                break
        assert len(ids) == len(set(ids)) == 7 and not page


@pytest.mark.asyncio
async def test_gmail_cursor_skips_exhausted_mailbox():
    first = fx.build_service([], {})
    second = fx.build_service([], {"t-s1": fx.single(1)})
    listing = second.users().messages().list
    listing.side_effect = [
        Mock(execute=Mock(return_value={"nextPageToken": "other-token"})),
        Mock(
            execute=Mock(return_value={"messages": [{"id": "s1", "threadId": "t-s1"}]})
        ),
    ]

    async def get(account):
        return first if account == fx.US else second

    plan = (get, [fx.US, fx.OTHER], ["x"])
    page = await gc.run_query(*plan)
    end = await gc.run_query(*plan, next_page=page["next_page"])
    assert listing.call_args.kwargs["pageToken"] == "other-token"
    assert len(first.calls["list"]) == 1
    assert end["threads"][0]["thread_id"] == "t-s1" and "next_page" not in end


@pytest.mark.parametrize(
    "source", ["To", "Cc", "Delivered-To", "X-Original-To", "From"]
)
def test_alias_attachment_and_year(source):
    alias = "support@store.example"
    mailboxes.registry_path().write_text(
        json.dumps({"mailboxes": [{"address": fx.US, "send_as": [{"address": alias}]}]})
    )
    message = fx.msg(
        "a",
        "t",
        5,
        10,
        alias if source == "From" else fx.THEM,
        alias if source == "To" else "other@example.test",
        ["SENT"] if source == "From" else ["INBOX"],
        "hi",
    )
    if source in ("Cc", "Delivered-To", "X-Original-To"):
        message["payload"]["headers"].append({"name": source, "value": alias})
    message["payload"]["parts"] = [
        {
            "filename": "quote.pdf",
            "mimeType": "application/pdf",
            "body": {"attachmentId": "a1", "size": 512},
        }
    ]
    thread = {"id": "t", "messages": [message]}
    row = gc.format_thread_row(
        gc.thread_view(thread, fx.US), datetime(2027, 1, 1, tzinfo=timezone.utc)
    )
    assert f"reply from: {alias}" in row and "📎1" in row and "5 Dec 2026" in row
    full = gc.format_thread(gc.thread_view(thread, fx.US, with_bodies=True), now=fx.NOW)
    assert "att#0 quote.pdf" in full.splitlines()[1] and "5 Dec 2026" not in full
    message["payload"].pop("parts")
    assert "att: none" in gc.format_thread(
        gc.thread_view(thread, fx.US, with_bodies=True)
    )
    assert "📎" not in gc.format_thread_row(gc.thread_view(thread, fx.US))


@pytest.mark.asyncio
async def test_partial_batch_keeps_other_threads(monkeypatch):
    service = fx.build_service(*fx.mailbox_10())
    original = service.users().threads().get.side_effect

    def get(**kwargs):
        request = original(**kwargs)
        if kwargs["id"] == "t-s5":
            request.execute.side_effect = quota()
        return request

    service.users().threads().get.side_effect = get
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    data = json.loads(await _query(service, query="x", output="json"))
    assert data["incomplete"] and len(data["threads"]) == 6
    assert data["errors"] == [f"INCOMPLETE: {fx.US} rate-limited, retry in ~7s"]


@pytest.mark.asyncio
async def test_cross_check_uses_cached_thread_and_skips_unfiltered_queries():
    one = fx.build_service([{"id": "s1", "threadId": "t-s1"}], {"t-s1": fx.single(1)})
    two = fx.build_service(
        [],
        {"t-s2": fx.single(2)},
        search_results={
            "x": [{"id": "s2", "threadId": "t-s2"}],
            "rfc822msgid:s1@mail.example": [{"id": "s2", "threadId": "t-s2"}],
        },
    )

    async def get(account):
        return one if account == fx.US else two

    args = (get, [fx.US, fx.OTHER], ["x"])
    await gc.run_query(*args)
    assert len(two.calls["list"]) == 1
    await gc.run_query(*args, state="our_turn")
    assert len(two.calls["list"]) == 3
    assert len(two.calls["thread_get"]) == 2


@pytest.mark.asyncio
async def test_overview_exempt_and_at_cap(monkeypatch):
    mailboxes.registry_path().write_text(
        json.dumps({"mailboxes": [{"address": fx.US}]})
    )
    now = int(datetime.now(timezone.utc).timestamp())
    sent = {}
    for index, site in enumerate(["paid.test", "paid.test", "free.test"]):
        message = fx.msg(
            str(index), "t", 1, 8, "support@" + site, fx.THEM_EMAIL, ["SENT"], "hi"
        )
        message["internalDate"] = str((now - (index + 1) * 3600) * 1000)
        sent[str(index)] = message
    monkeypatch.setattr(mailboxes.caps, "_fetch_sent", AsyncMock(return_value=sent))
    caps = mailboxes.caps.SendCaps(default=(2, 6), exempt=frozenset({"free.test"}))
    monkeypatch.setattr(mailboxes.caps, "load_send_caps", lambda: caps)
    result = await mailboxes.overview(AsyncMock())
    expected = datetime.fromtimestamp(now + 22 * 3600, timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S UTC"
    )
    assert result["domains"]["paid.test"]["next_slot_utc"] == expected
    assert "next_slot_utc" not in result["domains"]["free.test"]
    text = mailboxes.format_overview(result)
    assert "next slot (UTC)" in text and "exempt" in text and expected in text


@pytest.mark.asyncio
async def test_two_quota_failures_recover_without_replaying_other_mailboxes(
    monkeypatch,
):
    monkeypatch.setattr(io, "_reserve", Mock(return_value=0))
    good = fx.build_service(*fx.mailbox_10())
    slow = fx.build_service([], {"t-s1": fx.single(1)})
    listing = slow.users().messages().list
    listing.side_effect = None
    listing.return_value.execute.side_effect = [
        quota(3),
        quota(5),
        {"messages": [{"id": "s1", "threadId": "t-s1"}]},
    ]
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)

    async def service(account):
        return good if account == fx.US else slow

    result = await gc.run_query(
        service, [fx.US, fx.OTHER], ["x"], wait_budget_seconds=10
    )
    assert not result["incomplete"] and result["complete_mailboxes"] == 2
    assert listing.call_count == 3 and len(good.calls["list"]) == 1
    assert len(good.calls["thread_get"]) == 7 and len(slow.calls["thread_get"]) == 1
    first, second = [c.args[0] for c in sleep.await_args_list]
    assert 3 <= first <= 3.5 and 5 <= second <= 5.5


@pytest.mark.asyncio
async def test_incomplete_zero_is_scoped_to_complete_mailboxes(monkeypatch):
    boxes = {f"box{i}@example.test": fx.build_service([], {}) for i in range(6)}
    for svc in list(boxes.values())[:2]:
        svc.users().messages().list.side_effect = quota(1)
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    result = await gc.run_query(
        AsyncMock(side_effect=boxes.get), list(boxes), ["x"], wait_budget_seconds=0
    )
    assert "0 threads found in 4 of 6 mailboxes · INCOMPLETE" in gc.format_query(result)
    assert len(result["errors"]) == 2 and not sleep.await_count


@pytest.mark.asyncio
async def test_wait_budget_shared_across_sequential_reads(monkeypatch):
    monkeypatch.setattr(io, "_reserve", Mock(return_value=0))
    service = fx.build_service([], {})
    listing = service.users().messages().list
    listing.side_effect = None
    listing.return_value.execute.side_effect = [quota(3), {}, quota(3), {}]
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    text = await _query(service, query=["one", "two"], wait_budget_seconds=5)
    assert "0 threads found in 0 of 1 mailboxes · INCOMPLETE" in text
    assert listing.call_count == 3 and sleep.await_count == 1


def test_four_simulated_processes_share_six_mailbox_clocks(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.delenv("GMAIL_REQUESTS_PER_SECOND", raising=False)
    monkeypatch.setattr(io.time, "time", lambda: 1000)
    accounts = [f"box{i}@example.test" for i in range(6)]

    def worker(index):
        # Each reservation opens an independent file descriptor, as separate
        # processes do. Simulate one list, ten thread reads and a labels call.
        return {
            account: [
                (
                    io._reserve(
                        account.upper() if index % 2 else account, units, count
                    ),
                    count,
                )
                for units, count in [(5, 1), (40, 4), (40, 4), (20, 2), (1, 1)]
            ]
            for account in accounts
        }

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(worker, range(4)))
    for account in accounts:
        times = sorted(
            t for result in results for t, n in result[account] for _ in range(n)
        )
        assert len(times) == 48 and times[0] == 0
        assert all(b - a >= 1 for a, b in zip(times, times[4:]))


@pytest.mark.asyncio
async def test_403_halves_shared_request_rate_for_one_minute(monkeypatch):
    monkeypatch.setenv("GMAIL_REQUESTS_PER_SECOND", "6")
    clock = Mock(return_value=1000)
    monkeypatch.setattr(io.time, "time", clock)
    service = fx.build_service([], {})
    service.users().messages().list.side_effect = quota(120)
    await _query(service, query="x")
    clock.return_value = 1059
    assert io._reserve(fx.US.upper(), 5) == 0
    assert io._reserve(fx.US, 5) == pytest.approx(1 / 3)
    assert io._reserve(fx.OTHER, 5) == 0
    assert io._reserve(fx.OTHER, 5) == pytest.approx(1 / 6)
    clock.return_value = 1061
    assert io._reserve(fx.US, 5) == 0
    assert io._reserve(fx.US, 5) == pytest.approx(1 / 6)


@pytest.mark.asyncio
async def test_search_snippet_decodes_entities_once():
    thread = fx.single(1)
    thread["messages"][0]["snippet"] = "A &amp; B&#39;s&nbsp;offer &lt;10 &amp;amp;"
    service = fx.build_service([{"id": "s1", "threadId": "t-s1"}], {"t-s1": thread})
    result = await gc.search_many(AsyncMock(return_value=service), [fx.US], "x")
    assert "A & B's offer <10 &amp;" in gc.format_search(result)


@pytest.mark.asyncio
async def test_mailbox_setup_can_recover_within_same_query(monkeypatch):
    good = fx.build_service([], {})
    delayed = fx.build_service([], {})
    attempts = {fx.US: 0, fx.OTHER: 0}

    async def service(account):
        attempts[account] += 1
        if account == fx.OTHER and attempts[account] < 3:
            raise quota(1)
        return good if account == fx.US else delayed

    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    result = await gc.run_query(service, [fx.US, fx.OTHER], ["x"])
    assert attempts == {fx.US: 1, fx.OTHER: 3}
    assert result["complete_mailboxes"] == 2 and not result["incomplete"]


def test_reply_from_is_mailbox_scoped_and_uses_latest_live_message():
    alias = "support@supply.example"
    unknown = "hello@supply.example"
    mailboxes.registry_path().write_text(
        json.dumps(
            {
                "mailboxes": [
                    {"address": fx.US, "send_as": [{"address": alias}]},
                    {"address": fx.OTHER, "send_as": [{"address": unknown}]},
                ]
            }
        )
    )
    first = fx.msg("one", "t", 1, 1, fx.THEM, alias, ["INBOX"], "Hi")
    last = fx.msg("two", "t", 2, 1, fx.THEM, unknown, ["INBOX"], "Still there?")
    thread = {"id": "t", "messages": [first, last]}
    view = gc.thread_view(thread, fx.US)
    assert (
        view["reply_from"]
        == view["via"]
        == (f"? (sent to {unknown}, not a send-as alias; suggest {alias})")
    )
    assert gc.thread_view(thread, fx.OTHER)["reply_from"] == unknown
    assert view["reply_from"] in gc.format_message_row(view["messages"][0], view)
    last["payload"]["headers"].extend(
        [
            {"name": "Cc", "value": fx.US},
            {"name": "Delivered-To", "value": alias},
        ]
    )
    assert gc.thread_view(thread, fx.US)["reply_from"] == fx.US
    thread["messages"].extend(
        [
            fx.msg("sent", "t", 3, 1, alias, fx.THEM_EMAIL, ["SENT"], "Yes"),
            fx.msg("draft", "t", 4, 1, fx.US, fx.THEM_EMAIL, ["DRAFT"], "Next"),
        ]
    )
    view = gc.thread_view(thread, fx.US)
    assert view["reply_from"] == view["via"] == alias
    assert f"reply from: {alias}" in gc.format_thread(view)


@pytest.mark.parametrize("to", ["undisclosed-recipients:;", "other@elsewhere.test"])
def test_unknown_recipient_suggests_mailbox(to):
    message = fx.msg("a", "t", 1, 1, fx.THEM, to, ["INBOX"], "Hi")
    view = gc.thread_view({"messages": [message]}, fx.US)
    assert view["reply_from"].startswith("? (")
    assert view["reply_from"].endswith(f"suggest {fx.US})")
    assert (to if "@" in to else "Bcc") in view["reply_from"]


@pytest.mark.parametrize(
    ("header", "value", "expected"),
    [
        ("List-Id", "updates.example.org", True),
        ("Precedence", " BULK ", True),
        ("Precedence", "list", True),
        ("Precedence", "junk", True),
        ("Precedence", "normal", False),
        ("Auto-Submitted", "auto-replied", True),
        ("Auto-Submitted", "No; reason=test", False),
    ],
)
def test_only_last_inbound_decides_automation(header, value, expected):
    inbound = fx.msg("i", "t", 1, 1, fx.THEM, fx.US, ["INBOX"], "Digest")
    inbound["payload"]["headers"].append({"name": header, "value": value})
    sent = fx.msg("s", "t", 2, 1, fx.US, fx.THEM, ["SENT"], "Hi")
    sent["payload"]["headers"].append({"name": "List-Id", "value": "out"})
    thread = {"messages": [inbound, sent]}
    assert gc.thread_view(thread, fx.US)["automated"] is expected
    thread["messages"].append(fx.msg("r", "t", 3, 1, fx.THEM, fx.US, ["INBOX"], "News"))
    assert gc.thread_view(thread, fx.US)["automated"] is False


@pytest.mark.asyncio
async def test_people_first_compaction_and_expansion(monkeypatch):
    from tests.gmail.test_compact_views import _search

    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    hits, threads = fx.mailbox_10()
    for message in threads["t-kit"]["messages"]:
        if message["id"] == "m4":
            message["payload"]["headers"].append(
                {"name": "List-Unsubscribe", "value": "<mailto:off@example.org>"}
            )
    threads["t-kit"]["messages"][0]["payload"]["headers"][0]["value"] = "X" * 90
    service = fx.build_service(hits, threads)
    text = await _search(service)
    assert len(service.calls["thread_get"]) == 7
    assert set(
        [
            "To",
            "Cc",
            "Delivered-To",
            "X-Original-To",
            "List-Id",
            "List-Unsubscribe",
            "Precedence",
            "Auto-Submitted",
        ]
    ) <= set(service.calls["thread_get"][0]["metadataHeaders"])
    for output in (
        text,
        await _search(service, group_by_thread=True),
        await _query(service, query="x", read_last_n=3),
    ):
        assert "6 people · 1 automated" in output.splitlines()[0]
        assert (
            output.index("\npeople\n")
            < output.index("thread t-s1")
            < output.index("\nautomated\n")
        )
        line = output.split("\nautomated\n")[1].splitlines()[0]
        assert line.startswith(f"[{fx.US}] Jane Doe · " + "X" * 69 + "… · ")
        assert "thread t-kit" in line and f"reply from: {fx.US}" in line
        assert output.count("thread t-kit") == 1
        assert "Can you do 1.85" not in output
    assert "Can you do 1.85" in await _search(service, expand_automated=True)
    assert "Can you do 1.85" in await _query(
        service, query="x", read_last_n=3, expand_automated=True
    )
    data = json.loads(await _query(service, query="x", output="json"))
    assert [v["automated"] for v in data["threads"]] == [True] + [False] * 6
    assert all(v["reply_from"] == v["via"] == fx.US for v in data["threads"])
    ids = []
    page = None
    for _ in range(7):
        result = await _query(service, query="x", max_output_chars=1000, next_page=page)
        ids.extend(re.findall(r"thread (t-[\w-]+)", result))
        if "next_page=" not in result:
            break
        page = result.split("next_page=")[1]
    assert ids == [v["thread_id"] for v in data["threads"][1:]] + ["t-kit"]
