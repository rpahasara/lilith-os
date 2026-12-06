# -*- coding: utf-8 -*-
"""Career resolver (Phase A2b): the entity resolver's narrowly scoped read and merge path. TEST_ONLY; synthetic data.

Covers authentication (own credential only: not the career-intake token, not the general write token, no loopback
trust), the closed read-only snapshot, validation before any write, merge semantics and audit rows, whole-pass
atomicity, idempotent replay, concurrent merges and concurrent ingestion, failure recovery, and parity with the
resolver it replaces: the preserved entity_resolver.py is executed against one database and the API resolver against
another, and every table and output line must match. Handlers are called directly, because CI has no httpx.
"""
import contextlib
import hashlib
import importlib.util
import io
import os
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
MODEL = {(3, 4): {"decision": "merge", "confidence": 0.97, "reason": "TEST_ONLY same org and subject"},
         (5, 6): {"decision": "merge", "confidence": 0.90, "reason": "TEST_ONLY probably the same"}}


def fake_model(a, _aa, b, _bb):
    return dict(MODEL[tuple(sorted((a["id"], b["id"])))])


def seed(path):
    """Seven synthetic applications: one strong deterministic duplicate (2 -> 1), one model merge at 0.97 (4 -> 3),
    one review-only model proposal at 0.90 (5/6), and one ambiguous record with no candidate (7)."""
    conn = sqlite3.connect(path)
    conn.executescript("""
    INSERT INTO companies(id, name, domain) VALUES (1, 'Synthetic Org A', 'a.example.test'),
      (2, 'Synthetic Org B', 'b.example.test'), (3, 'Synthetic Org C', 'c.example.test');
    INSERT INTO people(id, name, email, company_id) VALUES (1, 'Synthetic Recruiter A', 'ra@a.example.test', 1),
      (2, 'Synthetic Recruiter B', 'rb@b.example.test', 2);
    INSERT INTO job_applications(id, company_id, role_title, stage, source, source_account, confidence, recruiter_id)
    VALUES (1, 1, 'TEST_ONLY Cloud Engineer', 'applied', 'gmail', 'primary', 0.9, 1),
      (2, NULL, 'Unknown Role', 'interview', 'gmail', 'primary', 0.8, 1),
      (3, 2, 'TEST_ONLY Security Analyst', 'screening', 'gmail', 'secondary', 0.9, 2),
      (4, 2, 'position', 'applied', 'gmail', 'secondary', 0.7, NULL),
      (5, NULL, 'Unknown Role', 'applied', 'gmail', 'primary', 0.6, NULL),
      (6, 3, 'TEST_ONLY Data Engineer', 'discovered', 'gmail', 'primary', 0.6, NULL),
      (7, NULL, 'opportunity', 'closed', 'gmail', 'primary', 0.5, NULL);
    INSERT INTO career_activities(application_id, activity_type, title, details, source, source_message_id,
      source_thread_id, confidence) VALUES
      (1, 'applied', 'TEST_ONLY Cloud Engineer application received', 'TEST_ONLY', 'gmail', 'm1', 'tA', 0.9),
      (2, 'interview', 'TEST_ONLY interview scheduling', 'TEST_ONLY', 'gmail', 'm2', 'tA', 0.8),
      (3, 'screening', 'TEST_ONLY Security screening call', 'TEST_ONLY', 'gmail', 'm3', 'tB', 0.9),
      (4, 'applied', 'Synthetic Security update', 'TEST_ONLY', 'gmail', 'm4', 'tC', 0.7),
      (5, 'applied', 'TEST_ONLY pipeline note', 'TEST_ONLY', 'gmail', 'm5', 'tD', 0.6),
      (6, 'discovered', 'TEST_ONLY pipeline listing', 'TEST_ONLY', 'gmail', 'm6', 'tE', 0.6),
      (7, 'closed', 'TEST_ONLY zebra quartz', 'TEST_ONLY', 'gmail', 'm7', 'tF', 0.5);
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

    def merge(self, merges, cred=TOKEN):
        return app.career_resolver_merge({"merges": merges}, x_lilith_os_career_resolver=cred)

    def code(self, fn):
        with self.assertRaises(HTTPException) as caught:
            fn()
        return caught.exception.status_code, caught.exception.detail


def m(keep, remove, confidence=0.99, source="python", reason="TEST_ONLY same_thread"):
    return {"keep_id": keep, "remove_id": remove, "source": source, "confidence": confidence, "reason": reason}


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
        self.assertEqual(set(out), {"applications", "activities"})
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
                               "already_applied": 0})
        d = dump(self.db)
        self.assertNotIn(2, [a["id"] for a in d["job_applications"]])
        self.assertEqual({a["application_id"] for a in d["career_activities"] if a["source_message_id"] in ("m1", "m2")},
                         {1})
        self.assertEqual([e["entity_id"] for e in d["career_events"] if e["entity_type"] == "job_application"][:2], [1, 1])
        self.assertEqual(next(a for a in d["job_applications"] if a["id"] == 1)["stage"], "interview")
        [audit] = d["os_audit_log"]
        self.assertEqual((audit["app"], audit["action"], audit["entity_type"], audit["entity_id"], audit["actor"],
                          audit["reversible"]), ("career", "entity_merge", "job_application", "1", "python", 1))
        self.assertEqual(app.json.loads(audit["before_json"]), expected_before)
        self.assertEqual(app.json.loads(audit["after_json"]), {"kept_application_id": 1, "removed_application_id": 2})
        self.assertEqual(app.json.loads(audit["metadata_json"]), {"resolver": "entity_resolver", "merge_source": "python"})

    def test_company_events_with_the_same_id_are_not_repointed(self):
        self.merge([m(3, 4, confidence=0.97, source="lilith")])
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

        def flaky(conn, merge):
            calls.append(merge)
            if len(calls) == 2:
                raise sqlite3.OperationalError("TEST_ONLY disk I/O error")
            return real(conn, merge)

        with mock.patch.object(app, "_resolver_apply_merge", flaky):
            self.assertEqual(self.code(lambda: self.merge([m(1, 2), m(3, 4, confidence=0.97)])),
                             (503, "CAREER_RESOLVER_STORE_UNAVAILABLE"))
        self.assertEqual(dump(self.db), before)
        self.merge([m(1, 2), m(3, 4, confidence=0.97)])  # the retry applies the whole pass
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
        self.merge([m(1, 2), m(3, 4, confidence=0.97, source="lilith")])
        after = dump(self.db)
        out = self.merge([m(1, 2), m(3, 4, confidence=0.97, source="lilith")])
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
                results.append(self.merge([m(1, 2), m(3, 4, confidence=0.97, source="lilith")]))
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
                    self.merge([m(3, 4, confidence=0.97, source="lilith")])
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

    def run_original(self, db, apply):
        original = load_original()
        out = io.StringIO()
        with mock.patch.object(original, "DB", db), mock.patch.object(original, "lilith_resolve", fake_model), \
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

    def test_parity_with_the_preserved_resolver_over_two_passes(self):
        reference = new_db()
        self.addCleanup(lambda: reference.exists() and reference.unlink())
        seed(reference)
        for _ in range(2):  # the second pass must converge identically too
            expected = self.run_original(reference, apply=True)
            got = self.run_api(apply=True)
            self.assertEqual(got, expected)
            self.assertEqual(dump(self.db), dump(reference))
        first = self.run_original(new_db_seeded(self), apply=True)
        self.assertEqual(first[-1], "ENTITY RESOLVER OK ambiguous=4 proposals=3 python=1 lilith=2 model_calls=2 "
                                    "applied=2 mode=APPLY")
        self.assertIn("REVIEW 5 -> 6 source=lilith confidence=0.90 reason=TEST_ONLY probably the same", first)

    def test_dry_run_matches_and_writes_nothing(self):
        reference = new_db_seeded(self)
        before = digest(self.db)
        self.assertEqual(self.run_api(apply=False), self.run_original(reference, apply=False))
        self.assertEqual(digest(self.db), before)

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
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "career_resolver_token").write_text(TOKEN + "\n", encoding="utf-8")
            self.assertEqual(client_mod.load_token({career_intake_client.CRED_DIR_VAR: d}), TOKEN)
        self.assertEqual(client_mod.load_token({"LILITH_CAREER_RESOLVER_TOKEN": TOKEN}), TOKEN)
        with self.assertRaises(client_mod.ResolverError):
            client_mod.load_token({})


def new_db_seeded(test):
    path = new_db()
    test.addCleanup(lambda: path.exists() and path.unlink())
    seed(path)
    return path


class NoDirectDatabaseAccess(unittest.TestCase):
    def test_resolver_client_and_watcher_open_no_database(self):
        for name in ("entity_resolver_api.py", "career_resolver_client.py", "career_watcher_api.py"):
            text = (CAREER / name).read_text(encoding="utf-8")
            self.assertNotIn("sqlite3", text, name)
            self.assertNotIn("lilith.db", text, name)

    def test_watcher_runs_the_api_resolver(self):
        self.assertEqual(career_watcher_api.RESOLVER.name, "entity_resolver_api.py")
        self.assertEqual(career_watcher_api.RESOLVER.parent, CAREER)


if __name__ == "__main__":
    unittest.main()
