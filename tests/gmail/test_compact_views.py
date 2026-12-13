"""Compact, thread-aware Gmail output: search (A), thread read (B), message
context (C), gmail_query (D) and gmail-cli (E). All offline, mocked services."""

import json

import pytest

from gmail import cli, gmail_compact as gc
from gmail.gmail_tools import (
    get_gmail_message_content,
    get_gmail_thread_content,
    get_gmail_threads_content_batch,
    gmail_query,
    search_gmail_messages,
)
from tests.gmail import compact_fixtures as fx


def _unwrap(tool):
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    async def instant(_seconds):
        return None

    monkeypatch.setattr("asyncio.sleep", instant)


@pytest.fixture
def mailbox():
    hits, threads = fx.mailbox_10()
    return fx.build_service(hits, threads)


async def _search(service, **kwargs):
    kwargs.setdefault("accounts", [fx.US])
    return await _unwrap(search_gmail_messages)(
        service=service, query="from:jane", user_google_email=fx.US, **kwargs
    )


# ---------------------------------------------------------------- A: search


@pytest.mark.asyncio
async def test_search_row_has_headers_snippet_labels_and_thread_context(mailbox):
    result = await _search(mailbox)
    lines = result.splitlines()

    assert lines[0].startswith("10 msgs in 7 threads for 'from:jane' in ")
    assert lines[1] == (
        "1. 11 Dec 09:00 · Jane Doe <jane@vendor.test> → me@ourco.test"
        " · Re: Kit quote · reply from: me@ourco.test [UNREAD INBOX]"
    )
    assert lines[2] == "   Thanks. Can you do 1.85 if we take 16?"
    assert lines[3] == (
        "   id m4 · msg 4/5 in thread t-kit (latest) · THEY replied last"
        " · 1 DRAFT pending (unsent)"
    )
    # A hit in a thread we already answered says so on the row itself.
    assert (
        "id d1 · msg 1/2 in thread t-done · last: SENT by us 7 Dec 10:00"
        " · WE replied last" in result
    )
    # The draft hit is marked as ours and unsent.
    assert "DRAFT by us (unsent) → jane@vendor.test" in result
    assert "THEY wrote last, no reply from us" in result


@pytest.mark.asyncio
async def test_search_has_no_emoji_links_or_usage_block(mailbox):
    result = await _search(mailbox)
    assert "http" not in result
    assert "USAGE" not in result and "PAGINATION" not in result
    assert all(ord(ch) < 0x2700 for ch in result)


@pytest.mark.asyncio
async def test_search_costs_one_list_and_one_metadata_get_per_thread(mailbox):
    await _search(mailbox)
    assert len(mailbox.calls["list"]) == 1
    assert len(mailbox.calls["thread_get"]) == 7
    assert {c["format"] for c in mailbox.calls["thread_get"]} == {"metadata"}
    assert mailbox.calls["message_get"] == []


@pytest.mark.asyncio
async def test_search_group_by_thread_gives_one_row_per_thread(mailbox):
    result = await _search(mailbox, group_by_thread=True)
    rows = [ln for ln in result.splitlines()[1:] if ln[:1].isdigit()]
    assert len(rows) == 7
    assert rows[0] == (
        "1. thread t-kit · Kit quote · 5 msgs (1 by us, 3 by them, 1 draft) · reply from: me@ourco.test [UNREAD]"
    )
    assert (
        "   last: from jane@vendor.test 11 Dec 09:00 · THEY replied last"
        " · 1 DRAFT pending (unsent)" in result.splitlines()
    )
    assert "   last: SENT by us 7 Dec 10:00 · WE replied last" in result.splitlines()


@pytest.mark.asyncio
async def test_search_pagination_and_page_token():
    hits, threads = fx.mailbox_10()
    service = fx.build_service(hits, threads, next_page_token="tok-2")
    result = await _search(service, page_token="tok-1", page_size=3)
    assert "more: page_token=tok-2" in result.splitlines()[0]
    assert service.calls["list"][0]["pageToken"] == "tok-1"
    assert service.calls["list"][0]["maxResults"] == 3


