# -*- coding: utf-8 -*-
"""Career resolver (Phase A2b): the entity resolver's narrowly scoped read and merge path. TEST_ONLY; synthetic data.

Covers authentication (own credential only: not the career-intake token, not the general write token, no loopback
trust), the closed read-only snapshot, validation before any write, the trust boundary (the API recomputes the
evidence; a caller's confidence never authorizes; revisions, keeper rule, FORGET tombstones and owner-asserted
beliefs; model-derived matches never merge automatically; held merges for competing candidates, cross-account
threads, shared recruiters, different companies, conflicting roles and World Model beliefs), merge semantics and
audit rows, exact reversal bound to the post-merge state, whole-pass atomicity, idempotent replay, concurrent merges
and concurrent ingestion, failure recovery, and parity with the resolver it replaces: the preserved entity_resolver.py is executed against one database and the API resolver against
another, and every table and output line must match. Handlers are called directly, because CI has no httpx.
"""
import contextlib
import hashlib
import hmac
import importlib.util
import io
import json
import os
import random
import tempfile
import sqlite3
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
CAREER = REPO / "deploy" / "prod" / "career"
SNAPSHOT = REPO / "integrations" / "hermes" / "history" / "prod" / "hermes-home" / "lilith-os" / "apps" / "career"
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(CAREER))
sys.path.insert(0, str(HERE))
import app  # noqa: E402
import career_intake_client  # noqa: E402
import career_resolver_client as client_mod  # noqa: E402
import career_watcher_api  # noqa: E402
import entity_resolver_api  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from test_career_intake import TOKEN as INTAKE_TOKEN, WRITE_TOKEN, dump, item, new_db  # noqa: E402

TOKEN = "TEST_ONLY-career-resolver-" + "r" * 32
ROUTES = {"/career/resolver/snapshot": app.career_resolver_snapshot, "/career/resolver/merge": app.career_resolver_merge}


