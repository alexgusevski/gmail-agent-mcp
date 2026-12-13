import base64
from contextlib import nullcontext
from email.message import EmailMessage
from unittest.mock import AsyncMock, Mock

import pytest
from fastmcp.exceptions import ToolError
from googleapiclient.errors import HttpError
from httplib2 import Response

from auth import service_decorator
from auth.permissions import get_scopes_for_permission
from auth.scopes import GMAIL_SETTINGS_BASIC_SCOPE, GMAIL_SETTINGS_SHARING_SCOPE
from core.utils import UserInputError
from gmail import gmail_helpers, gmail_tools
from gmail.gmail_drafts import encode_draft_mime, parse_draft_mime
from tests.gmail.test_draft_gmail_message import _thread_message, _unwrap

ACCOUNT = "owner@example.org"
ALIAS = "team@example.net"
ALIASES = [
    {"sendAsEmail": ACCOUNT, "isPrimary": True},
    {"sendAsEmail": ALIAS, "verificationStatus": "accepted"},
    {"sendAsEmail": "pending@example.net", "verificationStatus": "pending"},
]


@pytest.fixture
def gmail():
    service = Mock()
    send_as = service.users().settings().sendAs()
    send_as.list.return_value.execute.return_value = {"sendAs": ALIASES}
    return service, service.users().drafts(), send_as


def _seed_draft(drafts):
    message = EmailMessage()
    message["From"] = f"Owner <{ACCOUNT}>"
    message["To"] = "old@example.org"
    message["Cc"] = "copy@example.org"
    message["Bcc"] = "secret@example.org"
    message["Subject"] = "Re: Status"
    message["In-Reply-To"] = "<parent@example.org>"
    message["References"] = "<first@example.org> <parent@example.org>"
    message.set_content("Old message")
    message.add_alternative('<p>Old message<img src="cid:logo"></p>', subtype="html")
    message.get_body(("html",)).add_related(
        b"original image",
        maintype="image",
        subtype="png",
        cid="<logo>",
        filename="logo.png",
        disposition="inline",
    )
    message.add_attachment(
        b"old report", maintype="application", subtype="pdf", filename="old.pdf"
    )
    drafts.get.return_value.execute.return_value = {
        "id": "draft-a",
        "message": {
            "raw": encode_draft_mime(message),
            "threadId": "thread-a",
            "id": "m1",
        },
    }


@pytest.mark.asyncio
async def test_draft_create_reuses_gmail_attachment_with_verified_from(gmail):
    service, drafts, _ = gmail
    drafts.create.return_value.execute.return_value = {"id": "draft-a"}
    fetch = service.users().messages().attachments().get
    fetch.return_value.execute.return_value = {"data": "-_8", "size": 2}

    await _unwrap(gmail_tools.draft_gmail_message)(
        service,
        ACCOUNT,
        subject="Report",
        body="Here you go",
        from_email=ALIAS.upper(),
        from_name="Team",
        include_signature=False,
        attachments=[
            {"message_id": "source", "attachment_id": "att", "filename": "report.bin"}
        ],
    )

    fetch.assert_called_once_with(userId="me", messageId="source", id="att")
    message = parse_draft_mime(drafts.create.call_args.kwargs["body"]["message"]["raw"])
    assert str(message["From"]) == f"Team <{ALIAS}>"
    assert next(message.iter_attachments()).get_payload(decode=True) == b"\xfb\xff"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["draft_gmail_message", "send_gmail_message"])
