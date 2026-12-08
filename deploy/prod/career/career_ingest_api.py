#!/home/lilith/.hermes/google-venv/bin/python
"""Career ingestion through the Core API (Phase A2). Replaces career_extractor_v2.main(); opens no database.

It reuses the extractor's Gmail fetch, counterparty and classification code unchanged (imported from the installed
career_extractor_v2.py). Only the storage step is different:
  1. fetch both accounts from the stored cursor (minus the overlap), as before;
  2. ask the API which message ids are already recorded and skip them before any model call, as before;
  3. classify the rest, as before. A classification whose model call FAILED (the isolated classifier did not
     answer: provider refusal, rate limit, timeout, or a reply that is not a valid IGNORE or classification) is not
     a decision: the message is counted as classifier_failed, not ignored, and its account keeps its previous
     cursor, so the next run reads that window again (re-reads are free of duplicates: recorded messages are
     skipped in step 2);
     A fetch that returned the extractor's per-run limit (MAX_MESSAGES_PER_ACCOUNT, newest first) may have left
     older messages unread: that account also keeps its previous cursor, and the run says so (FETCH LIMIT REACHED);
  4. submit the classified messages to POST /career/intake (one transaction per batch, idempotent on message id);
  5. advance the cursor only after every batch was accepted. If anything fails, the cursor stays put and the
     next run re-reads the same window; the API records each message at most once.
Output keeps the extractor's lines (CAREER_STAGE_CHANGE ..., CAREER INTELLIGENCE V2 OK ...) and adds one
CAREER_STAGE_CHANGE_JSON line per change carrying the audit id. Notifications are delivered separately, by
career_notify_sender.py (Phase A4-c1b).
"""
from __future__ import annotations

import importlib
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from career_intake_client import CareerIntakeClient, build_item  # noqa: E402

EXTRACTOR_DIR = Path(os.environ.get("LILITH_CAREER_EXTRACTOR_DIR",
                                    Path.home() / ".hermes/lilith-os/apps/career"))


def load_extractor():
    sys.path.insert(0, str(EXTRACTOR_DIR))
    return importlib.import_module("career_extractor_v2")


def _classifier_failures(ext) -> int:
    """Failed model runs so far (isolated_classifier's stand-in); 0 when the extractor has no such counter."""
    return int(getattr(getattr(ext, "subprocess", None), "failures", 0) or 0)


def run(ext, client, now=None, out=print) -> dict:
    now = now or datetime.now(timezone.utc)
    state = ext.load_ingest_state()
    now_epoch = int(now.timestamp())
    default_since = int((now - timedelta(days=ext.LOOKBACK_DAYS)).timestamp())
    accounts = [("primary", ext.PRIMARY_TOKEN), ("secondary", ext.SECONDARY_TOKEN)]

    limit = getattr(ext, "MAX_MESSAGES_PER_ACCOUNT", None)
    messages, floor, full = [], {}, {}
    for account, token in accounts:
        previous = state.get("accounts", {}).get(account, {}).get("last_scan_epoch")
        since = default_since if previous is None else max(0, int(previous) - ext.INGEST_OVERLAP_SECONDS)
        floor[account] = default_since if previous is None else int(previous)
        fetched = ext.fetch_account(token, account, since)
        if limit and len(fetched) >= limit:    # the window may hold more than one fetch returns: never skip past it
            full[account] = len(fetched)
        messages.extend(fetched)
    messages = list({(m["account"], m["message_id"]): m for m in messages}.values())

    seen = client.seen([m["message_id"] for m in messages])
    counts = {"career": 0, "ignored": 0, "duplicates": 0, "python": 0, "lilith": 0, "model_calls": 0,
              "intake_quarantine": 0, "classifier_failed": 0}
    quarantined = getattr(client, "quarantined", set())
    items, hold = [], {}
    for message in messages:
        if message["message_id"] in quarantined:   # the owner marked it a test email: never classified
            counts["intake_quarantine"] += 1
            continue
        if message["message_id"] in seen:
            counts["duplicates"] += 1
            continue
        failed_before = _classifier_failures(ext)
        result = ext.classify(message)
        counts["model_calls"] += result.get("model_calls", 0)
        if _classifier_failures(ext) > failed_before:   # no answer is not a decision: read it again next run
            counts["classifier_failed"] += 1
            # The account keeps its previous cursor, a position Gmail itself served (`after:` filters on its own
            # receipt time). The Date header is the sender's clock and is not used for positioning.
            hold[message["account"]] = floor[message["account"]]
            continue
        if result["decision"] == "ignore":
            counts["ignored"] += 1
            continue
        counts["career"] += 1
        counts["python" if result["source"] == "python" else "lilith"] += 1
        items.append(build_item(message, result, ext.counterparty(message)))

    response = client.submit(items) if items else {"stage_changes": [], "recorded": 0, "duplicates": 0}
    # Recorded concurrently by another run between the seen check and the submit: not new career mail.
    counts["career"] -= response["duplicates"] + response.get("quarantined", 0)
    counts["duplicates"] += response["duplicates"]
    counts["intake_quarantine"] += response.get("quarantined", 0)

    for account in full:
        hold[account] = floor[account]
    for account, _ in accounts:  # only now: every batch has been accepted; held where a classification failed
        state.setdefault("accounts", {}).setdefault(account, {})["last_scan_epoch"] = hold.get(account, now_epoch)
    ext.save_ingest_state(state)

    for change in response["stage_changes"]:
        out("CAREER_STAGE_CHANGE "
            f"application_id={change['application_id']} "
            f"previous={change['previous_stage'] or 'none'} "
            f"stage={change['new_stage']} "
            f"source={change['source']} "
            f"confidence={change['confidence']:.2f}")
        out("CAREER_STAGE_CHANGE_JSON " + json.dumps(change, ensure_ascii=False, sort_keys=True))
    out("CAREER INTELLIGENCE V2 OK "
        f"scanned={len(messages)} career={counts['career']} ignored={counts['ignored']} "
        f"duplicates={counts['duplicates']} python={counts['python']} lilith={counts['lilith']} "
        f"model_calls={counts['model_calls']} intake_quarantine={counts['intake_quarantine']} "
        f"classifier_failed={counts['classifier_failed']}")
    for account, fetched in full.items():
        out(f"CAREER FETCH LIMIT REACHED account={account} fetched={fetched} limit={limit} "
            f"cursor_kept={hold[account]}")
    return {"counts": counts, "stage_changes": response["stage_changes"], "fetch_limit_reached": sorted(full)}


def degraded_line(result: dict) -> str | None:
    """The run's loud line when it left work for a later run, else None. The caller prints it and exits non-zero, so
    the unit reports a failure (as with CAREER GMAIL DEGRADED) instead of a silent success."""
    failed, full = result["counts"].get("classifier_failed", 0), result.get("fetch_limit_reached", [])
    if not failed and not full:
        return None
    return (f"CAREER INGEST DEGRADED classifier_failed={failed} fetch_limit_reached={','.join(full) or 'none'} "
            "(cursor kept; read again next run)")


def main():
    run(load_extractor(), CareerIntakeClient())


if __name__ == "__main__":
    main()