@pytest.mark.asyncio
async def test_search_degrades_one_row_when_a_thread_cannot_be_read():
    hits, threads = fx.mailbox_10()
    del threads["t-s3"]
    result = await _search(fx.build_service(hits, threads))
    assert "id s3 · thread t-s3 · details unavailable" in result
    assert "id s4 · msg 1/1 in thread t-s4" in result


@pytest.mark.asyncio
async def test_search_empty_and_json():
    empty = await _search(fx.build_service([], {}))
    assert empty == f"0 results for 'from:jane' in {fx.US}"

    hits, threads = fx.mailbox_10()
    data = json.loads(await _search(fx.build_service(hits, threads), output="json"))
    assert [h["id"] for h in data["hits"]][:2] == ["m4", "m2"]
    view = data["threads"]["t-kit"]
    assert view["state"] == "they_replied_last" and view["drafts"] == 1
    assert view["turn"] == "ours"


# ---------------------------------------------------------- B: thread read


async def _thread(service, **kwargs):
    return await _unwrap(get_gmail_thread_content)(
        service=service, thread_id="t-kit", user_google_email=fx.US, **kwargs
    )


@pytest.mark.asyncio
async def test_thread_summary_and_message_heads(mailbox):
    lines = (await _thread(mailbox)).splitlines()
    assert lines[0] == (
        "thread t-kit · Kit quote · me@ourco.test · 5 msgs (1 by us, 3 by them,"
        " 1 draft) · reply from: me@ourco.test · last: from jane@vendor.test 11 Dec 09:00"
        " · THEY replied last · 1 DRAFT pending (unsent)"
    )
    heads = [ln for ln in lines if ln.startswith("[")]
    assert heads[0] == (
        "[1/5] 8 Dec 08:00 · Jane Doe <jane@vendor.test> → me@ourco.test"
        " · INBOX · id m1 · att: none"
    )
    assert (
        heads[2]
        == "[3/5] 10 Dec 15:00 · SENT by us → jane@vendor.test · id m3 · att: none"
    )
    assert heads[4] == (
        "[5/5] 11 Dec 16:00 · DRAFT by us (unsent) → jane@vendor.test · id m5 · att: none"
    )


@pytest.mark.asyncio
async def test_thread_strips_quotes_and_signatures_by_default(mailbox):
    result = await _thread(mailbox)
    assert "wrote:" not in result
    assert "\n>" not in result
    assert "OurCo Inc" not in result and "Sent from my iPhone" not in result
    assert "Revised price is 1.95 USD per kit on 12 months." in result
    assert "(cut: 188 chars of quoted history/signature)" in result

    kept = await _thread(mailbox, keep_quotes=True)
    assert "wrote:" in kept and "OurCo Inc" in kept
    assert "> We need it before Friday." in kept


@pytest.mark.asyncio
async def test_thread_last_n_max_body_chars_and_hidden_drafts(mailbox):
    result = await _thread(mailbox, last_n=2, max_body_chars=10)
    heads = [ln for ln in result.splitlines() if ln.startswith("[")]
    assert [h.split("]")[0] for h in heads] == ["[4/5", "[5/5"]
    assert "(3 earlier not shown: 1:m1, 2:m2, 3:m3)" in result
    assert "chars truncated)" in result

    no_drafts = await _thread(mailbox, include_drafts=False)
    assert "[5/5]" not in no_drafts
    # ... but the summary still warns that a draft exists.
    assert "1 DRAFT pending (unsent)" in no_drafts.splitlines()[0]


@pytest.mark.asyncio
async def test_threads_batch_uses_the_same_compact_view(mailbox):
    single = await _thread(mailbox)
    batch = await _unwrap(get_gmail_threads_content_batch)(
        service=mailbox, thread_ids=["t-kit", "t-done"], user_google_email=fx.US
    )
    first, second = batch.split("\n---\n")
    assert first == single
    assert second.startswith("thread t-done · A100 stock · ")
    assert "WE replied last" in second.splitlines()[0]


