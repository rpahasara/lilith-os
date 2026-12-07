# -*- coding: utf-8 -*-
"""Career intake (Phase A2): the career watcher's narrowly scoped write path. TEST_ONLY; synthetic data; throwaway DBs.

Covers authentication (own credential only, no loopback trust, no general write token), validation before any write,
idempotency on the message id, concurrent ingestion, whole-batch rollback, stage-change audit rows, the notified
route, and statement-for-statement parity with the extractor and watcher code it replaces (executed from the
preserved snapshot). Handlers are called directly, because CI has no httpx.
"""
import ast
import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app  # noqa: E402
from fastapi import HTTPException  # noqa: E402

REPO = Path(__file__).resolve().parents[3]
SNAPSHOT = REPO / "integrations" / "hermes" / "history" / "prod" / "hermes-home" / "lilith-os" / "apps" / "career"
TOKEN = "TEST_ONLY-career-intake-" + "c" * 32
WRITE_TOKEN = "TEST_ONLY-general-write-" + "w" * 32

# The production career schema (columns as deployed; career_activities gained source_thread_id after init_db.py).
SCHEMA = """
CREATE TABLE companies (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, domain TEXT,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(name));
CREATE TABLE people (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, email TEXT, company_id INTEGER, role TEXT,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(email));
CREATE TABLE job_applications (id INTEGER PRIMARY KEY AUTOINCREMENT, company_id INTEGER, role_title TEXT NOT NULL,
  stage TEXT NOT NULL DEFAULT 'discovered', source TEXT, source_account TEXT, confidence REAL NOT NULL DEFAULT 0.0,
  first_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, last_activity TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  recruiter_id INTEGER, status TEXT NOT NULL DEFAULT 'active', notes TEXT);
CREATE TABLE career_activities (id INTEGER PRIMARY KEY AUTOINCREMENT, application_id INTEGER NOT NULL,
  activity_type TEXT NOT NULL, title TEXT, details TEXT, source TEXT, source_message_id TEXT,
  occurred_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, confidence REAL NOT NULL DEFAULT 0.0, source_thread_id TEXT);
CREATE TABLE career_events (id INTEGER PRIMARY KEY AUTOINCREMENT, event_type TEXT NOT NULL, entity_type TEXT NOT NULL,
  entity_id INTEGER, source TEXT, confidence REAL NOT NULL DEFAULT 0.0, payload_json TEXT,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, processed INTEGER NOT NULL DEFAULT 0);
CREATE TABLE os_audit_log (id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  app TEXT NOT NULL, action TEXT NOT NULL, entity_type TEXT, entity_id TEXT, actor TEXT, confidence REAL, reason TEXT,
  before_json TEXT, after_json TEXT, reversible INTEGER NOT NULL DEFAULT 0, metadata_json TEXT);
"""
TABLES = ("companies", "people", "job_applications", "career_activities", "career_events", "os_audit_log")
TIME_COLUMNS = {"created_at", "updated_at", "first_seen", "last_activity", "occurred_at", "timestamp"}


def item(mid, stage="applied", company="Synthetic Org A", role="TEST_ONLY Engineer", email="talent@a.example.test",
         name="Synthetic Recruiter", source="python", confidence=0.9, thread=None, account="primary"):
    return {"message": {"account": account, "message_id": mid, "thread_id": thread or f"t-{mid}",
                        "subject": f"TEST_ONLY subject {mid}", "snippet": f"TEST_ONLY snippet {mid}"},
            "classification": {"company": company, "domain": "a.example.test" if company else None, "role": role,
                               "recruiter_name": None, "stage": stage, "confidence": confidence, "source": source},
            "counterparty": {"name": name, "email": email}}


def new_db():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.close()
    return Path(path)


