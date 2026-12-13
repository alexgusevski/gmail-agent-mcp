from collections import OrderedDict
import asyncio
from unittest.mock import AsyncMock

import pytest

from gmail import gmail_helpers, gmail_send_caps


@pytest.fixture(autouse=True)
def isolated_send_as_cache(monkeypatch):
    """Each Gmail test uses its own mock mailbox data."""
    monkeypatch.setattr(gmail_helpers, "_send_as_cache", OrderedDict())


@pytest.fixture(autouse=True)
def isolated_send_caps(monkeypatch, tmp_path_factory, tmp_path):
    credentials = tmp_path_factory.mktemp("gmail-quota-credentials")
    monkeypatch.setenv("GMAIL_QUOTA_DIR", str(credentials / "quota"))
    monkeypatch.setenv("WORKSPACE_MCP_CREDENTIALS_DIR", str(credentials))
    monkeypatch.setenv("GMAIL_MAILBOXES_FILE", str(tmp_path / "mailboxes.json"))
    monkeypatch.setenv("GMAIL_SEND_CAPS_FILE", str(tmp_path / "caps.json"))
    monkeypatch.setattr(gmail_send_caps, "_quota_lock", asyncio.Lock())
    monkeypatch.setattr(gmail_send_caps, "_sent_cache", {})


@pytest.fixture(autouse=True)
def sent_mail(monkeypatch):
    """Composition tests start with an empty Sent folder."""
    monkeypatch.setattr(gmail_send_caps, "_fetch_sent", AsyncMock(return_value={}))


@pytest.fixture
def two_mailboxes(isolated_send_caps):
    from gmail.mailboxes import registry_path

    registry_path().write_text(
        '{"mailboxes":[{"address":"ops@acme.test","default":true},'
        '{"address":"support@acme.test","default":true}]}'
    )