def test_reply_from_our_other_account_counts_as_us():
    tid = "t-x"
    thread = {
        "id": tid,
        "messages": [
            fx.msg("x1", tid, 5, 8, fx.THEM, fx.US, ["INBOX"], "Any update?"),
            fx.msg(
                "x2",
                tid,
                5,
                9,
                f"Support <{fx.OTHER}>",
                fx.THEM_EMAIL,
                ["INBOX"],
                "Yes, shipped today.",
                cc=fx.US,
            ),
        ],
    }
    view = gc.thread_view(thread, fx.US)
    assert view["state"] == "we_replied_last" and view["turn"] == "theirs"
    assert (
        "last: by us from other account support@ourco.test 5 Dec 09:00"
        " · WE replied last" in gc.state_text(view, fx.NOW)
    )


def test_sent_from_alias_is_named():
    tid = "t-a"
    thread = {
        "id": tid,
        "messages": [
            fx.msg(
                "a1",
                tid,
                5,
                8,
                "Shop <support@shop.test>",
                fx.THEM_EMAIL,
                ["SENT"],
                "Hello",
            )
        ],
    }
    view = gc.thread_view(thread, fx.US)
    assert "SENT by us as support@shop.test" in gc.state_text(view, fx.NOW)
    assert view["state"] == "we_wrote_no_reply"


@pytest.mark.parametrize(
    "body, kept, gone",
    [
        (
            "New text\n\nOn Mon, 1 Dec 2026, A <a@b.c> wrote:\n> old\n> older",
            "New text",
            "old",
        ),
        (
            "Nytt svar\n\nDen tors 10 dec. 2026 kl. 09:12 skrev A <a@b.c>:\n> gammalt",
            "Nytt svar",
            "gammalt",
        ),
        (
            "Top\n\nOn Mon, 1 Dec 2026 at 10:00, Some Long Name\n<a@b.c> wrote:\n> old",
            "Top",
            "old",
        ),
        (
            "Reply here\n\nFrom: A <a@b.c>\nSent: Monday\nTo: B\nSubject: Hi\n\nold text",
            "Reply here",
            "old text",
        ),
        ("Hi\n\n-----Original Message-----\nFrom: x\nold", "Hi", "old"),
        ("Body line\n-- \nName\nCompany", "Body line", "Company"),
    ],
)
def test_strip_quotes_and_signature(body, kept, gone):
    cleaned, removed = gc.strip_quotes_and_signature(body)
    assert kept in cleaned
    assert gone not in cleaned
    assert removed > 0


def test_strip_keeps_inline_replies_and_forwards():
    inline = (
        "On Mon, 1 Dec 2026, A <a@b.c> wrote:\n> Price?\n1.95 USD\n> Term?\n12 months"
    )
    cleaned, _ = gc.strip_quotes_and_signature(inline)
    assert cleaned == "1.95 USD\n12 months"

    forward = "FYI\n\n---------- Forwarded message ---------\nFrom: A <a@b.c>\nDate: x\nSubject: y\nTo: z\n\nThe forwarded content"
    cleaned, _ = gc.strip_quotes_and_signature(forward)
    assert "The forwarded content" in cleaned

    plain = "From: our warehouse we ship daily.\nSecond line."
    assert gc.strip_quotes_and_signature(plain) == (plain, 0)


# ------------------------------------------------------ C: single message


@pytest.mark.asyncio
async def test_message_read_starts_with_thread_context(mailbox):
    result = await _unwrap(get_gmail_message_content)(
        service=mailbox, message_id="m3", user_google_email=fx.US
    )
    assert result.splitlines()[0] == (
        "message 3 of 5 in thread t-kit; 2 before (m1, m2); 2 after (m4, m5(DRAFT))"
        " · this one: SENT by us · last: from jane@vendor.test 11 Dec 09:00"
        " · THEY replied last · 1 DRAFT pending (unsent) · reply from: me@ourco.test"
    )
    assert "Revised price is 1.95" in result

    without = await _unwrap(get_gmail_message_content)(
        service=mailbox, message_id="m3", user_google_email=fx.US, thread_context=False
    )
    assert without.startswith("Subject: ")


