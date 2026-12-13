#!/usr/bin/env python3
"""Preview or apply mailbox assignments from a private JSON plan."""

import argparse
import fcntl
import json
import os
import shutil
import stat
import tempfile
from datetime import datetime, timezone
from pathlib import Path


def seed(data, plan):
    projects = plan["projects"]
    warmup_projects = set(plan.get("warmup", []))
    if not isinstance(projects, dict) or not all(
        isinstance(v, str) for v in projects.values()
    ):
        raise ValueError("Expected projects mapping addresses to project names")
    if not warmup_projects <= projects.keys():
        raise ValueError("Each warmup address needs a project")
    if warmup_projects:
        start_date = (
            datetime.strptime(plan["start_date"], "%Y-%m-%d").date().isoformat()
        )
    boxes = {box["address"].strip().lower(): box for box in data["mailboxes"]}
    missing = projects.keys() - boxes.keys()
    if missing:
        raise ValueError(f"Missing inboxes: {', '.join(sorted(missing))}")

    changes = []
    for address, box in boxes.items():
        if address not in projects:
            continue
        old, new = {}, {}
        if box.get("heavy_project") != projects[address]:
            if "heavy_project" in box:
                old["heavy_project"] = box["heavy_project"]
            new["heavy_project"] = projects[address]
        if address in warmup_projects:
            warmup = box.get("warmup", {})
            if warmup.get("start_date") != start_date:
                if "start_date" in warmup:
                    old["warmup"] = {"start_date": warmup["start_date"]}
                new["warmup"] = {"start_date": start_date}
                box.setdefault("warmup", {}).update(new["warmup"])
        if new:
            changes.append((address, old, new))
            if "heavy_project" in new:
                box["heavy_project"] = new["heavy_project"]
    return changes


def update(path, plan, apply=False):
    data = json.loads(path.read_text(encoding="utf-8"))
    changes = seed(data, plan)
    for address, old, new in changes:
        previous = f"-{json.dumps(old)} " if old else ""
        print(f"{address} {previous}+{json.dumps(new)}")
    if not changes:
        print("No changes.")
    if apply and changes:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        backup = path.with_name(f"{path.name}.{stamp}.bak")
        shutil.copy2(path, backup)
        print(f"Backup saved to {backup}")
        with tempfile.NamedTemporaryFile(
            dir=path.parent, delete=False, mode="w", encoding="utf-8"
        ) as tmp:
            try:
                json.dump(data, tmp, indent=2, ensure_ascii=False)
                tmp.write("\n")
                os.fchmod(tmp.fileno(), stat.S_IMODE(path.stat().st_mode))
                tmp.close()
                os.replace(tmp.name, path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--path",
        type=Path,
        default=Path(
            os.getenv(
                "GMAIL_MAILBOXES_FILE", "~/.local/share/workspace-mcp/mailboxes.json"
            )
        ),
    )
    parser.add_argument("--plan", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    path = args.path.expanduser()
    try:
        plan = json.loads(args.plan.expanduser().read_text(encoding="utf-8"))
        if args.dry_run:
            update(path, plan)
        else:
            # Coordinate with alias refreshes and other mailbox registry edits.
            with path.with_name(path.name + ".lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                update(path, plan, apply=True)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        parser.exit(1, f"Could not seed mailbox registry: {error}\n")


if __name__ == "__main__":
    main()