def load_original():
    """The preserved entity_resolver.py, as a module of its own."""
    spec = importlib.util.spec_from_file_location("entity_resolver_original", SNAPSHOT / "entity_resolver.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Synthetic model answers per application pair; any other pair would be a test bug.
MODEL = {(8, 9): {"decision": "merge", "confidence": 0.97, "reason": "TEST_ONLY same platform subject"},
         (5, 6): {"decision": "merge", "confidence": 0.90, "reason": "TEST_ONLY probably the same"}}


def fake_model(a, _aa, b, _bb):
    return dict(MODEL[tuple(sorted((a["id"], b["id"])))])


def seed(path):
    """Nine synthetic applications: two strong deterministic duplicates in one account and thread (2 -> 1, 4 -> 3),
    a model-derived match at 0.97 that stays a reviewable proposal (8 -> 9), a review-level model proposal at 0.90
    (5/6), and an ambiguous record with no candidate (7)."""
    conn = sqlite3.connect(path)
    conn.executescript("""
    INSERT INTO companies(id, name, domain) VALUES (1, 'Synthetic Org A', 'a.example.test'),
      (2, 'Synthetic Org B', 'b.example.test'), (3, 'Synthetic Org C', 'c.example.test');
    INSERT INTO people(id, name, email, company_id) VALUES (1, 'Synthetic Recruiter A', 'ra@a.example.test', 1),
      (2, 'Synthetic Recruiter B', 'rb@b.example.test', 2);
    INSERT INTO job_applications(id, company_id, role_title, stage, source, source_account, confidence, recruiter_id)
    VALUES (1, 1, 'TEST_ONLY Cloud Engineer', 'applied', 'gmail', 'primary', 0.9, 1),
      (2, NULL, 'Unknown Role', 'screening', 'gmail', 'primary', 0.8, 1),
      (3, 2, 'TEST_ONLY Security Analyst', 'screening', 'gmail', 'secondary', 0.9, 2),
      (4, 2, 'position', 'applied', 'gmail', 'secondary', 0.7, NULL),
      (5, NULL, 'Unknown Role', 'applied', 'gmail', 'primary', 0.6, NULL),
      (6, 3, 'TEST_ONLY Data Engineer', 'discovered', 'gmail', 'primary', 0.6, NULL),
      (7, NULL, 'opportunity', 'closed', 'gmail', 'primary', 0.5, NULL),
      (8, NULL, 'position', 'applied', 'gmail', 'primary', 0.6, NULL),
      (9, 3, 'TEST_ONLY Platform Engineer', 'applied', 'gmail', 'primary', 0.7, NULL);
    INSERT INTO career_activities(application_id, activity_type, title, details, source, source_message_id,
      source_thread_id, confidence) VALUES
      (1, 'applied', 'TEST_ONLY Cloud Engineer application received', 'TEST_ONLY', 'gmail', 'm1', 'tA', 0.9),
      (2, 'interview', 'TEST_ONLY interview scheduling', 'TEST_ONLY', 'gmail', 'm2', 'tA', 0.8),
      (3, 'screening', 'TEST_ONLY Security screening call', 'TEST_ONLY', 'gmail', 'm3', 'tB', 0.9),
      (4, 'applied', 'Synthetic Security update', 'TEST_ONLY', 'gmail', 'm4', 'tB', 0.7),
      (5, 'applied', 'TEST_ONLY pipeline note', 'TEST_ONLY', 'gmail', 'm5', 'tD', 0.6),
      (6, 'discovered', 'TEST_ONLY pipeline listing', 'TEST_ONLY', 'gmail', 'm6', 'tE', 0.6),
      (7, 'closed', 'TEST_ONLY zebra quartz', 'TEST_ONLY', 'gmail', 'm7', 'tF', 0.5),
      (8, 'applied', 'TEST_ONLY Platform role update', 'TEST_ONLY', 'gmail', 'm8', 'tG', 0.6),
      (9, 'applied', 'TEST_ONLY Platform role interview', 'TEST_ONLY', 'gmail', 'm9', 'tH', 0.7);
    INSERT INTO career_events(event_type, entity_type, entity_id, source, confidence, payload_json) VALUES
      ('career.applied', 'job_application', 1, 'gmail', 0.9, '{}'),
      ('career.interview', 'job_application', 2, 'gmail', 0.8, '{}'),
      ('career.applied', 'job_application', 4, 'gmail', 0.7, '{}'),
      ('career.applied', 'company', 4, 'gmail', 0.7, '{}');
    """)
    conn.commit()
    conn.close()


def handler_post(url, body, headers, fail=None):
    """The resolver client's transport, routed into the handlers in-process."""
    path = url.split("8765", 1)[1]
    if fail and fail(path):
        return 503, {"detail": "TEST_ONLY unavailable"}
    try:
        return 200, ROUTES[path](body, x_lilith_os_career_resolver=headers.get(client_mod.HEADER))
    except HTTPException as exc:
        return exc.status_code, {"detail": exc.detail}


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class Base(unittest.TestCase):
    def setUp(self):
        self.db = new_db()
        self.addCleanup(lambda: self.db.exists() and self.db.unlink())
        seed(self.db)
        patch_db = mock.patch.object(app, "DB", self.db)
        patch_db.start()
        self.addCleanup(patch_db.stop)
        patch_env = mock.patch.dict(os.environ)
        patch_env.start()
        self.addCleanup(patch_env.stop)
        os.environ["LILITH_OS_CAREER_RESOLVER_TOKEN"] = TOKEN
        os.environ["LILITH_OS_CAREER_INTAKE_TOKEN"] = INTAKE_TOKEN
        os.environ["LILITH_OS_WRITE_AUTH"] = "enforced"
        os.environ["LILITH_OS_WRITE_TOKEN"] = WRITE_TOKEN
        os.environ.pop("LILITH_OS_TRUST_LOOPBACK", None)
        erasure = tempfile.mkdtemp(prefix="erasure-base-")         # a configured, empty World Model erasure ledger
        self.addCleanup(lambda: [os.remove(os.path.join(erasure, f)) for f in os.listdir(erasure)] and os.rmdir(erasure))
        Path(erasure, "key").write_bytes(b"k" * 40)
        os.environ.update(LILITH_WORLD_ERASURE_KEY=os.path.join(erasure, "key"),
                          LILITH_WORLD_ERASURE_LEDGER=os.path.join(erasure, "ledger.jsonl"))

    def merge(self, merges, cred=TOKEN):
        return app.career_resolver_merge({"merges": with_revisions(merges)}, x_lilith_os_career_resolver=cred)

    def code(self, fn):
        with self.assertRaises(HTTPException) as caught:
            fn()
        return caught.exception.status_code, caught.exception.detail


def m(keep, remove, confidence=0.99, source="python", reason="TEST_ONLY same_thread"):
    return {"keep_id": keep, "remove_id": remove, "source": source, "confidence": confidence, "reason": reason}


def revisions():
    try:
        out = app.career_resolver_snapshot({}, x_lilith_os_career_resolver=TOKEN)
    except HTTPException:
        return {}
    return {int(k): v for k, v in out["revisions"].items()}


def with_revisions(merges):
    """Fill in the current revisions for merges that do not carry their own (a missing record gets a dummy)."""
    if not isinstance(merges, list):
        return merges
    revs = revisions()
    out = []
    for x in merges:
        if isinstance(x, dict) and "keep_revision" not in x and isinstance(x.get("keep_id"), int):
            x = {**x, "keep_revision": revs.get(x["keep_id"], "0" * 64),
                 "remove_revision": revs.get(x.get("remove_id"), "0" * 64)}
        out.append(x)
    return out


class Authentication(Base):
    CALLS = {
        "/career/resolver/snapshot": lambda c: app.career_resolver_snapshot({}, x_lilith_os_career_resolver=c),
        "/career/resolver/merge": lambda c: app.career_resolver_merge({"merges": [m(1, 2)]},
                                                                      x_lilith_os_career_resolver=c),
    }

    def test_every_resolver_route_is_covered_and_uses_only_its_own_credential(self):
        routes = {r.path for r in app.app.routes if getattr(r, "path", "").startswith("/career/resolver")}
        self.assertEqual(routes, set(self.CALLS))
        for r in app.app.routes:
            if getattr(r, "path", "") in self.CALLS:
                self.assertEqual({p.alias for p in r.dependant.header_params}, {"x-lilith-os-career-resolver"}, r.path)

    def test_unset_or_short_token_refuses_and_touches_nothing(self):
        before = digest(self.db)
        for value in (None, "short"):
            if value is None:
                os.environ.pop("LILITH_OS_CAREER_RESOLVER_TOKEN", None)
            else:
                os.environ["LILITH_OS_CAREER_RESOLVER_TOKEN"] = value
            for path, call in self.CALLS.items():
                self.assertEqual(self.code(lambda: call(TOKEN)), (503, "CAREER_RESOLVER_UNCONFIGURED"), path)
        self.assertEqual(digest(self.db), before)

    def test_missing_wrong_intake_or_general_write_token_is_refused(self):
        before = digest(self.db)
        for cred in (None, "", "x" * 40, INTAKE_TOKEN, WRITE_TOKEN, TOKEN + "x", 12345):
            for path, call in self.CALLS.items():
                self.assertEqual(self.code(lambda: call(cred)), (401, "CAREER_RESOLVER_NOT_AUTHENTICATED"), path)
        self.assertEqual(digest(self.db), before)

    def test_loopback_trust_and_open_write_mode_do_not_open_the_routes(self):
        os.environ["LILITH_OS_TRUST_LOOPBACK"] = "1"
        os.environ["LILITH_OS_WRITE_AUTH"] = "open"
        for path, call in self.CALLS.items():
            self.assertEqual(self.code(lambda: call(None)), (401, "CAREER_RESOLVER_NOT_AUTHENTICATED"), path)

    def test_resolver_token_does_not_open_career_intake(self):
        self.assertEqual(self.code(lambda: app.career_intake({"items": [item("m-x")]}, x_lilith_os_career_intake=TOKEN)),
                         (401, "CAREER_INTAKE_NOT_AUTHENTICATED"))
        self.assertEqual(self.code(lambda: app.career_intake_notified({"audit_ids": [1]},
                                                                      x_lilith_os_career_intake=TOKEN)),
                         (401, "CAREER_INTAKE_NOT_AUTHENTICATED"))


class Snapshot(Base):
    def test_closed_projection_matches_what_the_resolver_reads(self):
        out = app.career_resolver_snapshot({}, x_lilith_os_career_resolver=TOKEN)
        self.assertEqual(set(out), {"applications", "activities", "revisions"})
        self.assertEqual({int(k) for k in out["revisions"]}, {a["id"] for a in out["applications"]})
        for rev in out["revisions"].values():
            self.assertRegex(rev, r"^[0-9a-f]{64}$")  # a digest only: it reveals nothing beyond the projection
        for a in out["applications"]:
            self.assertEqual(tuple(a), app._RESOLVER_APPLICATION_FIELDS)
        for acts in out["activities"].values():
            for act in acts:
                self.assertEqual(tuple(act), app._RESOLVER_ACTIVITY_FIELDS)  # no details, no payloads
        original = load_original()
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            self.assertEqual(out["applications"], original.load_apps(conn))
            for a in out["applications"]:
                self.assertEqual(out["activities"][str(a["id"])], original.load_activities(conn, a["id"]))
        finally:
            conn.close()

    def test_snapshot_is_read_only_and_never_creates_a_store(self):
        before = digest(self.db)
        app.career_resolver_snapshot({}, x_lilith_os_career_resolver=TOKEN)
        self.assertEqual(digest(self.db), before)
        missing = self.db.with_name(self.db.stem + "-missing.db")
        with mock.patch.object(app, "DB", missing):
            self.assertEqual(self.code(lambda: app.career_resolver_snapshot({}, x_lilith_os_career_resolver=TOKEN)),
                             (503, "CAREER_RESOLVER_STORE_UNAVAILABLE"))
        self.assertFalse(missing.exists())


class Validation(Base):
    def test_invalid_batches_are_refused_before_any_write(self):
        before = digest(self.db)
        bad = [
            [],
            [m(1, 2)] * 51,
            [m(1, 1)],
            [m(1, 2, confidence=0.94)],          # review-level proposals never reach the API
            [m(1, 2, confidence=1.5)],
            [m(1, 2, confidence=True)],
            [m(1, 2, source="admin")],
            [m(1, 2, reason="x" * 301)],
            [{"keep_id": "1", "remove_id": 2, "source": "python", "confidence": 0.99, "reason": ""}],
            [m(1, 2), m(3, 1)],                  # an application in two merges of one pass
            [m(1, 2), m(1, 4)],
            ["not an object"],
        ]
        for merges in bad:
            status, _ = self.code(lambda: self.merge(merges))
            self.assertEqual(status, 400, merges[:1])
        self.assertEqual(self.code(lambda: app.career_resolver_merge(None, x_lilith_os_career_resolver=TOKEN))[0], 400)
        self.assertEqual(digest(self.db), before)


class Semantics(Base):
    def test_merge_does_what_merge_apps_did_and_audits_in_the_same_transaction(self):
        original = load_original()
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        expected_before = {"keep_id": 1, "remove_id": 2,
                           "keep": original.safe_summary(original.load_apps(conn)[0], original.load_activities(conn, 1)),
                           "remove": original.safe_summary(original.load_apps(conn)[1], original.load_activities(conn, 2))}
        conn.close()
        out = self.merge([m(1, 2)])
        self.assertEqual(out, {"results": [{"keep_id": 1, "remove_id": 2, "status": "applied"}], "applied": 1,
                               "already_applied": 0, "held": 0})
        d = dump(self.db)
        self.assertNotIn(2, [a["id"] for a in d["job_applications"]])
        self.assertEqual({a["application_id"] for a in d["career_activities"] if a["source_message_id"] in ("m1", "m2")},
                         {1})
        self.assertEqual([e["entity_id"] for e in d["career_events"] if e["entity_type"] == "job_application"][:2], [1, 1])
        self.assertEqual(next(a for a in d["job_applications"] if a["id"] == 1)["stage"], "screening")
        [audit] = d["os_audit_log"]
        self.assertEqual((audit["app"], audit["action"], audit["entity_type"], audit["entity_id"], audit["actor"],
                          audit["reversible"]), ("career", "entity_merge", "job_application", "1", "python", 1))
        self.assertEqual(app.json.loads(audit["before_json"]), expected_before)
        self.assertEqual(app.json.loads(audit["after_json"]), {"kept_application_id": 1, "removed_application_id": 2})
        meta = app.json.loads(audit["metadata_json"])
        self.assertEqual({k: meta[k] for k in ("resolver", "merge_source")},
                         {"resolver": "entity_resolver", "merge_source": "python"})
        self.assertEqual(set(meta), {"resolver", "merge_source", "verified", "reversal"})
        self.assertEqual(meta["reversal"]["removed_row"]["id"], 2)

    def test_company_events_with_the_same_id_are_not_repointed(self):
        self.merge([m(3, 4)])
        events = dump(self.db)["career_events"]
        self.assertEqual([(e["entity_type"], e["entity_id"]) for e in events][2:], [("job_application", 3), ("company", 4)])


class AtomicityAndRecovery(Base):
    def test_a_conflict_anywhere_refuses_the_whole_pass(self):
        before = dump(self.db)
        status, detail = self.code(lambda: self.merge([m(1, 2), m(3, 99, confidence=0.97, source="lilith")]))
        self.assertEqual(status, 409)
        self.assertIn("CAREER_RESOLVER_CONFLICT", detail)
        self.assertEqual(dump(self.db), before)

    def test_store_failure_mid_pass_rolls_back_everything(self):
        before = dump(self.db)
        real, calls = app._resolver_apply_merge, []

        def flaky(conn, merge, guard=None):
            calls.append(merge)
            if len(calls) == 2:
                raise sqlite3.OperationalError("TEST_ONLY disk I/O error")
            return real(conn, merge, guard)

        with mock.patch.object(app, "_resolver_apply_merge", flaky):
            self.assertEqual(self.code(lambda: self.merge([m(1, 2), m(3, 4)])),
                             (503, "CAREER_RESOLVER_STORE_UNAVAILABLE"))
        self.assertEqual(dump(self.db), before)
        self.merge([m(1, 2), m(3, 4)])  # the retry applies the whole pass
        self.assertEqual(len(dump(self.db)["os_audit_log"]), 2)

    def test_locked_store_is_unavailable_and_unchanged(self):
        before = dump(self.db)
        locker = sqlite3.connect(self.db, isolation_level=None)
        locker.execute("BEGIN IMMEDIATE")
        try:
            with mock.patch.object(app, "_career_conn",
                                   lambda: sqlite3.connect(app.DB, timeout=0.1, isolation_level=None)):
                self.assertEqual(self.code(lambda: self.merge([m(1, 2)])), (503, "CAREER_RESOLVER_STORE_UNAVAILABLE"))
        finally:
            locker.execute("ROLLBACK")
            locker.close()
        self.assertEqual(dump(self.db), before)

    def test_replay_is_reported_as_already_applied_and_not_repeated(self):
        self.merge([m(1, 2), m(3, 4)])
        after = dump(self.db)
        out = self.merge([m(1, 2), m(3, 4)])
        self.assertEqual((out["applied"], out["already_applied"]), (0, 2))
        self.assertEqual(dump(self.db), after)

    def test_a_used_record_in_a_different_merge_is_a_conflict(self):
        self.merge([m(1, 2)])
        after = dump(self.db)
        self.assertEqual(self.code(lambda: self.merge([m(5, 2, confidence=0.97)]))[0], 409)  # 2 is gone, not by 2->5
        self.assertEqual(self.code(lambda: self.merge([m(2, 5, confidence=0.97)]))[0], 409)
        self.assertEqual(dump(self.db), after)


class Concurrency(Base):
    def test_concurrent_identical_passes_apply_once(self):
        results, errors = [], []

        def worker():
            try:
                results.append(self.merge([m(1, 2), m(3, 4)]))
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(sum(r["applied"] for r in results), 2)
        self.assertEqual(sum(r["already_applied"] for r in results), 14)
        self.assertEqual(len(dump(self.db)["os_audit_log"]), 2)

    def test_concurrent_ingestion_never_leaves_an_activity_on_a_removed_application(self):
        for _ in range(5):
            self.setUp_fresh()
            barrier = threading.Barrier(2)
            errors = []
            bound = with_revisions([m(3, 4)])

            def ingest():
                barrier.wait()
                try:
                    app.career_intake({"items": [item("m-race", company="Synthetic Org B", role="position")]},
                                      x_lilith_os_career_intake=INTAKE_TOKEN)
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)

            def resolve():
                barrier.wait()
                try:
                    app.career_resolver_merge({"merges": bound}, x_lilith_os_career_resolver=TOKEN)
                except HTTPException as exc:
                    if not (exc.status_code == 409 and "changed since the snapshot" in exc.detail):
                        errors.append(exc)  # pragma: no cover
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)

            threads = [threading.Thread(target=ingest), threading.Thread(target=resolve)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            d = dump(self.db)
            live = {a["id"] for a in d["job_applications"]}
            self.assertTrue(all(a["application_id"] in live for a in d["career_activities"]))
            self.assertTrue(all(e["entity_id"] in live for e in d["career_events"] if e["entity_type"] == "job_application"))
            self.assertIn("m-race", [a["source_message_id"] for a in d["career_activities"]])

    def setUp_fresh(self):
        self.db.unlink()
        fresh = new_db()
        fresh.replace(self.db)
        seed(self.db)


class ResolverThroughTheApi(Base):
    """The API resolver against the preserved entity_resolver.py, on identical synthetic databases."""

    def client(self, fail=None):
        return client_mod.CareerResolverClient(TOKEN, post=lambda u, b, h: handler_post(u, b, h, fail))

    def run_original(self, db, apply, model=fake_model):
        original = load_original()
        out = io.StringIO()
        with mock.patch.object(original, "DB", db), mock.patch.object(original, "lilith_resolve", model), \
                mock.patch.object(sys, "argv", ["entity_resolver.py"] + (["--apply"] if apply else [])), \
                contextlib.redirect_stdout(out):
            original.main()
        return out.getvalue().splitlines()

    def run_api(self, apply, fail=None):
        res = load_original()
        lines = []

        class NoDatabase:
            def __getattr__(self, name):
                raise AssertionError(f"the API resolver touched sqlite3.{name}")

        with mock.patch.object(res, "lilith_resolve", fake_model), mock.patch.object(res, "sqlite3", NoDatabase()):
            entity_resolver_api.run(res, self.client(fail), apply, out=lines.append)
        return lines

    @staticmethod
    def expected_lines(original_lines, applied):
        """The preserved resolver's decision lines, with model-derived merges as reviewable proposals."""
        out = [x.replace("PROPOSE", "REVIEW", 1) if x.startswith("PROPOSE") and "source=lilith" in x else x
               for x in original_lines[:-1]]
        summary = original_lines[-1].rsplit(" applied=", 1)[0]
        return out + [f"{summary} applied={applied} mode=APPLY"]

    def test_parity_with_the_preserved_resolver_over_two_passes(self):
        reference = new_db()
        self.addCleanup(lambda: reference.exists() and reference.unlink())
        seed(reference)

        def deterministic_only(a, aa, b, bb):   # the preserved resolver with its model merges set aside
            answer = fake_model(a, aa, b, bb)
            return {**answer, "confidence": min(answer["confidence"], 0.90)}

        for n in range(2):  # the second pass must converge identically too
            scratch = new_db_seeded(self)
            scratch.write_bytes(reference.read_bytes())
            decided = self.run_original(scratch, apply=False)     # same state, the preserved resolver's decisions
            self.run_original(reference, apply=True, model=deterministic_only)
            got = self.run_api(apply=True)
            self.assertEqual(got, self.expected_lines(decided, applied=2 if n == 0 else 0))
            self.assertEqual(original_view(dump(self.db)), dump(reference))
        first = self.run_original(new_db_seeded(self), apply=False)
        self.assertIn("PROPOSE 8 -> 9 source=lilith confidence=0.97 reason=TEST_ONLY same platform subject", first)
        self.assertIn("REVIEW 5 -> 6 source=lilith confidence=0.90 reason=TEST_ONLY probably the same", first)
        api = self.run_api(apply=False)
        self.assertIn("REVIEW 8 -> 9 source=lilith confidence=0.97 reason=TEST_ONLY same platform subject", api)
        self.assertEqual([r["id"] for r in dump(self.db)["job_applications"]], [1, 3, 5, 6, 7, 8, 9])

    def test_dry_run_matches_and_writes_nothing(self):
        reference = new_db_seeded(self)
        before = digest(self.db)
        expected = self.expected_lines(self.run_original(reference, apply=False), applied=0)
        expected[-1] = expected[-1].replace("mode=APPLY", "mode=DRY_RUN")
        self.assertEqual(self.run_api(apply=False), expected)
        self.assertEqual(digest(self.db), before)

    def test_held_merges_are_reported_and_change_nothing(self):
        add_world_belief(self.db, 3, "OBSERVED")
        lines = self.run_api(apply=True)
        self.assertIn("HELD 4 -> 3 reason=application 3 has World Model beliefs; identity supersession is not "
                      "available yet, so a merge would orphan them", lines)
        self.assertEqual([r["id"] for r in dump(self.db)["job_applications"]], [1, 3, 4, 5, 6, 7, 8, 9])

    def test_api_failure_applies_nothing_and_exits_non_zero(self):
        before = dump(self.db)
        failing = self.client(fail=lambda path: path == "/career/resolver/merge")
        res = load_original()
        out = io.StringIO()
        with mock.patch.object(entity_resolver_api, "load_resolver", lambda: res), \
                mock.patch.object(res, "lilith_resolve", fake_model), \
                mock.patch.object(entity_resolver_api, "CareerResolverClient", lambda: failing), \
                contextlib.redirect_stdout(out):
            self.assertEqual(entity_resolver_api.main(["--apply"]), 1)
        self.assertIn("ENTITY RESOLVER FAILED nothing applied", out.getvalue())
        self.assertEqual(dump(self.db), before)
        self.run_api(apply=True)  # the next pass decides again and applies
        self.assertEqual(len(dump(self.db)["os_audit_log"]), 2)

    def test_credential_comes_from_the_credential_directory_or_dev_variable(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "career_resolver_token").write_text(TOKEN + "\n", encoding="utf-8")
            self.assertEqual(client_mod.load_token({career_intake_client.CRED_DIR_VAR: d}), TOKEN)
        self.assertEqual(client_mod.load_token({"LILITH_CAREER_RESOLVER_TOKEN": TOKEN}), TOKEN)
        with self.assertRaises(client_mod.ResolverError):
            client_mod.load_token({})


def original_view(d):
    """The tables as the preserved resolver writes them: its own metadata keys only (the API adds the recomputed
    evidence and the reversal record to the same audit row)."""
    for row in d["os_audit_log"]:
        if row["action"] == "entity_merge":
            meta = json.loads(row["metadata_json"])
            row["metadata_json"] = json.dumps({k: meta[k] for k in ("resolver", "merge_source")}, ensure_ascii=False)
    return d


def raw(path, table):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
    finally:
        conn.close()


def add_app(path, app_id, company_id, role, stage, account, recruiter_id, title, thread):
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO job_applications(id, company_id, role_title, stage, source, source_account, confidence,"
                 " recruiter_id) VALUES (?, ?, ?, ?, 'gmail', ?, 0.6, ?)",
                 (app_id, company_id, role, stage, account, recruiter_id))
    conn.execute("INSERT INTO career_activities(application_id, activity_type, title, details, source, source_message_id,"
                 " source_thread_id, confidence) VALUES (?, ?, ?, 'TEST_ONLY', 'gmail', ?, ?, 0.6)",
                 (app_id, stage, title, f"m{app_id}", thread))
    conn.commit()
    conn.close()


def add_world_belief(path, app_id, state):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE IF NOT EXISTS world_belief (key TEXT PRIMARY KEY, entity_type TEXT, entity_id TEXT,"
                 " epistemic_state TEXT)")
    conn.execute("INSERT OR REPLACE INTO world_belief VALUES (?, 'career.application', ?, ?)",
                 (f"b-{app_id}", str(app_id), state))
    conn.commit()
    conn.close()


def new_db_seeded(test):
    path = new_db()
    test.addCleanup(lambda: path.exists() and path.unlink())
    seed(path)
    return path


class TrustBoundary(Base):
    """The API decides; the caller's claim never authorizes a merge."""

    def refused(self, merges):
        before = dump(self.db)
        status, detail = self.code(lambda: self.merge(merges))
        self.assertEqual(dump(self.db), before)
        return status, detail

    def test_unrelated_applications_cannot_be_merged_whatever_confidence_is_claimed(self):
        status, detail = self.refused([m(6, 7, confidence=1.0)])  # score 1
        self.assertEqual(status, 403)
        self.assertIn("recomputed evidence too weak", detail)
        status, detail = self.refused([m(6, 7, confidence=1.0, source="lilith")])
        self.assertEqual(status, 403)
        self.assertIn("model-derived matches are reviewable proposals", detail)

    def test_two_unambiguous_records_are_refused(self):
        status, detail = self.refused([m(1, 3, confidence=1.0)])
        self.assertEqual(status, 403)
        self.assertIn("neither record is ambiguous", detail)

    def test_model_confidence_never_authorizes_a_merge(self):
        for confidence in (0.95, 0.99, 1.0):
            status, detail = self.refused([m(9, 8, confidence=confidence, source="lilith")])  # medium evidence
            self.assertEqual(status, 403)
            self.assertIn("model-derived", detail)
        status, detail = self.refused([m(9, 8, confidence=1.0)])   # the same pair claimed as deterministic
        self.assertEqual(status, 403)
        self.assertIn("recomputed evidence too weak (score 3", detail)
        status, _ = self.refused([m(1, 2), m(9, 8, source="lilith")])   # nothing of the pass applies
        self.assertEqual(status, 403)

    def test_the_keeper_rule_is_enforced(self):
        status, detail = self.refused([m(2, 1)])
        self.assertEqual(status, 403)
        self.assertIn("keeper rule", detail)

    def test_a_merge_is_bound_to_the_revisions_it_was_decided_on(self):
        bound = with_revisions([m(3, 4)])
        app.career_intake({"items": [item("m-late", company="Synthetic Org B", role="position")]},
                          x_lilith_os_career_intake=INTAKE_TOKEN)   # app 4 gains an activity after the snapshot
        before = dump(self.db)
        status, detail = self.code(lambda: app.career_resolver_merge({"merges": bound},
                                                                     x_lilith_os_career_resolver=TOKEN))
        self.assertEqual((status, "changed since the snapshot" in detail), (409, True))
        self.assertEqual(dump(self.db), before)
        bad = [{**bound[0], "keep_revision": "f" * 64}]
        self.assertEqual(self.code(lambda: app.career_resolver_merge({"merges": bad},
                                                                     x_lilith_os_career_resolver=TOKEN))[0], 409)
        missing = [{k: v for k, v in bound[0].items() if k != "remove_revision"}]
        self.assertEqual(self.code(lambda: app.career_resolver_merge({"merges": missing},
                                                                     x_lilith_os_career_resolver=TOKEN))[0], 400)

    def ledger(self, entries, key=b"k" * 40):
        d = tempfile.mkdtemp(prefix="erasure-")
        self.addCleanup(lambda: [os.remove(os.path.join(d, f)) for f in os.listdir(d)] and os.rmdir(d))
        kp, lp = os.path.join(d, "key"), os.path.join(d, "ledger.jsonl")
        Path(kp).write_bytes(key)
        Path(lp).write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
        os.environ.update(LILITH_WORLD_ERASURE_LEDGER=lp, LILITH_WORLD_ERASURE_KEY=kp)
        return key

    @staticmethod
    def tomb(key, app_id):
        return hmac.new(key, f"career.application|{app_id}".encode(), hashlib.sha256).hexdigest()

    def held(self, merges):
        before = dump(self.db)
        out = self.merge(merges)
        self.assertEqual(dump(self.db), before)
        self.assertEqual((out["applied"], out["held"]), (0, len(merges)))
        return [r["reason"] for r in out["results"]]

    def test_forget_tombstoned_applications_cannot_be_merged(self):
        key = b"k" * 40
        self.ledger([{"erasure_id": "e1", "state": "COMPLETE", "through_event_id": 0,
                      "tombstones": [self.tomb(key, 4)]}], key)
        [reason] = self.held([m(3, 4)])
        self.assertIn("erased by FORGET", reason)

    def test_an_unreadable_or_in_progress_erasure_ledger_refuses_every_merge(self):
        self.ledger([{"erasure_id": "e2", "state": "PENDING", "through_event_id": 0, "tombstones": []}])
        self.assertEqual(self.refused([m(1, 2)]), (503, "CAREER_RESOLVER_ERASURE_LEDGER_UNREADABLE"))
        os.environ["LILITH_WORLD_ERASURE_KEY"] = os.path.join(tempfile.gettempdir(), "no-such-key-TEST_ONLY")
        self.assertEqual(self.refused([m(1, 2)]), (503, "CAREER_RESOLVER_ERASURE_LEDGER_UNREADABLE"))

    def test_owner_asserted_or_verified_applications_cannot_be_merged(self):
        for state in ("USER_ASSERTED", "VERIFIED"):
            add_world_belief(self.db, 4, state)
            [reason] = self.held([m(3, 4)])
            self.assertIn("owner-asserted or verified", reason)

    def test_an_unconfigured_erasure_ledger_holds_every_merge(self):
        for name in ("LILITH_WORLD_ERASURE_KEY", "LILITH_WORLD_ERASURE_LEDGER"):
            os.environ.pop(name)
        [reason] = self.held([m(1, 2)])
        self.assertIn("erasure ledger is not configured", reason)

    def test_no_merge_orphans_world_model_beliefs(self):
        for app_id in (3, 4):
            add_world_belief(self.db, app_id, "OBSERVED")
            [reason] = self.held([m(3, 4)])
            self.assertIn(f"application {app_id} has World Model beliefs", reason)
            conn = sqlite3.connect(self.db)
            conn.execute("DELETE FROM world_belief")
            conn.commit()
            conn.close()
        add_world_belief(self.db, 7, "INFERRED")           # beliefs about other applications do not hold a merge
        self.assertEqual(self.merge([m(3, 4)])["applied"], 1)

    def test_competing_candidates_hold_the_merge(self):
        add_app(self.db, 10, None, "Unknown Role", "screening", "primary", None,
                "TEST_ONLY interview scheduling", "tA")   # a second strong match for ambiguous application 2
        [reason] = self.held([m(1, 2)])
        self.assertIn("application 2 has a competing candidate (10)", reason)

    def test_thread_evidence_across_accounts_is_not_enough(self):
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE job_applications SET source_account = 'secondary' WHERE id = 2")
        conn.commit()
        conn.close()
        [reason] = self.held([m(1, 2)])
        self.assertIn("independent evidence too weak", reason)

    def test_a_shared_recruiter_does_not_carry_a_merge(self):
        add_app(self.db, 11, None, "TEST_ONLY Cloud Engineer", "applied", "primary", 1,
                "TEST_ONLY Cloud Engineer next steps", "tZ")   # same recruiter and role, no thread, no company
        score, reasons = self.score(1, 11)
        self.assertGreaterEqual(score, 8)
        self.assertIn("same_recruiter", reasons)
        [reason] = self.held([m(1, 11)])
        self.assertIn("without recruiter or cross-account signals", reason)

    def test_different_companies_hold_the_merge(self):
        add_app(self.db, 12, 3, "position", "screening", "primary", None, "TEST_ONLY Cloud Engineer offer details", "tA")
        self.assertGreaterEqual(self.score(1, 12)[0], 8)
        [reason] = self.held([m(1, 12)])
        self.assertIn("different companies", reason)

    def test_conflicting_roles_hold_the_merge(self):
        add_app(self.db, 13, None, "TEST_ONLY Data Developer", "screening", "primary", None,
                "TEST_ONLY Cloud Engineer application update", "tA")
        self.assertGreaterEqual(self.score(1, 13)[0], 8)
        [reason] = self.held([m(1, 13)])
        self.assertIn("conflicting roles", reason)

    def test_held_merges_do_not_block_the_rest_of_the_pass(self):
        add_app(self.db, 11, None, "TEST_ONLY Cloud Engineer", "applied", "primary", 1,
                "TEST_ONLY Cloud Engineer next steps", "tZ")
        out = self.merge([m(1, 11), m(3, 4)])
        self.assertEqual((out["applied"], out["held"]), (1, 1))
        live = [r["id"] for r in dump(self.db)["job_applications"]]
        self.assertIn(11, live)
        self.assertNotIn(4, live)

    def test_the_erasure_guard_is_rechecked_before_commit(self):
        key = b"k" * 40
        quiet = {"key": key, "through": 0, "tombstones": set()}
        erased = {"key": key, "through": 0, "tombstones": {self.tomb(key, 4)}}
        before = dump(self.db)
        with mock.patch.object(app, "_world_erasure_guard", side_effect=[quiet, erased]):
            status, detail = self.code(lambda: self.merge([m(1, 2), m(3, 4)]))
        self.assertEqual((status, detail), (409, "CAREER_RESOLVER_ERASURE_CHANGED"))
        self.assertEqual(dump(self.db), before)

    def score(self, a_id, b_id):
        conn = sqlite3.connect(self.db)
        try:
            apps = {x["id"]: x for x in app._resolver_applications(conn, (a_id, b_id))}
            return app._resolver_score(apps[a_id], app._resolver_activities(conn, a_id),
                                       apps[b_id], app._resolver_activities(conn, b_id))
        finally:
            conn.close()

    def test_the_recorded_evidence_is_the_apis_not_the_callers(self):
        self.merge([m(1, 2, confidence=0.99)])
        meta = json.loads(dump(self.db)["os_audit_log"][0]["metadata_json"])
        self.assertGreaterEqual(meta["verified"]["score"], 8)
        self.assertIn("same_thread", meta["verified"]["reasons"])
        self.assertEqual(meta["verified"]["claimed_confidence"], 0.99)

    def test_merges_never_rewrite_company_role_or_evidence(self):
        before = {r["id"]: r for r in dump(self.db)["job_applications"]}
        acts_before = {a["source_message_id"]: a for a in dump(self.db)["career_activities"]}
        self.merge([m(1, 2), m(3, 4)])
        after = {r["id"]: r for r in dump(self.db)["job_applications"]}
        for keep in (1, 3):
            for col in ("company_id", "role_title", "recruiter_id", "source", "source_account", "status"):
                self.assertEqual(after[keep][col], before[keep][col], col)
        acts_after = {a["source_message_id"]: a for a in dump(self.db)["career_activities"]}
        self.assertEqual(set(acts_after), set(acts_before))   # every activity (source evidence) kept
        for mid, a in acts_after.items():
            self.assertEqual({k: v for k, v in a.items() if k != "application_id"},
                             {k: v for k, v in acts_before[mid].items() if k != "application_id"})

    def test_the_apis_evidence_equals_the_preserved_resolvers(self):
        original = load_original()
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        apps = original.load_apps(conn)
        acts = {a["id"]: original.load_activities(conn, a["id"]) for a in apps}
        conn.close()
        rng = random.Random(7)
        roles = ["TEST_ONLY Cloud Engineer", "Cloud DevOps Engineer", "Azure DevOps Analyst", "DevOps", "position",
                 "Senior Security Engineer", "Security Analyst", "Site Reliability Engineer", "SRE", None, "",
                 "Unknown Role", "Data Developer", "Cloud Architect", "jr cloud engineer"]
        companies = [None, "", "Unknown", "Synthetic Org A"]
        stages = list(app._RESOLVER_STAGE_ORDER) + ["unknown_stage", None]
        variants = list(apps)
        for i in range(300):
            base = dict(rng.choice(apps))
            base.update(id=100 + i, role_title=rng.choice(roles), company=rng.choice(companies),
                        stage=rng.choice(stages), company_id=rng.choice([None, 1, 2]),
                        recruiter_email=rng.choice([None, "ra@a.example.test", "RA@a.example.test ", "x@x.test"]))
            acts[base["id"]] = rng.choice(list(acts.values()))
            variants.append(base)
        for _ in range(3000):
            a, b = rng.sample(variants, 2)
            aa, bb = acts[a["id"]], acts[b["id"]]
            self.assertEqual(app._resolver_score(a, aa, b, bb), original.deterministic_score(a, aa, b, bb))
            self.assertEqual(app._resolver_keeper(a, aa, b, bb), original.choose_keeper(a, aa, b, bb))
            self.assertEqual(app._resolver_ambiguous(a), original.is_ambiguous(a))
            self.assertEqual(app._resolver_role_compatible(a["role_title"], b["role_title"]),
                             original.role_compatible(a["role_title"], b["role_title"]))


class Reversal(Base):
    """The advertised reversibility is real: a merge can be undone exactly, and never resurrects erased data."""

    def reverse(self, audit_id):
        return app._resolver_reverse(audit_id)

    def sql(self, statement, args=()):
        conn = sqlite3.connect(self.db)
        conn.execute(statement, args)
        conn.commit()
        conn.close()

    def refuses(self, audit_id, exc=None, contains=""):
        after = dump(self.db)
        with self.assertRaises(exc or app._ResolverConflict) as caught:
            self.reverse(audit_id)
        self.assertIn(contains, str(caught.exception))
        self.assertEqual(dump(self.db), after)      # never overwrites newer information

    def merged(self):
        self.merge([m(1, 2)])
        [audit_id] = self.audit_ids()
        return audit_id

    def audit_ids(self):
        return [r["id"] for r in dump(self.db)["os_audit_log"] if r["action"] == "entity_merge"]

    def test_reversal_restores_every_row_exactly(self):
        tables = ("job_applications", "career_activities", "career_events", "companies", "people")
        before = {t: raw(self.db, t) for t in tables}
        self.merge([m(1, 2), m(3, 4)])
        self.assertNotEqual(raw(self.db, "job_applications"), before["job_applications"])
        for audit_id in reversed(self.audit_ids()):
            self.reverse(audit_id)
        for t in tables:
            self.assertEqual(raw(self.db, t), before[t], t)   # including timestamps and the removed rows' ids
        actions = [r["action"] for r in dump(self.db)["os_audit_log"]]
        self.assertEqual(actions, ["entity_merge", "entity_merge", "entity_merge_reversed", "entity_merge_reversed"])

    def test_a_reversal_happens_once_and_refuses_after_later_changes(self):
        self.merge([m(1, 2)])
        [audit_id] = self.audit_ids()
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE career_activities SET application_id = 5 WHERE source_message_id = 'm2'")  # moved on
        conn.commit()
        conn.close()
        after = dump(self.db)
        with self.assertRaises(app._ResolverConflict):
            self.reverse(audit_id)
        self.assertEqual(dump(self.db), after)
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE career_activities SET application_id = 1 WHERE source_message_id = 'm2'")
        conn.commit()
        conn.close()
        self.reverse(audit_id)
        with self.assertRaises(app._ResolverConflict):
            self.reverse(audit_id)

    def test_keeper_stage_changing_after_the_merge_refuses(self):
        audit_id = self.merged()
        self.sql("UPDATE job_applications SET stage = 'offer' WHERE id = 1")
        self.refuses(audit_id, contains="changed since the merge")

    def test_new_activity_after_the_merge_refuses(self):
        audit_id = self.merged()
        self.sql("INSERT INTO career_activities(application_id, activity_type, title, details, source,"
                 " source_message_id, source_thread_id, confidence) VALUES (1, 'interview', 'TEST_ONLY later',"
                 " 'TEST_ONLY', 'gmail', 'm-later', 'tA', 0.9)")
        self.refuses(audit_id, contains="changed since the merge")

    def test_editing_a_transferred_activity_refuses(self):
        audit_id = self.merged()
        self.sql("UPDATE career_activities SET title = 'TEST_ONLY edited' WHERE source_message_id = 'm2'")
        self.refuses(audit_id, contains="changed since the merge")

    def test_changing_a_transferred_event_refuses(self):
        audit_id = self.merged()
        self.sql("UPDATE career_events SET payload_json = '{\"TEST_ONLY\": 1}' WHERE id = 2")
        self.refuses(audit_id, contains="changed since the merge")

    def test_a_later_merge_involving_the_keeper_refuses(self):
        audit_id = self.merged()
        add_app(self.db, 10, None, "Unknown Role", "screening", "primary", None, "TEST_ONLY interview scheduling", "tA")
        self.assertEqual(self.merge([m(1, 10)])["applied"], 1)
        self.refuses(audit_id, contains="later merge")

    def test_owner_confirmation_or_verification_after_the_merge_refuses(self):
        audit_id = self.merged()
        for state in ("USER_ASSERTED", "VERIFIED"):
            add_world_belief(self.db, 1, state)
            self.refuses(audit_id, app._ResolverRefused, "owner-asserted or verified")

    def test_an_unconfigured_erasure_ledger_refuses_reversal(self):
        audit_id = self.merged()
        for name in ("LILITH_WORLD_ERASURE_KEY", "LILITH_WORLD_ERASURE_LEDGER"):
            os.environ.pop(name)
        self.refuses(audit_id, app._ResolverRefused, "erasure ledger is not configured")

    def test_concurrent_forget_and_reversal(self):
        audit_id = self.merged()
        key = b"k" * 40
        quiet = {"key": key, "through": 0, "tombstones": set()}
        erased = {"key": key, "through": 0, "tombstones": {TrustBoundary.tomb(key, 2)}}
        after = dump(self.db)
        with mock.patch.object(app, "_world_erasure_guard", side_effect=[quiet, erased]):   # FORGET completes mid-way
            with self.assertRaises(HTTPException) as caught:
                self.reverse(audit_id)
        self.assertEqual(caught.exception.detail, "CAREER_RESOLVER_ERASURE_CHANGED")
        self.assertEqual(dump(self.db), after)
        TrustBoundary.ledger(self, [{"erasure_id": "e4", "state": "PENDING", "through_event_id": 0, "tombstones": []}])
        with self.assertRaises(HTTPException) as caught:                                    # FORGET in progress
            self.reverse(audit_id)
        self.assertEqual(caught.exception.detail, "CAREER_RESOLVER_ERASURE_LEDGER_UNREADABLE")
        self.assertEqual(dump(self.db), after)

    def test_a_reversal_never_restores_an_application_erased_by_forget(self):
        self.merge([m(3, 4)])
        [audit_id] = self.audit_ids()
        key = TrustBoundary.ledger(self, [{"erasure_id": "e3", "state": "COMPLETE", "through_event_id": 0,
                                            "tombstones": [TrustBoundary.tomb(b"k" * 40, 4)]}])
        self.assertEqual(key, b"k" * 40)
        after = dump(self.db)
        with self.assertRaises(app._ResolverRefused):
            self.reverse(audit_id)
        self.assertEqual(dump(self.db), after)


class NoDirectDatabaseAccess(unittest.TestCase):
    def test_resolver_client_and_watcher_open_no_database(self):
        for name in ("entity_resolver_api.py", "career_resolver_client.py", "career_watcher_api.py"):
            text = (CAREER / name).read_text(encoding="utf-8")
            self.assertNotIn("sqlite3", text, name)
            self.assertNotIn("lilith.db", text, name)

    def test_watcher_runs_the_api_resolver(self):
        self.assertEqual(career_watcher_api.RESOLVER.name, "entity_resolver_api.py")
        self.assertEqual(career_watcher_api.RESOLVER.parent, CAREER)

    def test_watcher_never_applies_merges_automatically(self):
        # Automatic merging stays off until World Model identity supersession exists (Phase B/C).
        text = (CAREER / "career_watcher_api.py").read_text(encoding="utf-8")
        self.assertIn("run([RESOLVER])", text)
        self.assertNotIn("--apply", text)


if __name__ == "__main__":
    unittest.main()