# ------------------------------------------------------- D: gmail_query


async def _query(service, **kwargs):
    kwargs.setdefault("accounts", [fx.US])
    return await _unwrap(gmail_query)(
        service=service, user_google_email=fx.US, **kwargs
    )


@pytest.mark.asyncio
async def test_query_searches_groups_and_reads_last_messages_in_one_call(mailbox):
    result = await _query(mailbox, query="from:jane", read_last_n=3)
    lines = result.splitlines()
    assert lines[0].startswith("7 threads for 'from:jane' in me@ourco.test")
    # Newest thread first, expanded with its last 3 messages incl. the draft.
    assert lines[1].startswith("1. thread t-kit · Kit quote · me@ourco.test · 5 msgs")
    assert "(2 earlier not shown: 1:m1, 2:m2)" in result
    assert "[5/5] 11 Dec 16:00 · DRAFT by us (unsent)" in result
    assert "1.88 at 16 kits works for us." in result
    # One list call, one full fetch per thread, nothing else.
    assert len(mailbox.calls["list"]) == 1
    assert len(mailbox.calls["thread_get"]) == 7
    assert {c["format"] for c in mailbox.calls["thread_get"]} == {"full"}


@pytest.mark.asyncio
async def test_query_state_filter_and_rows_only(mailbox):
    result = await _query(mailbox, query="from:jane", state="their_turn")
    assert "filter their_turn: kept 1 of 7" in result.splitlines()[0]
    assert "thread t-done" in result and "thread t-kit" not in result

    drafts = await _query(mailbox, query="from:jane", state="draft_pending")
    assert "kept 1 of 7" in drafts and "thread t-kit" in drafts


@pytest.mark.asyncio
async def test_query_output_is_bounded(mailbox):
    result = await _query(
        mailbox, query="from:jane", read_last_n=5, max_output_chars=1000
    )
    assert len(result) <= 1000
    assert (
        "(not expanded: output limit)" in result or "more threads not shown" in result
    )

    data = json.loads(
        await _query(
            mailbox,
            query="from:jane",
            read_last_n=5,
            max_output_chars=3000,
            output="json",
        )
    )
    assert len(json.dumps(data, ensure_ascii=False)) <= 3000
    assert len(data["threads"]) == 7


@pytest.mark.asyncio
async def test_query_reads_explicit_thread_ids_and_rejects_empty_plan(mailbox):
    result = await _query(mailbox, thread_ids=["t-done"], read_last_n=1)
    assert "[2/2] 7 Dec 10:00 · SENT by us" in result
    with pytest.raises(Exception, match="at least one query or thread id"):
        await _query(mailbox)


def _other_mailbox(search_results=None):
    """support@ mailbox: received the same question s1 and answered it."""
    tid = "o-1"
    thread = {
        "id": tid,
        "messages": [
            fx.msg(
                "o1",
                tid,
                2,
                7,
                fx.THEM,
                fx.OTHER,
                ["INBOX"],
                "Question number 1",
                subject="Question 1",
                rfc="<s1@mail.example>",
            ),
            fx.msg(
                "o2",
                tid,
                2,
                11,
                f"Support <{fx.OTHER}>",
                fx.THEM_EMAIL,
                ["SENT"],
                "Answered from support.",
                subject="Re: Question 1",
            ),
        ],
    }
    hits = [{"id": "o1", "threadId": tid}]
    return fx.build_service(hits, {tid: thread}, search_results=search_results)


