#!/usr/bin/env python3
"""Career watcher through the Core API (Phase A2). Replaces career_watcher.py; opens no database.

Differences from career_watcher.py:
  * the stage-change audit rows are written by the API in the same transaction as the change (the old watcher wrote
    them afterwards, in a second connection), so this script no longer audits;
  * it sends no Discord message and holds no Discord credential (Phase A4-c1b). The API records each stage change
    with a pending notification, and career_notify_sender.py, a separate process with its own scoped credential,
    delivers it with the same text and marks it sent by exact audit id.
The Discord text and the entity-resolver step are unchanged. entity_resolver.py still opens the database itself: it is
the remaining direct career writer and moves to the API in a follow-up (A2b) before the database changes owner (A4).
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

HOME = Path.home()
CAREER_DIR = Path(os.environ.get("LILITH_CAREER_EXTRACTOR_DIR", HOME / ".hermes/lilith-os/apps/career"))
INGEST = HERE / "career_ingest_api.py"
RESOLVER = CAREER_DIR / "entity_resolver.py"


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


def main():
    print(datetime.now(timezone.utc).isoformat(), "CAREER WATCH START")
    output = run([INGEST])  # its shebang selects the Google venv, as the extractor did
    changes = parse_changes(output)
    print(f"CAREER AUDIT stage_changes={len(changes)} entries_written={len(changes)} (written by the API)")
    print(f"CAREER NOTIFY stage_changes={len(changes)} delivery=career_notify_sender")
    if get_metric(output, "career") > 0:
        print(f"CAREER CHANGED new_career={get_metric(output, 'career')} resolver=run")
        run([RESOLVER, "--apply"])
    else:
        print("CAREER UNCHANGED resolver=skipped model_calls=0")
    print(datetime.now(timezone.utc).isoformat(), "CAREER WATCH OK")


if __name__ == "__main__":
    main()
