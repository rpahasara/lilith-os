#!/usr/bin/env python3
"""Career entity resolver through the Core API (Phase A2b). Replaces entity_resolver.main(); opens no database.

It reuses the resolver's decision code (imported from the installed entity_resolver.py): which records are ambiguous,
the deterministic score, the model check, the confidence thresholds and the keeper choice. Reading and merging are
different, and so is one decision: a model-derived match is never merged automatically.
  1. the applications and their activities come from POST /career/resolver/snapshot (a closed, read-only projection
     of exactly what load_apps / load_activities read), instead of a database connection;
  2. the pass is decided exactly as before, and prints the same PROPOSE / REVIEW lines;
  3. with --apply, the pass's strong deterministic merges (source python) go to POST /career/resolver/merge as one
     batch, which is one transaction, as the old pass was. Each merge carries the revisions of the two records it was
     decided on. Model-derived matches (medium evidence) are printed as REVIEW and never sent, whatever confidence
     the model gave. The API does not trust this script: it recomputes the evidence and applies its own policy; a
     merge it does not allow automatically is reported as HELD and changes nothing. Review-level proposals are
     printed and never applied, as before;
  4. if the API refuses or cannot be reached, nothing from the pass is applied, the script exits non-zero, and the
     next pass decides again from a fresh snapshot. A replayed merge is reported as already applied, not repeated.
Output keeps the resolver's summary line (ENTITY RESOLVER OK ...).

    entity_resolver_api.py [--apply]
"""
from __future__ import annotations

import argparse
import importlib
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from career_resolver_client import MAX_MERGES, CareerResolverClient, ResolverError  # noqa: E402

RESOLVER_DIR = Path(os.environ.get("LILITH_CAREER_EXTRACTOR_DIR", Path.home() / ".hermes/lilith-os/apps/career"))


def load_resolver():
    sys.path.insert(0, str(RESOLVER_DIR))
    return importlib.import_module("entity_resolver")


def decide(res, apps: list, activities: dict, revisions: dict, out=print) -> tuple[list, dict]:
    """entity_resolver.main()'s pass, over the snapshot. Returns (auto-apply merges, counts)."""
    def acts(app_id):
        return activities.get(app_id, [])

    ambiguous = [a for a in apps if res.is_ambiguous(a)]
    counts = {"ambiguous": len(ambiguous), "proposals": 0, "python": 0, "lilith": 0, "model_calls": 0}
    merges, consumed, evaluated_pairs = [], set(), set()

    for a in ambiguous:
        if a["id"] in consumed:
            continue
        aa = acts(a["id"])
        best = None
        for b in apps:
            if a["id"] == b["id"] or b["id"] in consumed:
                continue
            pair = tuple(sorted((a["id"], b["id"])))
            if pair in evaluated_pairs:
                continue
            bb = acts(b["id"])
            score, reasons = res.deterministic_score(a, aa, b, bb)
            evaluated_pairs.add(pair)
            if not best or score > best["score"]:
                best = {"app": b, "activities": bb, "score": score, "reasons": reasons}
        if not best:
            continue
        b, bb = best["app"], best["activities"]

        if best["score"] >= 8:  # very strong deterministic match
            decision = {"decision": "merge", "confidence": 0.99, "reason": "+".join(best["reasons"])}
            source = "python"
            counts["python"] += 1
        elif best["score"] >= 2:  # medium evidence: ask LILITH
            if not set(best["reasons"]) & {"same_thread", "compatible_role", "subject_overlap", "same_company"}:
                continue
            decision = res.lilith_resolve(a, aa, b, bb)
            counts["model_calls"] += 1
            source = "lilith"
        else:
            continue

        if not decision or decision["decision"] != "merge" or decision["confidence"] < 0.85:
            continue
        counts["proposals"] += 1
        # Model confidence is never authorization: only strong deterministic matches are merged automatically.
        auto_apply_eligible = decision["confidence"] >= 0.95 and source == "python"
        if source == "lilith":
            counts["lilith"] += 1
        keep_id, remove_id = res.choose_keeper(a, aa, b, bb)
        out(f"{'PROPOSE' if auto_apply_eligible else 'REVIEW'} {remove_id} -> {keep_id} "
            f"source={source} confidence={decision['confidence']:.2f} reason={decision['reason']}")
        # One entity may participate in only one merge per pass; multi-record journeys converge across passes.
        consumed.add(keep_id)
        consumed.add(remove_id)
        if auto_apply_eligible:
            merges.append({"keep_id": keep_id, "remove_id": remove_id, "keep_revision": revisions[keep_id],
                           "remove_revision": revisions[remove_id], "source": source,
                           "confidence": decision["confidence"], "reason": decision["reason"]})
    return merges, counts


def run(res, client, apply: bool, out=print) -> int:
    apps, activities, revisions = client.snapshot()
    merges, counts = decide(res, apps, activities, revisions, out)
    applied = 0
    if apply and merges:
        deferred = merges[MAX_MERGES:]
        if deferred:  # they are decided again on the next pass
            out(f"ENTITY RESOLVER DEFERRED merges={len(deferred)}")
        result = client.merge(merges[:MAX_MERGES])
        applied = result["applied"] + result["already_applied"]
        for r in result["results"]:
            if r["status"] == "held":
                out(f"HELD {r['remove_id']} -> {r['keep_id']} reason={r.get('reason', '')}")
    out("ENTITY RESOLVER OK "
        f"ambiguous={counts['ambiguous']} proposals={counts['proposals']} python={counts['python']} "
        f"lilith={counts['lilith']} model_calls={counts['model_calls']} applied={applied} "
        f"mode={'APPLY' if apply else 'DRY_RUN'}")
    return applied


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="Actually apply approved merges.")
    args = parser.parse_args(argv)
    try:
        run(load_resolver(), CareerResolverClient(), args.apply)
    except ResolverError as exc:
        print(f"ENTITY RESOLVER FAILED nothing applied: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