@pytest.mark.asyncio
async def test_query_two_accounts_shows_reply_sent_from_the_other_mailbox(
    mailbox, monkeypatch
):
    other = _other_mailbox()

    async def other_service(account, tool_name="gmail_query"):
        assert account == fx.OTHER
        return other

    monkeypatch.setattr(gc, "account_service", other_service)
    result = await _query(mailbox, query="from:jane", accounts=[fx.US, fx.OTHER])
    assert "1 merged" in result.splitlines()[0]
    assert "WE replied last · also in: me@ourco.test" in result
    assert "[support@ourco.test] thread o-1" in result
    assert "thread t-s1" not in result

    # "our_turn" must not list a thread that the other account already answered.
    ours = await _query(
        mailbox, query="from:jane", accounts=[fx.US, fx.OTHER], state="our_turn"
    )
    assert "thread t-s1" not in ours
    assert "thread t-s2" in ours and "thread t-kit" in ours


@pytest.mark.asyncio
async def test_query_cross_checks_other_account_by_message_id(mailbox, monkeypatch):
    # The other mailbox does not match the search itself, only the rfc822msgid lookup.
    other = _other_mailbox(
        search_results={
            "rfc822msgid:s1@mail.example": [{"id": "o1", "threadId": "o-1"}]
        }
    )

    async def other_service(account, tool_name="gmail_query"):
        return other

    monkeypatch.setattr(gc, "account_service", other_service)
    result = await _query(
        mailbox, query="from:jane", accounts=[fx.US, fx.OTHER], state="our_turn"
    )
    assert "thread t-s1" not in result
    assert "kept 5 of 7" in result.splitlines()[0]


@pytest.mark.asyncio
async def test_query_reports_an_account_that_fails(mailbox, monkeypatch):
    async def broken(account, tool_name="gmail_query"):
        raise RuntimeError("no credentials")

    monkeypatch.setattr(gc, "account_service", broken)
    result = await _query(mailbox, query="from:jane", accounts=[fx.US, fx.OTHER])
    assert "ERROR support@ourco.test: RuntimeError: no credentials" in result
    assert "thread t-kit" in result


# ----------------------------------------------------------------- E: CLI


@pytest.fixture
def cli_mailbox(mailbox, monkeypatch):
    async def get_service(account):
        return mailbox

    monkeypatch.setattr(cli, "get_service", get_service)
    return mailbox


@pytest.mark.asyncio
async def test_cli_search_and_thread_match_the_tools(cli_mailbox):
    assert await cli.run(["search", "-a", fx.US, "from:jane"]) == await _search(
        cli_mailbox
    )
    assert await cli.run(
        ["search", "-a", fx.US, "from:jane", "--threads"]
    ) == await _search(cli_mailbox, group_by_thread=True)
    assert await cli.run(
        ["thread", "-a", fx.US, "t-kit", "--last-n", "2"]
    ) == await _thread(cli_mailbox, last_n=2)


@pytest.mark.asyncio
async def test_cli_query_text_and_json(cli_mailbox):
    text = await cli.run(
        ["query", "-a", fx.US, "-q", "from:jane", "--read-last-n", "3"]
    )
    assert text == await _query(cli_mailbox, query="from:jane", read_last_n=3)

    data = json.loads(
        await cli.run(
            [
                "query",
                "-a",
                fx.US,
                "-q",
                "from:jane",
                "--state",
                "our_turn",
                "--json",
            ]
        )
    )
    assert data["matched"] == 7
    assert {t["thread_id"] for t in data["threads"]} == {
        "t-kit",
        "t-s1",
        "t-s2",
        "t-s3",
        "t-s4",
        "t-s5",
    }
    assert all(t["turn"] == "ours" for t in data["threads"])
    assert "state_text" in data["threads"][0]


@pytest.mark.asyncio
async def test_cli_message_shows_context_then_message(cli_mailbox):
    text = await cli.run(["message", "-a", fx.US, "m3"])
    lines = text.splitlines()
    assert lines[0].startswith("message 3 of 5 in thread t-kit; 2 before (m1, m2)")
    assert (
        lines[1]
        == "[3/5] 10 Dec 15:00 · SENT by us → jane@vendor.test · id m3 · att: none"
    )