async def test_explicit_reply_threads_without_quoting(tool_name, gmail):
    service, drafts, _ = gmail
    parent = "<parent@example.org>"
    threads = service.users().threads()
    threads.get.return_value.execute.return_value = {
        "messages": [_thread_message(parent, subject="Status", text="Original text")]
    }
    drafts.create.return_value.execute.return_value = {"id": "draft-a"}
    sends = service.users().messages().send
    sends.return_value.execute.return_value = {"id": "sent-a"}
    await _unwrap(getattr(gmail_tools, tool_name))(
        service,
        ACCOUNT,
        to="reader@example.org",
        body="New text",
        thread_id="thread-a",
        in_reply_to=parent,
        include_signature=False,
    )
    if tool_name == "draft_gmail_message":
        message_body = drafts.create.call_args.kwargs["body"]["message"]
    else:
        message_body = sends.call_args.kwargs["body"]
    parsed = parse_draft_mime(message_body["raw"])
    assert message_body["threadId"] == "thread-a"
    assert str(parsed["In-Reply-To"]) == str(parsed["References"]) == parent
    assert str(parsed["Subject"]) == "Re: Status"
    assert parsed.get_body(("plain",)).get_content().strip() == "New text"
    assert "fields" in threads.get.call_args.kwargs


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["draft_gmail_message", "send_gmail_message"])
@pytest.mark.parametrize("sender", ["missing@example.net", "pending@example.net"])
async def test_from_guard_rejects_unknown_and_pending_even_without_signatures(
    gmail, tool_name, sender
):
    service, drafts, _ = gmail
    with pytest.raises(ToolError, match=rf"Verified addresses: {ACCOUNT}, {ALIAS}"):
        await _unwrap(getattr(gmail_tools, tool_name))(
            service,
            ACCOUNT,
            to="reader@example.org",
            subject="Status",
            body="Body",
            from_email=sender,
            include_signature=False,
        )
    drafts.create.assert_not_called()
    service.users().messages().send.assert_not_called()


@pytest.mark.asyncio
async def test_from_guard_fails_closed_when_settings_are_forbidden(gmail):
    service, drafts, send_as = gmail
    send_as.list.return_value.execute.side_effect = HttpError(
        Response({"status": "403"}), b'{"error":{"message":"insufficient scope"}}'
    )
    with pytest.raises(ToolError, match="Could not verify the From address"):
        await _unwrap(gmail_tools.draft_gmail_message)(
            service,
            ACCOUNT,
            subject="Status",
            body="Body",
            from_email=ALIAS,
        )
    drafts.create.assert_not_called()


@pytest.mark.asyncio
async def test_from_cache_is_per_mailbox_and_expires(gmail, monkeypatch):
    service, _, send_as = gmail
    other_service = Mock()
    other_list = other_service.users().settings().sendAs().list
    other_list.return_value.execute.return_value = {"sendAs": []}
    monkeypatch.setattr(gmail_helpers, "monotonic", lambda: 100)

    resolve = gmail_helpers._get_send_as_identity_and_signature
    for _ in range(2):
        assert (await resolve(service, ALIAS, ACCOUNT))[0] == ALIAS
    assert send_as.list.call_count == 1
    with pytest.raises(ToolError, match="Verified addresses: \\(none\\)"):
        await resolve(other_service, ALIAS, "other@example.org")
    other_list.assert_called_once()
    monkeypatch.setattr(gmail_helpers, "monotonic", lambda: 300)
    await resolve(service, ALIAS, ACCOUNT)
    assert send_as.list.call_count == 2


@pytest.mark.asyncio
async def test_manage_draft_reads_and_updates_headers_body_and_attachments(gmail):
    service, drafts, _ = gmail
    _seed_draft(drafts)
    manage = _unwrap(gmail_tools.manage_gmail_draft)

    found = await manage(service, ACCOUNT, "get", "draft-a")
    assert found["threadId"] == "thread-a"
    assert "Old message" in found["body"]
    assert [part["filename"] for part in found["attachments"]] == [
        "logo.png",
        "old.pdf",
    ]
    await manage(
        service,
        ACCOUNT,
        "update",
        "draft-a",
        to="new@example.org",
        cc="",
        bcc="new-secret@example.org",
        subject="Re: Updated",
        body='<b>Updated</b><img src="cid:logo">',
        body_format="html",
        from_email=ALIAS,
        from_name="Team",
        remove_attachment_indexes=[1],
        add_attachments=[
            {"filename": "new.pdf", "content": base64.b64encode(b"new").decode()}
        ],
    )

    update = drafts.update.call_args.kwargs
    assert update["id"] == "draft-a"
    stored = update["body"]["message"]
    assert stored["threadId"] == "thread-a"
    message = parse_draft_mime(stored["raw"])
    assert str(message["From"]) == f"Team <{ALIAS}>"
    assert str(message["To"]) == "new@example.org"
    assert message["Cc"] is None
    assert str(message["Bcc"]) == "new-secret@example.org"
    assert str(message["Subject"]) == "Re: Updated"
    assert str(message["In-Reply-To"]) == "<parent@example.org>"
    assert str(message["References"]) == "<first@example.org> <parent@example.org>"
    assert "Updated" in message.get_body(("html",)).get_content()
    attached = {
        part.get_filename(): part for part in message.walk() if part.get_filename()
    }
    assert set(attached) == {"logo.png", "new.pdf"}
    assert attached["logo.png"]["Content-ID"] == "<logo>"
    assert attached["logo.png"].get_content_disposition() == "inline"
    assert attached["logo.png"].get_payload(decode=True) == b"original image"
    assert attached["new.pdf"].get_payload(decode=True) == b"new"


