import json
from unittest.mock import Mock, call

import httplib2
from googleapiclient.errors import HttpError
import pytest

from scripts import add_gmail_alias as provision


ARGS = [
    "--service-account-key",
    "key.json",
    "--admin",
    "admin@example.com",
    "--mailbox",
    "support@example.com",
    "--address",
    "hi@site.example",
]


def _http_error(status, reason=""):
    return HttpError(
        httplib2.Response({"status": str(status)}),
        json.dumps(
            {"error": {"message": reason, "errors": [{"reason": reason}]}}
        ).encode(),
    )


@pytest.fixture
def apis(monkeypatch):
    directory, verification, gmail = Mock(), Mock(), Mock()
    services = {"admin": directory, "siteVerification": verification, "gmail": gmail}
    build = Mock(side_effect=lambda name, version, credentials: services[name])
    monkeypatch.setattr(provision, "build", build)
    credentials = Mock()
    monkeypatch.setattr(provision, "Credentials", credentials)
    return (
        directory,
        verification,
        gmail,
        build,
        credentials.from_service_account_file.return_value,
    )


def test_report_dns_challenge_without_creating_addresses(apis, capsys):
    directory, verification, _, build, creds = apis
    domains = directory.domains()
    domains.get().execute.side_effect = _http_error(404)
    domains.insert().execute.return_value = {"verified": False}
    resource = verification.webResource()
    resource.getToken().execute.return_value = {
        "token": "google-site-verification=test"
    }
    resource.insert().execute.side_effect = _http_error(400, "badRequest")
    site = {"type": "INET_DOMAIN", "identifier": "site.example"}

    assert provision.main(ARGS) == provision.PENDING

    assert json.loads(capsys.readouterr().out) == {
        "status": "dns_pending",
        "record": {
            "type": "TXT",
            "name": "site.example",
            "value": "google-site-verification=test",
        },
    }
    assert domains.insert.call_args == call(
        customer="my_customer", body={"domainName": "site.example"}
    )
    assert resource.getToken.call_args == call(
        body={"site": site, "verificationMethod": "DNS_TXT"}
    )
    assert resource.insert.call_args == call(
        verificationMethod="DNS_TXT", body={"site": site}
    )
    directory.users.assert_not_called()
    assert creds.with_subject.call_args_list == [call("admin@example.com")]
    assert [record.args[:2] for record in build.call_args_list] == [
        ("admin", "directory_v1"),
        ("siteVerification", "v1"),
    ]


@pytest.mark.parametrize("status", ["accepted", "pending"])
def test_verified_domain_adds_alias_and_checks_send_as(apis, capsys, status):
    directory, verification, gmail, _, creds = apis
    directory.domains().get().execute.side_effect = [
        {"verified": False},
        {"verified": True},
    ]
    verification.webResource().getToken().execute.return_value = {"token": "dns-token"}
    aliases = directory.users().aliases()
    aliases.list().execute.return_value = {"aliases": []}
    send_as = gmail.users().settings().sendAs()
    send_as.get().execute.side_effect = _http_error(404)
    send_as.create().execute.return_value = {"verificationStatus": status}

    assert provision.main(ARGS) == (0 if status == "accepted" else provision.PENDING)

    assert json.loads(capsys.readouterr().out)["status"] == (
        "ready" if status == "accepted" else "send_as_pending"
    )
    assert creds.with_subject.call_args_list == [
        call("admin@example.com"),
        call("support@example.com"),
    ]
    assert aliases.insert.call_args == call(
        userKey="support@example.com", body={"alias": "hi@site.example"}
    )
    assert send_as.create.call_args == call(
        userId="me", body={"sendAsEmail": "hi@site.example", "treatAsAlias": True}
    )


def test_existing_aliases_make_rerun_read_only(apis):
    directory, verification, gmail, _, _ = apis
    domains = directory.domains()
    domains.get().execute.return_value = {"verified": True}
    aliases = directory.users().aliases()
    aliases.list().execute.return_value = {"aliases": [{"alias": "hi@site.example"}]}
    send_as = gmail.users().settings().sendAs()
    send_as.get().execute.return_value = {"verificationStatus": "accepted"}

    assert provision.main(ARGS) == 0

    domains.insert.assert_not_called()
    verification.webResource.assert_not_called()
    aliases.insert.assert_not_called()
    send_as.create.assert_not_called()


def test_existing_alias_on_another_user_is_an_error(apis):
    directory, _, gmail, _, _ = apis
    directory.domains().get().execute.return_value = {"verified": True}
    aliases = directory.users().aliases()
    aliases.list().execute.return_value = {"aliases": []}
    aliases.insert().execute.side_effect = _http_error(409, "duplicate")

    assert provision.main(ARGS) == 1

    gmail.users.assert_not_called()