def test_cli_main_prints_and_defaults_to_registry(
    cli_mailbox, capsys, monkeypatch, two_mailboxes
):
    monkeypatch.setattr(cli, "_configure_logging", lambda: None)
    assert cli.main(["search", "-a", fx.US, "from:jane", "-n", "2"]) == 0
    assert capsys.readouterr().out.startswith("2 msgs in 1 threads")
    monkeypatch.delenv("GMAIL_CLI_ACCOUNT", raising=False)
    monkeypatch.delenv("USER_GOOGLE_EMAIL", raising=False)
    assert cli.main(["search", "from:jane"]) == 0
    output = capsys.readouterr().out
    assert "ops@acme.test" in output and "support@acme.test" in output


def test_our_turn_ignores_older_reply_in_other_mailbox():
    """A newer inbound message stays our turn even if the other mailbox replied earlier."""
    from gmail.gmail_compact import _matches_state

    view = {
        "turn": "ours",
        "last": {"date": "2026-12-11T10:00:00+00:00"},
        "also": [
            {"state": "we_replied_last", "last_date": "2026-12-10T09:00:00+00:00"}
        ],
    }
    assert _matches_state(view, "our_turn") is True
    view["also"][0]["last_date"] = "2026-12-11T12:00:00+00:00"
    assert _matches_state(view, "our_turn") is False


def test_compact_padding_and_attachment_handle_before_truncation():
    invisible = (
        "\u200b\u200c\u200d\u200e\u200f\u2060\u2061\u2062\u2063\u2064\ufeff\u00ad\u180e"
        + "\u034f" * 120
    )
    body = "Hi" + invisible + "  \xa0" * 40 + "Sam  \n \n\xa0\n\t\n\nDetails  \t"
    msg = fx.msg("m", "t", 1, 1, fx.THEM, fx.US, ["INBOX"], body)
    msg["snippet"] = body
    payload = msg["payload"]
    long_id = "A" * 400
    payload.update(
        mimeType="multipart/mixed",
        parts=[
            {"mimeType": "text/plain", "body": payload.pop("body")},
            {
                "mimeType": "image/png",
                "filename": "image001.png",
                "body": {"attachmentId": long_id, "size": 63283},
            },
        ],
    )
    for keep in (False, True):
        view = gc.thread_view(
            {"messages": [msg]}, fx.US, with_bodies=True, keep_quotes=keep
        )
        m = view["messages"][0]
        assert m["body"] == "Hi Sam\n\nDetails"
        assert m["snippet"] == "Hi Sam Details"
        text = gc.format_thread(view, max_body_chars=16)
        assert "truncated" not in text and "(cut:" not in text
        assert "att#0 image001.png (image/png, 61.8 KB)" in text
        assert long_id not in text and long_id in json.dumps(gc.slim(view))
        m["cut"] = 79
        assert "(cut:" not in gc.format_thread(view)
        m["cut"] = 80
        assert "(cut: 80 chars" in gc.format_thread(view)


@pytest.mark.asyncio
async def test_duplicate_hit_keeps_newest_reply_and_distinct_hit(mailbox):
    async def get(account):
        return mailbox if account == fx.US else _other_mailbox()

    accounts = [fx.US, fx.OTHER]
    result = await gc.search_many(get, accounts, "from:jane")
    for grouped in (True, False):
        text = gc.format_search(result, grouped)
        assert "1 merged" in text.splitlines()[0]
        assert text.count(" · Question 1") == 1
        assert "also in: me@ourco.test" in text and "WE replied last" in text
        assert "thread t-s2" in text
    assert "t-s1" not in result["results"][0]["threads"]
    plan = await gc.run_query(
        get, accounts, ["x"], state="their_turn", cross_check=False
    )
    assert plan["merged"] == 1
    assert next(v for v in plan["threads"] if v["thread_id"] == "o-1")["also_in"] == [
        fx.US
    ]