@pytest.mark.asyncio
async def test_manage_draft_changes_attachments_without_rebuilding_body(gmail):
    service, drafts, _ = gmail
    _seed_draft(drafts)
    manage = _unwrap(gmail_tools.manage_gmail_draft)
    await manage(service, ACCOUNT, "update", "draft-a", remove_attachment_indexes=[0])
    stored = drafts.update.call_args.kwargs["body"]["message"]
    message = parse_draft_mime(stored["raw"])
    assert message.get_body(("plain",)).get_content().strip() == "Old message"
    assert "Old message" in message.get_body(("html",)).get_content()
    assert [part.get_filename() for part in message.iter_attachments()] == ["old.pdf"]


@pytest.mark.asyncio
async def test_manage_draft_list_send_and_delete(gmail):
    service, drafts, _ = gmail
    _seed_draft(drafts)
    stored = drafts.get.return_value.execute.return_value["message"]
    drafts.list.return_value.execute.return_value = {"nextPageToken": "next"}
    drafts.send.return_value.execute.return_value = {"id": "sent"}
    manage = _unwrap(gmail_tools.manage_gmail_draft)

    assert await manage(service, ACCOUNT, "list", page_token="prev") == {
        "nextPageToken": "next"
    }
    drafts.list.assert_called_once_with(userId="me", maxResults=50, pageToken="prev")
    assert await manage(service, ACCOUNT, "send", "draft-a") == {"id": "sent"}
    drafts.get.assert_called_once_with(userId="me", id="draft-a", format="raw")
    drafts.send.assert_called_once_with(
        userId="me",
        body={
            "id": "draft-a",
            "message": {"raw": stored["raw"], "threadId": "thread-a"},
        },
    )
    assert await manage(service, ACCOUNT, "delete", "draft-a") == {
        "id": "draft-a",
        "deleted": True,
    }
    drafts.delete.assert_called_once_with(userId="me", id="draft-a")


@pytest.mark.asyncio
async def test_manage_draft_rejects_send_when_stored_from_is_no_longer_verified(gmail):
    service, drafts, _ = gmail
    _seed_draft(drafts)
    stored = drafts.get.return_value.execute.return_value["message"]
    message = parse_draft_mime(stored["raw"])
    message.replace_header("From", "old@example.org")
    stored["raw"] = encode_draft_mime(message)
    with pytest.raises(ToolError, match="old@example.org"):
        await _unwrap(gmail_tools.manage_gmail_draft)(
            service, ACCOUNT, "send", "draft-a"
        )
    drafts.send.assert_not_called()


@pytest.mark.asyncio
async def test_manage_draft_rejects_bad_attachment_index_without_writing(gmail):
    service, drafts, _ = gmail
    _seed_draft(drafts)
    with pytest.raises(UserInputError, match="Use attachment indexes"):
        await _unwrap(gmail_tools.manage_gmail_draft)(
            service, ACCOUNT, "update", "draft-a", remove_attachment_indexes=[-1]
        )
    drafts.update.assert_not_called()


