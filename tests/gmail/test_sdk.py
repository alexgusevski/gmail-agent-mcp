"""Offline tests for the Gmail scripting API and runner."""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call

import pytest

from gmail import gmail_compact as gc
from gmail import sdk
from tests.gmail import compact_fixtures as fx

PRIMARY = "ops@acme.test"
SUPPORT = "support@acme.test"


@pytest.fixture
def mailboxes(monkeypatch, two_mailboxes):
    hits, threads = fx.mailbox_10()
    services = {
        PRIMARY: fx.build_service(hits, threads, next_page_token="page-2"),
        SUPPORT: fx.build_service([], {}),
    }
    factory = AsyncMock(side_effect=lambda account, **_: services[account])
    monkeypatch.setattr(gc, "account_service", factory)
    monkeypatch.setattr(sdk, "_idle_services", {account: [] for account in services})
    return services, factory


def test_search_uses_explicit_account_and_preserves_pagination(mailboxes):
    services, factory = mailboxes
    result = sdk.search(
        "jane", account=PRIMARY, max_results=3, threads=True, page_token="page-1"
    )

    assert result["account"] == PRIMARY
    assert len(result["hits"]) == 3
    assert result["next_page_token"] == "page-2"
    assert list(result["threads"]) == ["t-kit"]
    assert sdk.render(result) == gc.format_search(result, group_by_thread=True)
    assert json.loads(json.dumps(result)) == result
    assert services[PRIMARY].calls["list"] == [
        {"userId": "me", "q": "jane", "maxResults": 3, "pageToken": "page-1"}
    ]
    factory.assert_awaited_once_with(PRIMARY, tool_name="gmail-py")


def test_thread_selects_messages_and_preserves_compact_text(mailboxes):
    services, factory = mailboxes
    view = sdk.thread("t-kit", last_n=2, include_drafts=False, max_body_chars=20)
    assert [m["id"] for m in view["messages"]] == ["m3", "m4"]
    assert len(view["messages"][-1]["body"]) == 20
    assert view["count"] == 5 and view["drafts"] == 1 and view["turn"] == "ours"

    full = asyncio.run(gc.read_thread(services[PRIMARY], PRIMARY, "t-kit"))
    assert sdk.render(view) == gc.format_thread(full, 2, 20, False)
    quoted = sdk.thread("t-kit", account=PRIMARY.upper(), last_n=3, keep_quotes=True)
    assert [m["id"] for m in quoted["messages"]] == ["m3", "m4", "m5"]
    assert "On Thu, 10 Dec" in quoted["messages"][-1]["body"]
    factory.assert_awaited_once_with(PRIMARY, tool_name="gmail-py")


def test_message_includes_thread_context(mailboxes):
    services, _ = mailboxes
    result = sdk.message("m3")

    assert result["message"]["thread_id"] == "t-kit"
    assert result["context"].startswith(
        "message 3 of 5 in thread t-kit; 2 before (m1, m2)"
    )
    assert "m5(DRAFT)" in result["context"]
    assert "Revised price is 1.95 USD" in sdk.render(result)
    assert services[PRIMARY].calls["message_get"] == [
        {"userId": "me", "id": "m3", "format": "minimal"}
    ]


@pytest.mark.asyncio
async def test_query_uses_both_accounts_and_existing_state_filter(mailboxes):
    services, factory = mailboxes
    matching = fx.single(1)["messages"][0]
    answered = {
        "id": "answered",
        "messages": [
            {**matching, "id": "support-in", "threadId": "answered"},
            fx.msg(
                "support-out",
                "answered",
                2,
                8,
                SUPPORT,
                fx.THEM_EMAIL,
                ["SENT"],
                "We replied from support.",
            ),
        ],
    }
    services[SUPPORT] = fx.build_service(
        [{"id": "support-in", "threadId": "answered"}], {"answered": answered}
    )
    plan = await sdk.aquery("jane", read_last_n=3, state="our_turn")

    factory.assert_has_awaits(
        [call(PRIMARY, tool_name="gmail-py"), call(SUPPORT, tool_name="gmail-py")]
    )
    assert plan["accounts"] == [PRIMARY, SUPPORT]
    assert plan["matched"] == 8
    assert {t["thread_id"] for t in plan["threads"]} == {
        "t-kit",
        "t-s2",
        "t-s3",
        "t-s4",
        "t-s5",
    }
    assert [m["id"] for m in plan["threads"][0]["messages"]] == ["m3", "m4", "m5"]
    assert plan["errors"] == []
    baseline = await gc.run_query(
        lambda account: factory(account, tool_name="gmail-py"),
        [PRIMARY, SUPPORT],
        ["jane"],
        read_last_n=3,
        state="our_turn",
    )
    assert sdk.render(plan) == gc.format_query(baseline, read_last_n=3)


