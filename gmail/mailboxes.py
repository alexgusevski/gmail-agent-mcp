"""Private mailbox registry, alias discovery, ignore labels and send overview."""

import asyncio
import json
import os
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from sqlite3 import Error as SQLiteError

from gmail import gmail_send_caps as caps, warmup_brake as brake
from gmail.domain_dns import refresh_dns
from gmail.mailbox_io import across, error_lines, execute, retry_budget

DEFAULT_LABEL = "agent/ignore"


def registry_path():
    return Path(
        os.getenv("GMAIL_MAILBOXES_FILE", "~/.local/share/workspace-mcp/mailboxes.json")
    ).expanduser()


def load_registry():
    try:
        data = json.loads(registry_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {"mailboxes": []}
    if not isinstance(data, dict) or not isinstance(data.get("mailboxes"), list):
        raise ValueError("Expected a mailboxes array")
    seen = set()
    for box in data["mailboxes"]:
        if not isinstance(box, dict) or not isinstance(box.get("address"), str):
            raise ValueError("Each mailbox needs an address")
        address = box["address"].strip().lower()
        if (
            address.count("@") != 1
            or not all(address.split("@"))
            or "/" in address
            or address in seen
            or not isinstance(box.get("default", False), bool)
        ):
            raise ValueError(f"Invalid or duplicate mailbox: {address}")
        seen.add(address)
        box["address"] = address
        box.setdefault("purpose", "")
        box.setdefault("default", False)
        aliases = box.setdefault("send_as", [])
        if not isinstance(aliases, list) or any(
            not isinstance(alias, dict)
            or not isinstance(alias.get("address"), str)
            or "@" not in alias["address"]
            for alias in aliases
        ):
            raise ValueError(f"Invalid send_as list for {address}")
        if "receive_addresses" in box:
            recipients = box["receive_addresses"]
            if not isinstance(recipients, list) or any(
                not isinstance(item, str)
                or item.count("@") != 1
                or not all(item.strip().split("@"))
                for item in recipients
            ):
                raise ValueError(f"Invalid receive_addresses for {address}")
            box["receive_addresses"] = [item.strip().lower() for item in recipients]
        if "heavy_project" in box and not isinstance(box["heavy_project"], str):
            raise ValueError(f"Invalid heavy_project for {address}")
        if "warmup" in box:
            try:
                if not isinstance(box["warmup"], dict):
                    raise ValueError("Expected a warmup object")
                caps.parse_warmup(box["warmup"])
            except (ValueError, TypeError, KeyError) as error:
                raise ValueError(f"Invalid warmup for {address}: {error}") from error
    data.setdefault("ignore_label", DEFAULT_LABEL)
    data.setdefault("refreshed_at", None)
    for key in ("ignore_senders", "automated_senders"):
        patterns = data.setdefault(key, [])
        if not isinstance(patterns, list) or not all(
            isinstance(p, str) and p.strip() for p in patterns
        ):
            raise ValueError(f"Expected a list of nonempty {key}")
    if not isinstance(data["ignore_label"], str) or not data["ignore_label"].strip():
        raise ValueError("Expected a nonempty ignore_label")
    return data


def _update(change, *, backup=False):
    # Merge against the latest file after network calls. Serialize CLI/MCP writers.
    import fcntl

    path = registry_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.with_name(path.name + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = load_registry()
        changed = change(data)
        if backup and not changed:
            return data
        with tempfile.NamedTemporaryFile(
            dir=path.parent, delete=False, mode="w", encoding="utf-8"
        ) as tmp:
            try:
                json.dump(data, tmp, indent=2, ensure_ascii=False)
                tmp.write("\n")
                tmp.close()
                if backup:
                    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
                    shutil.copy2(path, path.with_name(f"{path.name}.{stamp}.bak"))
                os.replace(tmp.name, path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
    return data


def defaults():
    return [b["address"] for b in load_registry()["mailboxes"] if b["default"]]


async def refresh(get_service):
    async def aliases(account):
        service = await get_service(account)
        result = await execute(
            lambda: service.users().settings().sendAs().list(userId="me"), units=1
        )
        return [
            {
                "address": a["sendAsEmail"].lower(),
                "is_default": bool(a.get("isDefault")),
                **({"display_name": a["displayName"]} if a.get("displayName") else {}),
            }
            for a in result["sendAs"]
        ]

    found, errors = await across(
        [b["address"] for b in load_registry()["mailboxes"]], aliases
    )

    def merge(data):
        for box in data["mailboxes"]:
            if box["address"] in found:
                box["send_as"] = found[box["address"]]
        data["refreshed_at"] = datetime.now(timezone.utc).isoformat()

    return (_update(merge) if found else load_registry()), errors


async def warmup_brake(get_service, dry_run=False, wait_budget_seconds=45):
    with retry_budget(wait_budget_seconds):
        _, tripped, errors = await _check_warmup(get_service, load_registry(), dry_run)
    prefix = "would be " if dry_run else ""
    lines = [
        f"{account} · {prefix}{_format_hold(hold)}" for account, hold in tripped.items()
    ]
    return "\n".join(error_lines(errors) + lines)


async def _check_warmup(get_service, data, dry_run=False):
    accounts = [
        box["address"]
        for box in data["mailboxes"]
        if (warmup := box.get("warmup")) and "hold" not in warmup
    ]
    tz = caps.load_send_caps().timezone
    now = datetime.now(timezone.utc)

    async def check(account):
        service = await get_service(account)
        counts = await brake.delivery_counts(service, now)
        return brake.trip_reason(*counts)

    results, errors = await across(accounts, check)
    reasons = {account: reason for account, reason in results.items() if reason}
    tripped = {}

    def apply_holds(latest):
        today = datetime.now(timezone.utc).astimezone(tz).date()
        for box in latest["mailboxes"]:
            account = box["address"]
            warmup = box.get("warmup")
            if account not in reasons or not warmup or "hold" in warmup:
                continue
            hold = {
                "day": caps.parse_warmup(warmup).day(today),
                "reason": reasons[account],
                "since": today.isoformat(),
            }
            tripped[account] = hold
            if not dry_run:
                warmup["hold"] = hold
        return bool(tripped)

    if reasons:
        if dry_run:
            apply_holds(data)
        else:
            data = _update(apply_holds, backup=True)
    return data, tripped, errors


def _format_hold(hold):
    return f"held at day {hold['day']} ({hold['reason']})"


async def label_id(service, name):
    result = await execute(lambda: service.users().labels().list(userId="me"), units=1)
    for label in result.get("labels", []):
        if label["name"] == name:
            if label.get("type") == "system":
                raise ValueError("ignore_label must be a user label")
            return label["id"]
    return None


def matches_sender(address, patterns):
    for pattern in patterns:
        p = pattern.strip().lower()
        if p.startswith("@"):
            if address.endswith(p):
                return True
        elif "@" in p:
            if address == p:
                return True
        elif p in address:
            return True
    return False


def ignored(raw, view, label, patterns):
    # Match the same live message used by reply state. A thread label only
    # affects messages present at tagging time. Drafts cannot mask a new reply.
    live = [m for m in view["messages"] if not m["trashed"] and m["kind"] != "draft"]
    messages = live or [m for m in view["messages"] if not m["trashed"]]
    if not messages:
        return False
    last = messages[-1]["id"]
    if label and any(
        m["id"] == last and label in (m.get("labelIds") or []) for m in raw["messages"]
    ):
        return True

    if not patterns:
        return False

    return all(matches_sender(m["from_email"], patterns) for m in messages)


async def ignore(service, thread_ids=None, senders=None, undo=False, automated=False):
    ids = list(dict.fromkeys(thread_ids or []))
    patterns = list(dict.fromkeys(p.strip().lower() for p in senders or []))
    if not (ids or patterns) or "" in patterns or any(not t.strip() for t in ids):
        raise ValueError("Provide nonempty thread_ids or sender patterns")
    if automated and ids:
        raise ValueError("automated accepts sender patterns only")
    name = load_registry()["ignore_label"]
    changed, errors = [], []
    if ids:
        label = await label_id(service, name)
        if not label and not undo:
            created = await execute(
                lambda: (
                    service.users().labels().create(userId="me", body={"name": name})
                )
            )
            label = created["id"]
        if label:
            body = {"removeLabelIds" if undo else "addLabelIds": [label]}
            for tid in ids:
                try:
                    await execute(
                        lambda: (
                            service.users()
                            .threads()
                            .modify(userId="me", id=tid, body=body)
                        )
                    )
                    changed.append(tid)
                except Exception as error:
                    errors.append(f"{tid}: {error}")
    if patterns:

        def edit(data):
            current = data["automated_senders" if automated else "ignore_senders"]
            if undo:
                current[:] = [p for p in current if p.strip().lower() not in patterns]
            else:
                known = {p.strip().lower() for p in current}
                current.extend(p for p in patterns if p not in known)

        _update(edit)
    return {
        "thread_ids": changed,
        "senders": patterns,
        **({"automated": True} if automated else {}),
        "undo": undo,
        "errors": errors,
    }


async def overview(
    get_service, details=False, refresh_aliases=False, wait_budget_seconds=45
):
    with retry_budget(wait_budget_seconds):
        return await _overview(get_service, details, refresh_aliases)


async def _overview(get_service, details, refresh_aliases):
    # Reuse authenticated clients across alias discovery and Sent reads.
    clients = {}

    async def client(account):
        if account not in clients:
            clients[account] = await get_service(account)
        return clients[account]

    data, errors = await refresh(client) if refresh_aliases else (load_registry(), [])
    tripped = {}
    if refresh_aliases:
        data, tripped, brake_errors = await _check_warmup(client, data)
        errors.extend(brake_errors)
    boxes = data["mailboxes"]
    limits = caps.load_send_caps()
    domains = (
        set(limits.domains)
        | set(limits.exempt)
        | {
            caps._sender_domain(entry["address"])
            for box in boxes
            for entry in [box, *box["send_as"]]
        }
    )
    if refresh_aliases:
        errors.extend(await refresh_dns(domains))
        limits = caps.load_send_caps()

    now = datetime.now(timezone.utc)
    today = now.astimezone(limits.timezone)
    snapshot = caps.SentSnapshot(limits, now)

    async def counts(account):
        service = await client(account)
        return await caps._fetch_sent(service, snapshot.fetch_after, overview=True)

    results, failures = await across([b["address"] for b in boxes], counts)
    for address, sent in results.items():
        snapshot.add(address, sent)
    scope = Path(caps.get_default_credentials_dir()).resolve(), tuple(results)
    try:
        sent_usage = await asyncio.to_thread(caps.status_usage, scope, snapshot)
    except (OSError, SQLiteError) as error:
        failures.append(f"Could not read recent Gmail send reservations: {error}")
        sent_usage = caps._status_usage(scope, snapshot)

    rows = []
    default_domains = set()
    for box in boxes:
        address = box["address"]
        aliases = [a for a in box["send_as"] if a["address"].lower() != address]
        default_from = next(
            (a["address"] for a in box["send_as"] if a.get("is_default")), address
        )
        domain = caps._sender_domain(default_from)
        default_domains.add(domain)
        warmup = caps.parse_warmup(box.get("warmup"))
        row = {
            "address": address,
            "purpose": box["purpose"],
            "default": box["default"],
            "alias_count": len(aliases),
            "warmup_day": warmup.day(today.date()) if warmup else None,
            "heavy_project": box.get("heavy_project"),
            "effective_from": default_from,
            "effective_cap": None,
            "remaining": None,
            "today": None,
            "cold_today": None,
            "rolling": None,
        }
        if warmup and warmup.hold:
            row["warmup_hold"] = box["warmup"]["hold"]
        if details:
            row["aliases"] = [a["address"] for a in aliases]
            row["send_as"] = box["send_as"]
            row["receive_addresses"] = box.get("receive_addresses", [])
            row["notes"] = box.get("notes", "")
        if address in results:
            quota = sent_usage.quota(address, limits, warmup, domain)
            row.update(
                today=quota.daily_sent,
                cold_today=quota.daily_cold,
                rolling=sent_usage.by_mailbox[address],
                workspace_sent=quota.workspace_sent,
                effective_cap=caps.effective_cap(
                    caps.MailboxQuota(limits, warmup, quota.workspace_sent), domain, now
                ),
                remaining=caps.effective_cap(quota, domain, now),
            )
            if details:
                row["remaining_by_domain"] = {
                    name: caps.effective_cap(
                        sent_usage.quota(address, limits, warmup, name), name, now
                    )
                    for name in sorted(
                        {domain, caps._sender_domain(address)}
                        | {caps._sender_domain(a["address"]) for a in aliases}
                    )
                }
        rows.append(row)
    usage = {}
    daily, rolling, oldest = (
        sent_usage.domain_today,
        sent_usage.by_domain,
        sent_usage.oldest,
    )
    for domain in sorted((domains | daily.keys() | rolling.keys()) - {""}):
        cold, reply = limits.limits(domain)
        usage[domain] = {
            "today": daily[domain],
            "rolling": rolling[domain],
            "cap": cold,
            "reply_cap": reply,
            "exempt": domain in limits.exempt,
        }
        if domain in limits.dns:
            usage[domain]["dns"] = limits.dns[domain]
        if (
            domain not in limits.exempt
            and domain in oldest
            and rolling[domain] >= cold * 0.8
        ):
            expiry = oldest[domain] + limits.window_hours * 3600
            usage[domain]["next_slot_utc"] = datetime.fromtimestamp(
                expiry, timezone.utc
            ).strftime("%Y-%m-%d %H:%M:%S UTC")
    # Surface near-cap domains even if they have a low absolute send volume.
    ordered = sorted(
        usage,
        key=lambda d: (
            "next_slot_utc" in usage[d],
            usage[d]["rolling"],
            usage[d]["today"],
        ),
        reverse=True,
    )
    shown = (
        ordered
        if details
        else [
            d
            for d in ordered
            if rolling[d] or daily[d] or (d in default_domains and d in limits.dns)
        ]
    )
    return {
        "mailboxes": rows,
        "date": today.strftime("%Y-%m-%d %Z"),
        "timezone": limits.timezone.key,
        "window_hours": limits.window_hours,
        "domains": {d: usage[d] for d in shown},
        "omitted_domains": len(usage) - len(shown),
        "refreshed_at": data["refreshed_at"],
        **({"warmup_tripped": tripped} if tripped else {}),
        "errors": errors + failures,
        "partial": bool(failures),
        "incomplete": bool(errors or failures),
        "caps_source": limits.source,
    }


def format_overview(result):
    hours = result["window_hours"]
    clock = (
        "all times UTC"
        if result["timezone"] == "UTC"
        else f"day in {result['timezone']}"
    )
    lines = [
        f"Sent recipients · last {hours}h · {clock} · details=true for aliases and inactive domains"
    ]
    for b in result["mailboxes"]:
        aliases = ", ".join(b.get("aliases", []))
        count = (
            f"{b['rolling']} sent" if b["rolling"] is not None else "counts unavailable"
        )
        day = f" · warmup day {b['warmup_day']}" if b["warmup_day"] is not None else ""
        if hold := b.get("warmup_hold"):
            day += f" · {_format_hold(hold)}"
        project = f" · {b['heavy_project']}" if b["heavy_project"] else ""
        budget = b["effective_cap"]
        available = ""
        if budget:
            left = b["remaining"]
            available = (
                f" · cold/total today {b['cold_today']}/{b['today']} used, "
                f"{budget['cold']}/{budget['total']} cap, {left['cold']}/{left['total']} left"
            )
            if b["effective_from"] != b["address"]:
                available += f" ({caps._sender_domain(b['effective_from'])})"
            if budget["reason"] == "dns_not_ready":
                available += " · DNS unready"
        noun = "alias" if b["alias_count"] == 1 else "aliases"
        lines.append(
            f"{b['address']} · {b['purpose']} · default {'yes' if b['default'] else 'no'} · {count} · {b['alias_count']} {noun}"
            + day
            + project
            + available
            + (f": {aliases}" if aliases else "")
        )
        if "send_as" in b:
            default = next(
                (a["address"] for a in b["send_as"] if a.get("is_default")), None
            )
            if default:
                lines.append(f"Default From: {default}")
        if b.get("notes"):
            lines.append(b["notes"])
    lines.append(
        f"From domain · sent last {hours}h / cold cap (reply cap) · next slot (UTC)"
        + (" · partial" if result["partial"] else "")
    )
    for d, u in result["domains"].items():
        limit = "exempt" if u["exempt"] else f"{u['cap']} ({u['reply_cap']})"
        slot = f" · {u['next_slot_utc']}" if "next_slot_utc" in u else ""
        dns = u.get("dns")
        status = " · dns unchecked"
        if dns is not None:
            status = (
                " · "
                + " ".join(
                    f"{record}✓"
                    if dns.get(record) == "pass"
                    else f"{record}:{dns.get(record, 'missing')}"
                    for record in ("spf", "dkim", "dmarc")
                )
                + f" mx:{dns.get('mx', 'missing')}"
            )
        lines.append(f"{d} · {u['rolling']}/{limit}{slot}{status}")
    if result["caps_source"].startswith("Built-in"):
        lines.append(result["caps_source"])
    lines.append("For triage use state=our_turn, only=humans.")
    return "\n".join(error_lines(result["errors"]) + lines)