@pytest.mark.parametrize(
    "local",
    [
        "noreply",
        "No-Reply",
        "donotreply",
        "do-not-reply",
        "mailer-daemon",
        "postmaster",
        "notifications",
        "bounce",
        "bounce+id",
    ],
)
def test_unreplyable_requires_no_usable_reply_to(local):
    inbound = fx.msg("in", "t", 2, 1, f"{local}@vendor.test", fx.US, ["INBOX"], "News")
    draft = fx.msg("d", "t", 2, 2, fx.US, fx.THEM_EMAIL, ["DRAFT"], "Later")
    for reply, flagged in [
        ("", True),
        ("broken", True),
        ("No-Reply <noreply@example.test>", True),
        ("bounce@example.test, Help <help@example.test>", False),
    ]:
        inbound["payload"]["headers"] = inbound["payload"]["headers"][:5] + [
            {"name": "Reply-To", "value": reply}
        ]
        view = gc.thread_view({"messages": [inbound, draft]}, fx.US)
        assert view["unreplyable"] is flagged
        assert ("no reply possible" in gc.format_thread_row(view)) is flagged
        assert gc._matches_state(view, "our_turn") is not flagged
        assert gc._matches_state(view, "our_turn", True)


@pytest.mark.asyncio
async def test_no_reply_filter_tool_cli_and_sdk(monkeypatch):
    from unittest.mock import AsyncMock
    from gmail import sdk

    hits, threads = [], {}
    for i, local in enumerate(
        ("notifications", "newsletter", "robot", "my-noreply-team", "alerts")
    ):
        tid = str(i)
        m = fx.msg(tid, tid, 1, 1, f"{local}@vendor.test", fx.US, ["INBOX"], "Digest")
        hits.append({"id": tid, "threadId": tid})
        threads[tid] = {"id": tid, "messages": [m]}
    service = fx.build_service(hits, threads)
    monkeypatch.setattr(gc, "account_service", AsyncMock(return_value=service))
    monkeypatch.setattr(sdk, "_idle_services", {fx.US: []})
    assert (await _search(service)).count("no reply possible") == 1
    args = dict(query="x", state="our_turn")
    assert "kept 4 of 5" in await _query(service, **args)
    text = await _query(service, **args, include_unreplyable=True)
    assert "kept 5 of 5" in text and "no reply possible" in text
    assert text == await cli.run(
        [
            "query",
            "-a",
            fx.US,
            "-q",
            "x",
            "--state",
            "our_turn",
            "--include-unreplyable",
        ]
    )
    assert text == sdk.render(
        await sdk.aquery("x", fx.US, state="our_turn", include_unreplyable=True)
    )


@pytest.mark.asyncio
async def test_merged_pair_checks_third_mailbox_for_reply():
    third = "billing@ourco.test"
    accounts = [fx.US, third, fx.OTHER]
    hits = [{"id": "s1", "threadId": "t-s1"}]
    services = {a: fx.build_service(hits, {"t-s1": fx.single(1)}) for a in accounts[:2]}
    services[fx.OTHER] = _other_mailbox(
        search_results={
            "rfc822msgid:s1@mail.example": [{"id": "o1", "threadId": "o-1"}]
        }
    )

    async def get(account):
        return services[account]

    result = await gc.run_query(get, accounts, ["x"], state="our_turn")
    assert not result["errors"] and result["merged"] == 1
    assert not result["threads"]
    assert len(services[fx.OTHER].calls["list"]) == 2


@pytest.mark.asyncio
async def test_no_merge_without_rfc_message_id():
    async def get(account):
        thread = fx.single(1)
        thread["messages"][0]["payload"]["headers"].pop()
        return fx.build_service([{"id": "s1", "threadId": "t-s1"}], {"t-s1": thread})

    accounts = [fx.US, fx.OTHER]
    result = await gc.run_query(get, accounts, ["x"])
    assert len(result["threads"]) == 2 and not result["merged"]
    search = await gc.search_many(get, accounts, "x")
    assert sum(len(r["hits"]) for r in search["results"]) == 2