def test_query_all_pages_merges_hits_and_reads_each_thread_once(mailboxes):
    services, _ = mailboxes
    service = services[PRIMARY]
    service.users().messages().list.side_effect = [
        Mock(
            execute=Mock(
                return_value={
                    "messages": [{"id": "m4", "threadId": "t-kit"}],
                    "nextPageToken": "page-2",
                }
            )
        ),
        Mock(
            execute=Mock(
                return_value={
                    "messages": [
                        {"id": "m2", "threadId": "t-kit"},
                        {"id": "s1", "threadId": "t-s1"},
                    ],
                }
            )
        ),
    ]
    plan = sdk.query(
        "newer_than:7d",
        accounts=PRIMARY,
        max_results=2,
        all_pages=True,
        state="our_turn",
    )

    assert service.users().messages().list.call_args_list == [
        call(userId="me", q="newer_than:7d", maxResults=2),
        call(userId="me", q="newer_than:7d", maxResults=2, pageToken="page-2"),
    ]
    assert [c["id"] for c in service.calls["thread_get"]] == ["t-kit", "t-s1"]
    assert [t["thread_id"] for t in plan["threads"]] == ["t-kit", "t-s1"]
    assert plan["threads"][0]["hits"] == ["m2", "m4"]


def test_drafts_only_lists_and_render_accepts_lists(mailboxes):
    services, _ = mailboxes
    drafts = services[SUPPORT].users().drafts()
    drafts.reset_mock()
    response = {
        "drafts": [{"id": "draft-1", "message": {"id": "m5", "threadId": "t-kit"}}]
    }
    drafts.list.return_value.execute.return_value = response

    result = sdk.drafts(SUPPORT, "to:jane", page_token="next")
    assert result == response
    assert drafts.mock_calls == [
        call.list(userId="me", q="to:jane", maxResults=50, pageToken="next"),
        call.list().execute(),
    ]
    assert sdk.render([result, result]) == "\n".join([json.dumps(response)] * 2)


@pytest.mark.asyncio
async def test_gather_limits_concurrency_and_captures_per_call_errors(monkeypatch):
    active = set()
    peak = 0
    ready = asyncio.Event()
    monkeypatch.setattr(sdk, "_idle_services", {PRIMARY: []})
    factory = AsyncMock(side_effect=lambda *args, **kwargs: object())
    monkeypatch.setattr(gc, "account_service", factory)

    async def search(service, account, query, *_, **kwargs):
        nonlocal peak
        assert service not in active
        active.add(service)
        peak = max(len(active), peak)
        if peak == 4:
            ready.set()
        await ready.wait()
        active.remove(service)
        if query == "bad":
            raise ValueError("bad query")
        return {"account": account, "query": query}

    monkeypatch.setattr(gc, "search", search)
    queries = [str(i) if i != 3 else "bad" for i in range(16)]
    result = await asyncio.wait_for(
        sdk.gather(*(sdk.asearch(q, account=PRIMARY) for q in queries)), timeout=5
    )

    assert peak == 4
    assert result[3] == {"error": "bad query", "type": "ValueError"}
    assert [entry.get("query", "bad") for entry in result] == queries
    assert factory.await_count <= 5


def test_module_runner_executes_snippet_and_suppresses_auth_logs():
    code = """
import logging
import sys
from unittest.mock import AsyncMock
from gmail import gmail_compact as gc
from tests.gmail.compact_fixtures import build_service
gc.account_service = AsyncMock(return_value=build_service([], {}))
logging.getLogger('auth.google_auth').warning('auth noise')
logging.getLogger('googleapiclient.discovery').warning('discovery noise')
print(render(search(sys.argv[1], account="ops@acme.test")))
"""
    result = subprocess.run(
        [sys.executable, "-m", "gmail.sdk", "-c", code, "is:unread"],
        capture_output=True,
        check=True,
        text=True,
        cwd=Path(__file__).resolve().parents[2],
        env={
            "GMAIL_CLI_DEBUG": "",
            "GMAIL_QUOTA_DIR": os.environ["GMAIL_QUOTA_DIR"],
            "GMAIL_MAILBOXES_FILE": os.environ["GMAIL_MAILBOXES_FILE"],
        },
    )
    assert result.stdout == "0 results for 'is:unread' in ops@acme.test\n"
    assert result.stderr == ""


def test_runner_executes_script_with_preloaded_names(tmp_path, capsys, monkeypatch):
    script = tmp_path / "job.py"
    script.write_text(
        "import sys\nprint(__name__, render([]), sys.argv[1], __file__)\n"
    )
    monkeypatch.setattr("gmail.cli._configure_logging", lambda: None)
    assert sdk.main([str(script), "--some-arg"]) == 0
    assert capsys.readouterr().out == f"__main__  --some-arg {script}\n"


def test_public_api_only_exposes_ignore_as_gmail_write():
    assert set(sdk.__all__) == {
        "search",
        "thread",
        "message",
        "attachment",
        "aattachment",
        "query",
        "drafts",
        "render",
        "asearch",
        "athread",
        "amessage",
        "aquery",
        "adrafts",
        "gather",
        "mailboxes",
        "amailboxes",
        "ignore",
        "aignore",
    }
    assert not any(
        verb in name
        for name in dir(sdk)
        if not name.startswith("_")
        for verb in ("send", "modify", "delete", "label", "create_draft")
    )
