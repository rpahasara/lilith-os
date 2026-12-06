#!/usr/bin/env python3
"""Career watcher through the Core API (Phase A2). Replaces career_watcher.py; opens no database.

Differences from career_watcher.py:
  * the stage-change audit rows are written by the API in the same transaction as the change (the old watcher wrote
    them afterwards, in a second connection), so this script no longer audits;
  * after a Discord message is sent, the notification is marked sent through POST /career/intake/notified, by the
    exact audit id, instead of updating "the latest audit row for that application" directly.
  * the entity-resolver step runs entity_resolver_api.py (Phase A2b), which decides exactly as entity_resolver.py did
    but reads and merges through the Core API with its own credential, so the watcher no longer runs any database
    writer.
The Discord text is unchanged.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from career_intake_client import CareerIntakeClient  # noqa: E402

HOME = Path.home()
INGEST = HERE / "career_ingest_api.py"
RESOLVER = HERE / "entity_resolver_api.py"
PRODUCTIVITY = HOME / ".hermes/automation/productivity"


def run(cmd):
    proc = subprocess.run([str(x) for x in cmd], capture_output=True, text=True, timeout=900)
    output, error = (proc.stdout or "").strip(), (proc.stderr or "").strip()
    if output:
        print(output)
    if proc.returncode != 0:
        if error:
            print(error)
        raise SystemExit(proc.returncode)
    return output


def get_metric(output, name):
    match = re.search(rf"\b{name}=(\d+)\b", output)
    return int(match.group(1)) if match else 0


def parse_changes(output):
    return [json.loads(line.split(" ", 1)[1]) for line in output.splitlines()
            if line.startswith("CAREER_STAGE_CHANGE_JSON ")]


def notify(changes, client, send):
    sent, marked = 0, []
    for change in changes:
        message = ("😈 **LILITH Career**\n\n"
                   f"**{change['company']} — {change['role']}**\n"
                   f"`{change['previous_stage'] or 'new'}` → **{change['new_stage']}**\n\n"
                   f"Confidence: {change['confidence']:.0%}\n"
                   "Career CRM updated automatically.")
        try:
            send(message)
        except Exception as exc:
            print(f"CAREER DISCORD ERROR application_id={change['application_id']} {type(exc).__name__}: {exc}")
            continue
        sent += 1
        marked.append(change["audit_id"])
    if marked:
        client.notified(marked)
    return sent


def main():
    print(datetime.now(timezone.utc).isoformat(), "CAREER WATCH START")
    output = run([INGEST])  # its shebang selects the Google venv, as the extractor did
    changes = parse_changes(output)
    print(f"CAREER AUDIT stage_changes={len(changes)} entries_written={len(changes)} (written by the API)")
    sys.path.insert(0, str(PRODUCTIVITY))
    from discord_notifier import send_discord
    sent = notify(changes, CareerIntakeClient(), send_discord)
    print(f"CAREER NOTIFY stage_changes={len(changes)} discord_sent={sent}")
    if get_metric(output, "career") > 0:
        print(f"CAREER CHANGED new_career={get_metric(output, 'career')} resolver=run")
        run([RESOLVER])  # dry run: automatic merging stays off until World Model identity supersession exists
    else:
        print("CAREER UNCHANGED resolver=skipped model_calls=0")
    print(datetime.now(timezone.utc).isoformat(), "CAREER WATCH OK")


if __name__ == "__main__":
    main()
