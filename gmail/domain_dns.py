"""Public DNS checks for Gmail From domains."""

import asyncio
from base64 import b64decode
from datetime import datetime, timezone

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from cryptography.hazmat.primitives.serialization import load_der_public_key
from dns import resolver

from gmail.gmail_send_caps import update_domain_dns
from gmail.mailbox_io import across


def _resolve(client, name, kind):
    try:
        return client.resolve(name, kind, search=False)
    except (resolver.NXDOMAIN, resolver.NoAnswer):
        return []


def _txt(client, name):
    return [
        b"".join(record.strings).decode("ascii", errors="replace")
        for record in _resolve(client, name, "TXT")
    ]


def _valid_dkim(record):
    tags = dict(
        (name.strip().lower(), value)
        for name, separator, value in (tag.partition("=") for tag in record.split(";"))
        if separator
    )
    key = "".join(tags.get("p", "").split())
    if len(key) < 360:
        return False
    try:
        public_key = load_der_public_key(b64decode(key, validate=True))
    except (ValueError, UnsupportedAlgorithm):
        return False
    return isinstance(public_key, RSAPublicKey) and public_key.key_size >= 2048


def check_domain(domain):
    client = resolver.Resolver(configure=False)
    client.nameservers = ["1.1.1.1", "8.8.8.8"]
    client.timeout = 1
    client.lifetime = 3

    txt_records = [txt.lower().split() for txt in _txt(client, domain)]
    spf = [terms for terms in txt_records if terms and terms[0] == "v=spf1"]
    spf_ok = len(spf) == 1 and any(
        term.removeprefix("+").rstrip(".") == "include:_spf.google.com"
        for term in spf[0][1:]
    )
    dkim = _txt(client, f"google._domainkey.{domain}")
    dkim_ok = len(dkim) == 1 and (
        dkim[0].split(";", 1)[0].strip().lower() == "v=dkim1" and _valid_dkim(dkim[0])
    )
    dmarc = [
        txt
        for txt in _txt(client, f"_dmarc.{domain}")
        if txt.split(";", 1)[0].strip().lower() == "v=dmarc1"
    ]
    mx = {
        str(record.exchange).lower().rstrip(".")
        for record in _resolve(client, domain, "MX")
        if str(record.exchange) != "."
    }
    if mx & {"smtp.google.com", "aspmx.l.google.com"}:
        mx_status = "google"
    elif any(host.endswith(".mx.cloudflare.net") for host in mx):
        mx_status = "cloudflare"
    else:
        mx_status = "other" if mx else "missing"
    return {
        "spf": "pass" if spf_ok else "fail" if spf else "missing",
        "dkim": "pass" if dkim_ok else "wrong" if dkim else "missing",
        "dmarc": {0: "missing", 1: "pass"}.get(len(dmarc), "fail"),
        "mx": mx_status,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


async def refresh_dns(domains):
    async def check(domain):
        return await asyncio.to_thread(check_domain, domain)

    results, errors = await across(sorted(domains), check)
    try:
        await asyncio.to_thread(update_domain_dns, results)
    except (OSError, ValueError, TypeError, AttributeError) as error:
        errors.append(f"Could not update DNS in caps.json: {error}")
    return errors