def dump(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        out = {}
        for table in TABLES:
            rows = conn.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
            out[table] = [{k: r[k] for k in r.keys() if k not in TIME_COLUMNS} for r in rows]
        return out
    finally:
        conn.close()


class Base(unittest.TestCase):
    def setUp(self):
        self.db = new_db()
        self.addCleanup(lambda: self.db.exists() and self.db.unlink())
        patch_db = mock.patch.object(app, "DB", self.db)
        patch_db.start()
        self.addCleanup(patch_db.stop)
        patch_env = mock.patch.dict(os.environ)
        patch_env.start()
        self.addCleanup(patch_env.stop)
        os.environ["LILITH_OS_CAREER_INTAKE_TOKEN"] = TOKEN
        os.environ["LILITH_OS_WRITE_AUTH"] = "enforced"
        os.environ["LILITH_OS_WRITE_TOKEN"] = WRITE_TOKEN
        os.environ.pop("LILITH_OS_TRUST_LOOPBACK", None)

    def intake(self, items, cred=TOKEN):
        return app.career_intake({"items": items}, x_lilith_os_career_intake=cred)

    def code(self, fn):
        with self.assertRaises(HTTPException) as caught:
            fn()
        return caught.exception.status_code, caught.exception.detail


class Authentication(Base):
    CALLS = {
        "/career/intake": lambda c: app.career_intake({"items": [item("m-auth")]}, x_lilith_os_career_intake=c),
        "/career/intake/seen": lambda c: app.career_intake_seen({"message_ids": ["m-auth"]}, x_lilith_os_career_intake=c),
        "/career/intake/notified": lambda c: app.career_intake_notified({"audit_ids": [1]}, x_lilith_os_career_intake=c),
    }

    def test_every_career_route_is_covered_and_uses_only_its_own_credential(self):
        routes = {r.path for r in app.app.routes if getattr(r, "path", "").startswith("/career/intake")}
        self.assertEqual(routes, set(self.CALLS))
        for r in app.app.routes:
            if getattr(r, "path", "") in self.CALLS:
                headers = {p.alias for p in r.dependant.header_params}
                self.assertEqual(headers, {"x-lilith-os-career-intake"}, r.path)

    def test_unset_or_short_token_refuses_and_writes_nothing(self):
        for value in (None, "short"):
            if value is None:
                os.environ.pop("LILITH_OS_CAREER_INTAKE_TOKEN", None)
            else:
                os.environ["LILITH_OS_CAREER_INTAKE_TOKEN"] = value
            for path, call in self.CALLS.items():
                self.assertEqual(self.code(lambda: call(TOKEN)), (503, "CAREER_INTAKE_UNCONFIGURED"), path)
        self.assertEqual(dump(self.db)["career_activities"], [])

    def test_missing_wrong_or_general_write_token_is_refused(self):
        for cred in (None, "", "x" * 40, WRITE_TOKEN, TOKEN + "x", 12345):
            for path, call in self.CALLS.items():
                self.assertEqual(self.code(lambda: call(cred)), (401, "CAREER_INTAKE_NOT_AUTHENTICATED"), path)
        self.assertEqual(dump(self.db)["career_activities"], [])

    def test_loopback_trust_and_open_write_mode_do_not_apply(self):
        os.environ["LILITH_OS_TRUST_LOOPBACK"] = "1"
        os.environ["LILITH_OS_WRITE_AUTH"] = "open-acknowledged"
        token = app._request_peer.set("127.0.0.1")
        self.addCleanup(app._request_peer.reset, token)
        self.assertTrue(app._trusted_local_caller())
        for path, call in self.CALLS.items():
            self.assertEqual(self.code(lambda: call(None))[0], 401, path)
        self.assertEqual(dump(self.db)["career_activities"], [])

    def test_the_career_credential_opens_no_general_write_route(self):
        self.assertEqual(self.code(lambda: app.create_task({}, x_lilith_os_write=TOKEN))[0], 401)


class Validation(Base):
    def test_invalid_batches_are_refused_before_any_write(self):
        bad = [
            {"items": []}, {"items": "x"}, {}, None, {"items": [item(f"m{i}") for i in range(201)]},
            {"items": [item("m1"), item("m2", stage="hired")]},
            {"items": [item("m1"), item("m2", confidence=True)]},
            {"items": [item("m1"), item("m2", confidence=1.5)]},
            {"items": [item("m1"), item("m2", source="model")]},
            {"items": [item("m1"), item("")]},
            {"items": [item("m1"), {"message": {}, "classification": "x"}]},
            {"items": [item("m1"), item("m2", company="x" * 501)]},
        ]
        for payload in bad:
            status, _ = self.code(lambda: app.career_intake(payload, x_lilith_os_career_intake=TOKEN))
            self.assertEqual(status, 400, payload if not isinstance(payload, dict) else list(payload))
        self.assertTrue(all(not rows for rows in dump(self.db).values()))

    def test_seen_and_notified_validate_their_lists(self):
        for payload in ({"message_ids": "m"}, {"message_ids": [1]}, {"message_ids": ["m"] * 501}, {"message_ids": [""]}):
            self.assertEqual(self.code(lambda: app.career_intake_seen(payload, x_lilith_os_career_intake=TOKEN))[0], 400)
        for payload in ({"audit_ids": []}, {"audit_ids": [0]}, {"audit_ids": [True]}, {"audit_ids": ["1"]}):
            self.assertEqual(self.code(lambda: app.career_intake_notified(payload, x_lilith_os_career_intake=TOKEN))[0], 400)


class Semantics(Base):
    def test_new_application_records_activity_event_and_no_audit_for_unimportant_stage(self):
        out = self.intake([item("m1", stage="applied")])
        self.assertEqual((out["recorded"], out["duplicates"], out["stage_changes"]), (1, 0, []))
        d = dump(self.db)
        self.assertEqual([(a["stage"], a["role_title"], a["source"], a["status"]) for a in d["job_applications"]],
                         [("applied", "TEST_ONLY Engineer", "gmail", "active")])
        self.assertEqual(d["career_activities"][0]["source_message_id"], "m1")
        self.assertEqual(d["career_activities"][0]["source_thread_id"], "t-m1")
        self.assertEqual(json.loads(d["career_events"][0]["payload_json"])["classification_source"], "python")
        self.assertEqual(d["os_audit_log"], [])

    def test_stage_moves_forward_only_and_terminal_states_always_apply(self):
        self.intake([item("m1", stage="interview")])
        out = self.intake([item("m2", stage="screening")])  # backwards: recorded, stage unchanged
        self.assertEqual(out["stage_changes"], [])
        self.assertEqual(dump(self.db)["job_applications"][0]["stage"], "interview")
        out = self.intake([item("m3", stage="rejected", source="lilith", confidence=0.7)])
        change = out["stage_changes"][0]
        self.assertEqual((change["previous_stage"], change["new_stage"], change["company"]),
                         ("interview", "rejected", "Synthetic Org A"))
        audit = dump(self.db)["os_audit_log"]
        self.assertEqual(len(audit), 2)  # interview (new, important) and rejected
        self.assertEqual(audit[-1]["actor"], "lilith")
        self.assertEqual(audit[-1]["reason"], "Career stage changed from interview to rejected")
        self.assertEqual(json.loads(audit[-1]["metadata_json"])["notification_pending"], True)
        self.assertEqual(audit[0]["reason"], "Career stage changed from new to interview")

    def test_roleless_messages_are_not_collapsed_into_one_application(self):
        self.intake([item("m1", role=None), item("m2", role=None)])
        self.assertEqual([a["role_title"] for a in dump(self.db)["job_applications"]], ["Unknown Role", "Unknown Role"])

    def test_company_and_person_are_matched_case_insensitively(self):
        self.intake([item("m1", company="Synthetic Org A", email="Talent@A.example.test")])
        self.intake([item("m2", company="SYNTHETIC ORG A", email="talent@a.example.test", stage="screening")])
        d = dump(self.db)
        self.assertEqual((len(d["companies"]), len(d["people"]), len(d["job_applications"])), (1, 1, 1))


class Idempotency(Base):
    def test_replayed_batch_records_nothing_twice(self):
        batch = [item("m1", stage="interview"), item("m2", stage="offer")]
        first = self.intake(batch)
        before = dump(self.db)
        second = self.intake(batch)
        self.assertEqual((first["recorded"], second["recorded"], second["duplicates"]), (2, 0, 2))
        self.assertEqual(second["stage_changes"], [])
        self.assertEqual(dump(self.db), before)

    def test_duplicates_inside_one_batch_are_recorded_once(self):
        out = self.intake([item("m1"), item("m1", stage="interview")])
        self.assertEqual([r["status"] for r in out["results"]], ["created", "duplicate"])
        self.assertEqual(len(dump(self.db)["career_activities"]), 1)

    def test_seen_reports_only_recorded_ids(self):
        self.intake([item("m1")])
        out = app.career_intake_seen({"message_ids": ["m1", "m2", "m1"]}, x_lilith_os_career_intake=TOKEN)
        self.assertEqual(out, {"seen": ["m1"], "quarantined": []})       # quarantined ids are also "seen"

    def test_concurrent_identical_batches_record_each_message_once(self):
        batch = [item(f"m{i}", stage="interview", role=f"TEST_ONLY Role {i}") for i in range(5)]
        results, errors = [], []

        def post():
            try:
                results.append(self.intake(batch))
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(exc)
        threads = [threading.Thread(target=post) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(r["recorded"] for r in results), [0] * 7 + [5])
        d = dump(self.db)
        self.assertEqual(len(d["career_activities"]), 5)
        self.assertEqual(len(d["career_events"]), 5)
        self.assertEqual(len(d["os_audit_log"]), 5)
        self.assertEqual(len(d["job_applications"]), 5)

    def test_concurrent_disjoint_batches_all_land(self):
        def post(n):
            self.intake([item(f"w{n}-{i}", company=f"Synthetic Org {n}") for i in range(3)])
        threads = [threading.Thread(target=post, args=(n,)) for n in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        d = dump(self.db)
        self.assertEqual(len(d["career_activities"]), 18)
        self.assertEqual(len(d["companies"]), 6)


class FailureRecovery(Base):
    def test_a_store_failure_mid_batch_rolls_back_everything(self):
        self.intake([item("m0")])
        before = dump(self.db)
        real = app._career_audit_stage_change
        calls = {"n": 0}

        def flaky(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                raise sqlite3.OperationalError("TEST_ONLY injected failure")
            return real(*args, **kwargs)
        batch = [item("m1", stage="interview", role="R1"), item("m2", stage="interview", role="R2"),
                 item("m3", stage="interview", role="R3")]
        with mock.patch.object(app, "_career_audit_stage_change", flaky):
            self.assertEqual(self.code(lambda: self.intake(batch)), (503, "CAREER_INTAKE_STORE_UNAVAILABLE"))
        self.assertEqual(dump(self.db), before)
        retry = self.intake(batch)  # the watcher retries the same batch: everything lands exactly once
        self.assertEqual(retry["recorded"], 3)
        self.assertEqual(len(dump(self.db)["os_audit_log"]), 3)

    def test_an_unexpected_error_also_rolls_back(self):
        with mock.patch.object(app, "_career_save", side_effect=RuntimeError("TEST_ONLY")):
            with self.assertRaises(RuntimeError):
                self.intake([item("m1")])
        self.assertTrue(all(not rows for rows in dump(self.db).values()))

    def test_a_locked_database_refuses_cleanly(self):
        blocker = sqlite3.connect(self.db, isolation_level=None)
        blocker.execute("BEGIN EXCLUSIVE")
        try:
            with mock.patch.object(app, "_career_conn", lambda: sqlite3.connect(self.db, timeout=0.1, isolation_level=None)):
                self.assertEqual(self.code(lambda: self.intake([item("m1")]))[0], 503)
        finally:
            blocker.execute("ROLLBACK")
            blocker.close()
        self.assertEqual(self.intake([item("m1")])["recorded"], 1)


class Notified(Base):
    def test_marks_only_career_stage_change_rows(self):
        out = self.intake([item("m1", stage="interview")])
        audit_id = out["stage_changes"][0]["audit_id"]
        conn = sqlite3.connect(self.db)
        other = conn.execute("INSERT INTO os_audit_log(app, action, metadata_json) VALUES('tasks', 'update', '{}')").lastrowid
        conn.commit()
        conn.close()
        res = app.career_intake_notified({"audit_ids": [audit_id, other, 999]}, x_lilith_os_career_intake=TOKEN)
        self.assertEqual(res, {"updated": 1})
        rows = {r["id"]: json.loads(r["metadata_json"]) for r in dump(self.db)["os_audit_log"]}
        self.assertEqual((rows[audit_id]["notification_pending"], rows[audit_id]["notification_sent"]), (0, 1))
        self.assertEqual(rows[other], {})


def _snapshot_namespace(db_path):
    """The extractor's database functions and the watcher's audit, executed from the preserved snapshot source."""
    ns = {"json": json, "sqlite3": sqlite3, "Path": Path, "DB": Path(db_path), "re": __import__("re")}
    wanted = {"career_extractor_v2.py": {"VALID_STAGES", "IMPORTANT_STAGES", "STAGE_ORDER", "ensure_company",
                                         "ensure_person", "already_processed", "find_application", "create_application",
                                         "should_advance", "update_application", "add_activity", "add_event",
                                         "save_classification"},
              "career_watcher.py": {"parse_stage_changes", "application_summary", "audit_stage_changes"}}
    for name, names in wanted.items():
        tree = ast.parse((SNAPSHOT / name).read_text(encoding="utf-8"))
        nodes = [n for n in tree.body if (isinstance(n, ast.FunctionDef) and n.name in names) or (
            isinstance(n, ast.Assign) and any(getattr(t, "id", None) in names for t in n.targets))]
        found = {n.name if isinstance(n, ast.FunctionDef) else n.targets[0].id for n in nodes}
        assert found == names, (name, names - found)
        exec(compile(ast.Module(body=nodes, type_ignores=[]), name, "exec"), ns)  # noqa: S102 - repository source
    ns["DB"] = Path(db_path)
    return ns


class ParityWithTheWatcher(Base):
    SEQUENCE = [
        [item("p1", stage="applied"), item("p2", stage="recruiter_contact", company="Synthetic Org B",
                                           email="hr@b.example.test", role="TEST_ONLY Analyst")],
        [item("p3", stage="interview"), item("p4", stage="screening"), item("p5", role=None, company=None, email=None)],
        [item("p6", stage="offer", source="lilith", confidence=0.66), item("p3", stage="interview"),
         item("p7", stage="rejected", company="synthetic org b", email="HR@B.example.test", role="test_only analyst")],
        [item("p8", stage="closed", company="Synthetic Org C", email="talent@a.example.test", name="Other Name")],
    ]

    def run_snapshot(self, path):
        ns = _snapshot_namespace(path)
        for batch in self.SEQUENCE:
            conn = sqlite3.connect(path)
            out = io.StringIO()
            try:
                with contextlib.redirect_stdout(out):
                    for it in batch:
                        message = dict(it["message"])
                        if ns["already_processed"](conn, message["message_id"]):
                            continue
                        result = dict(it["classification"])
                        ns["counterparty"] = lambda _m, party=it["counterparty"]: dict(party)
                        ns["save_classification"](conn, message, result)
                conn.commit()
            finally:
                conn.close()
            ns["audit_stage_changes"](ns["parse_stage_changes"](out.getvalue()))

    def test_api_writes_match_the_extractor_and_watcher_exactly(self):
        legacy = new_db()
        self.addCleanup(lambda: legacy.exists() and legacy.unlink())
        self.run_snapshot(legacy)
        for batch in self.SEQUENCE:
            self.intake(batch)
        expected, actual = dump(legacy), dump(self.db)
        # The watcher printed confidence with two decimals and parsed it back; the API keeps the exact value.
        for row in expected["os_audit_log"] + actual["os_audit_log"]:
            row["confidence"] = round(row["confidence"], 2)
        self.assertEqual(actual, expected)
        self.assertGreaterEqual(len(expected["os_audit_log"]), 4)


if __name__ == "__main__":
    unittest.main()
