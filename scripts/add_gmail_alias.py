"""Provision one Workspace address and register it as a Gmail From address.

Use a primary Gmail mailbox address and a Workspace admin with Domain
Management and Users > Update > Add/remove aliases. Authorize the scopes
below for domain-wide delegation. When prompted, publish the DNS TXT record
and rerun. Exit 3 means domain or send-as verification is still pending.
DNS changes and Gmail activation are handled separately.
"""

import argparse
import json
import sys
from collections.abc import Callable
from email.headerregistry import Address
from typing import Any

from google.auth.exceptions import GoogleAuthError
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

SCOPE = "https://www.googleapis.com/auth/"
DIRECTORY_SCOPES = [
    SCOPE + "admin.directory.domain",
    SCOPE + "admin.directory.user.alias",
]
GMAIL_SCOPES = [SCOPE + "gmail.readonly", SCOPE + "gmail.settings.sharing"]
VERIFICATION_SCOPE = SCOPE + "siteverification.verify_only"
PENDING = 3


def _email(value: str) -> str:
    try:
        address = Address(addr_spec=value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "use an email address without a display name"
        ) from exc
    if not address.username or not address.domain or address.addr_spec != value:
        raise argparse.ArgumentTypeError("use an email address without a display name")
    return address.addr_spec.lower()


def _get_or_create(get: Callable[[], Any], create: Callable[[], Any]) -> dict:
    try:
        return get().execute()
    except HttpError as exc:
        if exc.resp.status != 404:
            raise

    try:
        return create().execute()
    except HttpError as exc:
        if exc.resp.status != 409:
            raise
        return get().execute()


def _verify_domain(verification, domain: str) -> dict | None:
    site = {"type": "INET_DOMAIN", "identifier": domain}
    resource = verification.webResource()
    token = resource.getToken(
        body={"site": site, "verificationMethod": "DNS_TXT"}
    ).execute()["token"]
    try:
        resource.insert(verificationMethod="DNS_TXT", body={"site": site}).execute()
    except HttpError as exc:
        details = exc.error_details
        if (
            exc.resp.status != 400
            or not isinstance(details, list)
            or not any(
                isinstance(detail, dict) and detail.get("reason") == "badRequest"
                for detail in details
            )
        ):
            raise
        return {
            "status": "dns_pending",
            "record": {"type": "TXT", "name": domain, "value": token},
        }
    return None


def _add_user_alias(aliases, mailbox: str, address: str) -> None:
    def exists() -> bool:
        entries = aliases.list(userKey=mailbox).execute().get("aliases", [])
        return any(entry["alias"].lower() == address for entry in entries)

    if exists():
        return
    try:
        aliases.insert(userKey=mailbox, body={"alias": address}).execute()
    except HttpError as exc:
        if exc.resp.status != 409 or not exists():
            raise


def _provision(args: argparse.Namespace) -> dict:
    credentials = Credentials.from_service_account_file(args.service_account_key)
    admin = credentials.with_subject(args.admin)
    directory = build(
        "admin", "directory_v1", credentials=admin.with_scopes(DIRECTORY_SCOPES)
    )
    domains = directory.domains()
    domain = args.address.rsplit("@", 1)[1]

    def get_domain():
        return domains.get(customer=args.customer, domainName=domain)

    workspace_domain = _get_or_create(
        get_domain,
        lambda: domains.insert(customer=args.customer, body={"domainName": domain}),
    )
    if not workspace_domain.get("verified"):
        verification = build(
            "siteVerification",
            "v1",
            credentials=admin.with_scopes([VERIFICATION_SCOPE]),
        )
        pending = _verify_domain(verification, domain)
        if pending:
            return pending
        if not get_domain().execute().get("verified"):
            return {"status": "workspace_domain_pending", "domain": domain}

    _add_user_alias(directory.users().aliases(), args.mailbox, args.address)
    gmail = build(
        "gmail",
        "v1",
        credentials=credentials.with_subject(args.mailbox).with_scopes(GMAIL_SCOPES),
    )
    send_as = gmail.users().settings().sendAs()
    sender = _get_or_create(
        lambda: send_as.get(userId="me", sendAsEmail=args.address),
        lambda: send_as.create(
            userId="me", body={"sendAsEmail": args.address, "treatAsAlias": True}
        ),
    )
    status = (
        "ready" if sender.get("verificationStatus") == "accepted" else "send_as_pending"
    )
    return {"status": status, "mailbox": args.mailbox, "address": args.address}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--service-account-key", required=True, help="DWD service-account JSON file"
    )
    parser.add_argument(
        "--admin", required=True, type=_email, help="Workspace admin to impersonate"
    )
    parser.add_argument(
        "--mailbox", required=True, type=_email, help="Owning Gmail mailbox"
    )
    parser.add_argument(
        "--address", required=True, type=_email, help="New address to provision"
    )
    parser.add_argument(
        "--customer", default="my_customer", help="Workspace customer ID"
    )
    args = parser.parse_args(argv)
    if args.mailbox == args.address:
        parser.error("--address must differ from --mailbox")

    try:
        result = _provision(args)
    except (GoogleAuthError, HttpError, OSError, ValueError) as exc:
        print(f"Alias provisioning failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0 if result["status"] == "ready" else PENDING


if __name__ == "__main__":
    raise SystemExit(main())
