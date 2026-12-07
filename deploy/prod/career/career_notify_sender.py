#!/usr/bin/env python3
"""Career notification sender (Phase A4-c1b). Delivers career stage-change notifications to Discord.

The career watcher used to send these itself, so the process that reads career mail also held the Discord
credential. This sender runs separately, as the identity that already holds the Discord credential. It reads pending
notifications through the scoped career-notify route and marks each one sent, by exact audit id, right after Discord
accepts it. It opens no database and holds no career-intake, resolver or Google credential.

- **Same message text** as the watcher sent, from the values recorded when the stage changed.
- **Delivery.** Each notification is marked sent immediately after Discord accepts it, so it is sent at most once,
  except when marking fails after a successful send (the API is unreachable at that moment); that notification is then
  sent once more on the next run.
- **Failures.** A Discord failure leaves the notification pending, and the next run retries it until it leaves the
  API's window (48 hours). A refused or unreachable API stops the run with a non-zero exit, and nothing is marked.
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from career_notify_client import CareerNotifyClient, NotifyError  # noqa: E402

PRODUCTIVITY = Path.home() / ".hermes/automation/productivity"
MAX_ROUNDS = 5  # pending returns at most 50 per call; a run delivers at most 250


def format_message(n: dict) -> str:
    """The watcher's Discord text, unchanged."""
    return ("😈 **LILITH Career**\n\n"
            f"**{n['company']} — {n['role']}**\n"
            f"`{n['previous_stage'] or 'new'}` → **{n['new_stage']}**\n\n"
            f"Confidence: {n['confidence']:.0%}\n"
            "Career CRM updated automatically.")


def run(client, send, out=print) -> dict:
    """Deliver pending notifications. Returns counts; raises NotifyError if the API refuses."""
    sent, failed, attempted = 0, 0, set()
    for _ in range(MAX_ROUNDS):
        fresh = [n for n in client.pending() if n["audit_id"] not in attempted]
        if not fresh:
            break
        for n in fresh:
            attempted.add(n["audit_id"])
            try:
                send(format_message(n))
            except Exception as exc:  # leave it pending; the next run retries
                failed += 1
                out(f"CAREER NOTIFY DISCORD ERROR audit_id={n['audit_id']} {type(exc).__name__}")
                continue
            client.sent([n["audit_id"]])
            sent += 1
    return {"sent": sent, "failed": failed}


def main() -> int:
    print(datetime.now(timezone.utc).isoformat(), "CAREER NOTIFY START")
    sys.path.insert(0, str(PRODUCTIVITY))
    from discord_notifier import send_discord
    try:
        result = run(CareerNotifyClient(), send_discord)
    except NotifyError as exc:
        print(f"CAREER NOTIFY FAILED {exc}")
        return 2
    print(f"CAREER NOTIFY sent={result['sent']} failed={result['failed']}")
    if result["failed"]:
        print(f"CAREER NOTIFY DEGRADED failed={result['failed']} (left pending; retried next run)")
    print(datetime.now(timezone.utc).isoformat(), "CAREER NOTIFY OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