@pytest.mark.asyncio
async def test_manage_send_as_actions_and_cache_invalidation(gmail, monkeypatch):
    service, _, send_as = gmail
    monkeypatch.setattr(gmail_tools, "is_service_account_enabled", lambda: True)
    manage = _unwrap(gmail_tools.manage_gmail_send_as)
    smtp = {"host": "smtp.example.net", "port": 587, "password": "test-secret"}
    entry = {"sendAsEmail": ALIAS, "smtpMsa": smtp}
    send_as.get.return_value.execute.return_value = entry
    send_as.create.return_value.execute.return_value = entry
    send_as.patch.return_value.execute.return_value = {"sendAsEmail": ALIAS}

    assert (await manage(service, ACCOUNT, "list"))["sendAs"] == ALIASES
    assert "password" not in (await manage(service, ACCOUNT, "get", ALIAS))["smtpMsa"]
    send_as.get.assert_called_once_with(userId="me", sendAsEmail=ALIAS)
    await gmail_helpers._get_send_as_identity_and_signature(service, ALIAS, ACCOUNT)
    assert ACCOUNT in gmail_helpers._send_as_cache

    await manage(
        service,
        ACCOUNT,
        "create",
        ALIAS,
        display_name="Team",
        reply_to_address=ACCOUNT,
        signature="<b>Team</b>",
        treat_as_alias=False,
        smtp_msa=smtp,
    )
    send_as.create.assert_called_once_with(
        userId="me",
        body={
            "sendAsEmail": ALIAS,
            "displayName": "Team",
            "replyToAddress": ACCOUNT,
            "signature": "<b>Team</b>",
            "treatAsAlias": False,
            "smtpMsa": smtp,
        },
    )
    assert ACCOUNT not in gmail_helpers._send_as_cache
    await manage(service, ACCOUNT, "update", ALIAS, signature="", is_default=True)
    send_as.patch.assert_called_once_with(
        userId="me", sendAsEmail=ALIAS, body={"signature": "", "isDefault": True}
    )
    assert (await manage(service, ACCOUNT, "verify", ALIAS))["verificationSent"]
    send_as.verify.assert_called_once_with(userId="me", sendAsEmail=ALIAS)
    assert (await manage(service, ACCOUNT, "delete", ALIAS))["deleted"]
    send_as.delete.assert_called_once_with(userId="me", sendAsEmail=ALIAS)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "permissions", "delegated", "expected_scope"),
    [
        ("list", "send", False, "https://www.googleapis.com/auth/gmail.readonly"),
        ("update", "send", False, None),
        ("update", "full", False, GMAIL_SETTINGS_BASIC_SCOPE),
        ("create", "delegated", False, None),
        ("create", "full", True, None),
        ("create", "delegated", True, GMAIL_SETTINGS_SHARING_SCOPE),
    ],
)
async def test_manage_send_as_authorizes_by_action(
    gmail, monkeypatch, action, permissions, delegated, expected_scope
):
    service, _, send_as = gmail
    send_as.patch.return_value.execute.return_value = {}
    send_as.create.return_value.execute.return_value = {}
    monkeypatch.setattr(gmail_tools, "is_service_account_enabled", lambda: delegated)
    monkeypatch.setattr(
        service_decorator, "is_service_account_enabled", lambda: delegated
    )
    monkeypatch.setattr(
        service_decorator,
        "_get_auth_context",
        AsyncMock(return_value=(None, None, None)),
    )
    monkeypatch.setattr(service_decorator, "_user_email_is_managed", lambda: False)
    monkeypatch.setattr(service_decorator, "_detect_oauth_version", lambda *_: False)
    monkeypatch.setattr(
        service_decorator,
        "get_allowed_scopes_set",
        lambda: set(get_scopes_for_permission("gmail", permissions)),
    )
    authenticate = AsyncMock(return_value=(service, ACCOUNT))
    monkeypatch.setattr(service_decorator, "_authenticate_service", authenticate)
    monkeypatch.setattr(service_decorator, "recycling", lambda _: nullcontext())

    tool = gmail_tools.manage_gmail_send_as
    fn = tool.fn if hasattr(tool, "fn") else tool
    response = await fn(
        user_google_email=ACCOUNT,
        action=action,
        send_as_email=ACCOUNT if action == "update" else ALIAS,
        signature="Team",
    )
    if expected_scope:
        assert authenticate.await_args.args[5] == [expected_scope]
    else:
        assert "Permission required" in response
        authenticate.assert_not_awaited()
