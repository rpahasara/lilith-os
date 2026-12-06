# -*- coding: utf-8 -*-
"""Learning reads (Phase A3): background learning consumers read through scoped API routes. TEST_ONLY; synthetic data.

Covers:
- the learning-read credential (its own routes only; no general read token, loopback trust or open read mode);
- the read-only closed projections;
- parity with the worker's database reader;
- the unchanged worker running end to end on the API source;
- the commitment-outcome reading on the new route.

Handlers and the read gate are called directly, because CI has no httpx.
"""
import asyncio
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import types
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
ROUTER = REPO / "deploy" / "prod" / "lilith_router"
DEV_LEARNING = REPO / "deploy" / "dev" / "learning"
for p in (HERE.parent, ROUTER, DEV_LEARNING, REPO / "scripts" / "cognitive_eval"):
    sys.path.insert(0, str(p))
import app  # noqa: E402
import commitment_outcomes  # noqa: E402
import learning  # noqa: E402  (the PROD router mirror's reader, unchanged)
import learning_api_source  # noqa: E402
import learning_store  # noqa: E402
import learning_worker  # noqa: E402
import learning_worker_api  # noqa: E402
from fastapi import HTTPException  # noqa: E402

TOKEN = "TEST_ONLY-learning-read-" + "l" * 32
READ_TOKEN = "TEST_ONLY-general-read-" + "r" * 32
WRITE_TOKEN = "TEST_ONLY-general-write-" + "w" * 32

CAREER_EVENTS = """
CREATE TABLE career_events (id INTEGER PRIMARY KEY AUTOINCREMENT, event_type TEXT NOT NULL, entity_type TEXT NOT NULL,
  entity_id INTEGER, source TEXT, confidence REAL NOT NULL DEFAULT 0.0, payload_json TEXT,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, processed INTEGER NOT NULL DEFAULT 0);
"""


def fill_events(path, count=30):
    conn = sqlite3.connect(path)
    conn.executescript(CAREER_EVENTS)
    stages = ("applied", "interview", "rejected", "offer")
    for i in range(1, count + 1):
        conn.execute("INSERT INTO career_events(id, event_type, entity_type, entity_id, source, confidence, payload_json,"
                     " created_at, processed) VALUES (?,?,?,?,?,?,?,?,0)",
                     (i, f"career.{stages[(i - 1) % 4]}", "job_application", 100 + i, "gmail", 0.9,
                      json.dumps({"private_note": "DO_NOT_COPY", "email": "private@example.test"}),
                      f"2026-09-09 12:00:{i % 60:02d}"))
    conn.commit()
    conn.close()


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def handler_get(url, headers):
    """The API source's transport, routed into the handler in-process."""
    parsed = urllib.parse.urlparse(url)
    q = {k: int(v[0]) for k, v in urllib.parse.parse_qs(parsed.query).items()}
    try:
        return 200, app.learning_career_events(after=q.get("after", 0), limit=q.get("limit", 10),
                                               x_lilith_os_learning_read=headers.get(learning_api_source.HEADER))
    except HTTPException as exc:
        return exc.status_code, {"detail": exc.detail}


class Cfg:
    memory_consolidation_enabled = True
    memory_consolidation_mode = "shadow"

    def __init__(self, trace):
        self._trace = trace

    def resolved_log_path(self):
        return self._trace


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="learning-reads-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.db = self.tmp / "core.db"
        patch_db = mock.patch.object(app, "DB", self.db)
        patch_db.start()
        self.addCleanup(patch_db.stop)
        patch_env = mock.patch.dict(os.environ)
        patch_env.start()
        self.addCleanup(patch_env.stop)
        os.environ.update(LILITH_OS_LEARNING_READ_TOKEN=TOKEN, LILITH_OS_READ_AUTH="enforced",
                          LILITH_OS_READ_TOKEN=READ_TOKEN, LILITH_OS_WRITE_AUTH="enforced",
                          LILITH_OS_WRITE_TOKEN=WRITE_TOKEN)
        os.environ.pop("LILITH_OS_TRUST_LOOPBACK", None)
        app._goal_schema_ready = False

    def status(self, fn):
        with self.assertRaises(HTTPException) as caught:
            fn()
        return caught.exception.status_code, caught.exception.detail


def gate(path, headers, peer="10.0.0.9"):
    """Run the HTTP read gate on a fake GET; returns (status, body) or 'PASSED' when it lets the request through."""
    request = types.SimpleNamespace(method="GET", url=types.SimpleNamespace(path=path),
                                    client=types.SimpleNamespace(host=peer), headers=headers)

    async def call_next(_request):
        return "PASSED"
    result = asyncio.run(app._owner_read_gate(request, call_next))
    return result if result == "PASSED" else (result.status_code, json.loads(result.body))


class Authentication(Base):
    CALLS = {"/learning/career-events": lambda c: app.learning_career_events(x_lilith_os_learning_read=c),
             "/learning/commitments": lambda c: app.learning_commitments(x_lilith_os_learning_read=c)}

    def test_the_learning_routes_are_exactly_these_and_ask_only_for_their_credential(self):
        routes = {r.path for r in app.app.routes if getattr(r, "path", "").startswith("/learning")}
        self.assertEqual(routes, set(self.CALLS))
        self.assertEqual(app._LEARNING_READS, frozenset(self.CALLS))
        for r in app.app.routes:
            if getattr(r, "path", "") in self.CALLS:
                self.assertEqual(r.methods, {"GET"})
                self.assertEqual({p.alias for p in r.dependant.header_params}, {"x-lilith-os-learning-read"})

    def test_unset_or_short_token_refuses(self):
        fill_events(self.db)
        for value in (None, "short"):
            if value is None:
                os.environ.pop("LILITH_OS_LEARNING_READ_TOKEN")
            else:
                os.environ["LILITH_OS_LEARNING_READ_TOKEN"] = value
            for path, call in self.CALLS.items():
                self.assertEqual(self.status(lambda: call(TOKEN)), (503, "LEARNING_READ_UNCONFIGURED"), path)
                self.assertEqual(gate(path, {"x-lilith-os-learning-read": TOKEN})[0], 503)

    def test_wrong_general_read_or_write_token_is_refused(self):
        fill_events(self.db)
        for cred in (None, "", READ_TOKEN, WRITE_TOKEN, TOKEN + "x", TOKEN[:-1], 7):
            for path, call in self.CALLS.items():
                self.assertEqual(self.status(lambda: call(cred)), (401, "LEARNING_READ_NOT_AUTHENTICATED"), path)

    def test_the_gate_ignores_the_general_read_token_loopback_and_open_mode(self):
        for path in self.CALLS:
            self.assertEqual(gate(path, {"x-lilith-os-read": READ_TOKEN})[0], 401, path)
            os.environ["LILITH_OS_TRUST_LOOPBACK"] = "1"
            self.assertEqual(gate(path, {}, peer="127.0.0.1")[0], 401, path)
            os.environ["LILITH_OS_READ_AUTH"] = "open-acknowledged"
            self.assertEqual(gate(path, {})[0], 401, path)
            os.environ.update(LILITH_OS_READ_AUTH="enforced")
            os.environ.pop("LILITH_OS_TRUST_LOOPBACK")
            self.assertEqual(gate(path, {"x-lilith-os-learning-read": TOKEN}), "PASSED", path)

    def test_the_learning_credential_opens_no_other_route(self):
        for path in ("/os/goals", "/os/world", "/career/applications", "/memory/records"):
            self.assertEqual(gate(path, {"x-lilith-os-learning-read": TOKEN})[0], 401, path)
            self.assertEqual(gate(path, {"x-lilith-os-read": TOKEN})[0], 401, path)
        self.assertEqual(self.status(lambda: app.create_task({}, x_lilith_os_write=TOKEN))[0], 401)

    def test_the_general_gate_still_protects_everything_else(self):
        self.assertEqual(gate("/os/goals", {"x-lilith-os-read": READ_TOKEN}), "PASSED")
        self.assertEqual(gate("/health", {}), "PASSED")


class CareerEvents(Base):
    def read(self, **kw):
        return app.learning_career_events(x_lilith_os_learning_read=TOKEN, **kw)

    def test_closed_projection_in_cursor_order_without_payload(self):
        fill_events(self.db)
        out = self.read(after=3, limit=5)
        self.assertEqual(out["sourceSchemaVersion"], 1)
        self.assertEqual([r["id"] for r in out["rows"]], [4, 5, 6, 7, 8])
        self.assertEqual(set(out["rows"][0]), set(learning.SOURCE_FIELD_ALLOWLIST))
        self.assertNotIn("DO_NOT_COPY", json.dumps(out))
        self.assertNotIn("private@example.test", json.dumps(out))
        self.assertEqual(self.read(after=30)["rows"], [])

    def test_bounds_are_the_workers(self):
        fill_events(self.db)
        for kw, detail in (({"limit": 0}, "SOURCE_TOO_LARGE"), ({"limit": 26}, "SOURCE_TOO_LARGE"),
                           ({"limit": True}, "SOURCE_TOO_LARGE"), ({"after": -1}, "INVALID_SOURCE_RECORD"),
                           ({"after": False}, "INVALID_SOURCE_RECORD")):
            self.assertEqual(self.status(lambda: self.read(**kw)), (400, detail), kw)
        self.assertEqual(len(self.read(limit=25)["rows"]), 25)

    def test_schema_drift_is_refused_and_a_missing_store_is_not_created(self):
        self.assertEqual(self.status(lambda: self.read()), (503, "SOURCE_UNAVAILABLE"))
        self.assertFalse(self.db.exists())
        conn = sqlite3.connect(self.db)
        conn.execute("CREATE TABLE career_events (id INTEGER PRIMARY KEY, event_type TEXT)")
        conn.commit()
        conn.close()
        self.assertEqual(self.status(lambda: self.read()), (409, "SOURCE_SCHEMA_MISMATCH"))

    def test_reads_never_change_the_store(self):
        fill_events(self.db)
        before = sha(self.db)
        for after in range(0, 30, 5):
            self.read(after=after, limit=25)
        app.learning_commitments(x_lilith_os_learning_read=TOKEN)
        self.assertEqual(sha(self.db), before)
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["core.db"])

    def test_rows_equal_the_workers_database_reader(self):
        fill_events(self.db)
        for after, limit in ((0, 10), (7, 25), (25, 25), (30, 1)):
            self.assertEqual(self.read(after=after, limit=limit)["rows"],
                             learning.CareerEventsSource(self.db).read_batch(after, limit))


class ApiSource(Base):
    def source(self, get=handler_get, token=TOKEN):
        return learning_api_source.CareerEventsApiSource(learning, token, api="http://127.0.0.1:8765", get=get)

    def test_api_source_matches_the_database_reader(self):
        fill_events(self.db)
        for after, limit in ((0, 10), (12, 25), (29, 25)):
            self.assertEqual(self.source().read_batch(after, limit),
                             learning.CareerEventsSource(self.db).read_batch(after, limit))

    def test_failures_map_to_the_workers_error_classes(self):
        fill_events(self.db)
        with self.assertRaises(learning.SourceUnavailable):
            self.source(token="wrong-" + "x" * 40).read_batch(0, 5)
        with self.assertRaises(learning.SourceUnavailable):
            self.source(get=lambda u, h: (0, {})).read_batch(0, 5)
        with self.assertRaises(learning.SourceSchemaMismatch):
            self.source(get=lambda u, h: (409, {})).read_batch(0, 5)
        with self.assertRaises(learning.SourceTooLarge):
            self.source().read_batch(0, 26)
        bad_rows = [{"id": 1, "event_type": "career.applied", "entity_type": "job_application", "entity_id": 1,
                     "source": "gmail", "created_at": "2026-09-09 12:00:00", "payload_json": "{}"}]
        with self.assertRaises(learning.InvalidSourceRecord):
            self.source(get=lambda u, h: (200, {"sourceSchemaVersion": 1, "rows": bad_rows})).read_batch(0, 5)
        out_of_order = [dict(r, id=i) for i, r in ((2, bad_rows[0]), (1, bad_rows[0]))]
        for r in out_of_order:
            r.pop("payload_json")
        with self.assertRaises(learning.InvalidSourceRecord):
            self.source(get=lambda u, h: (200, {"sourceSchemaVersion": 1, "rows": out_of_order})).read_batch(0, 5)


class WorkerEndToEnd(Base):
    def run_both(self, count=12, limit=10):
        fill_events(self.db, count)
        api_ledger, db_ledger = self.tmp / "api-ledger.db", self.tmp / "db-ledger.db"
        learning_store.migrate(api_ledger)
        learning_store.migrate(db_ledger)
        cfg = Cfg(self.tmp / "decisions.log")
        source = learning_api_source.CareerEventsApiSource(learning, TOKEN, api="http://127.0.0.1:8765", get=handler_get)
        via_api = learning_worker_api.run(learning_worker, source, api_ledger, limit, cfg=cfg)
        via_db = learning_worker.run_once(source_db=self.db, learning_db=db_ledger, cfg=cfg, limit=limit)
        return via_api, via_db

    def test_the_unchanged_worker_gives_the_same_result_through_the_api(self):
        via_api, via_db = self.run_both()
        self.assertEqual(via_api["status"], "SUCCEEDED")
        for key in ("sourceCount", "candidateCount", "insertedCount", "cursorFrom", "cursorThrough", "mode",
                    "canonicalMemoryMutation"):
            self.assertEqual(via_api[key], via_db[key], key)
        self.assertIs(learning.CareerEventsSource, learning_worker.learning.CareerEventsSource)
        self.assertEqual(learning.CareerEventsSource.__name__, "CareerEventsSource")  # the swap was undone

    def test_an_unavailable_api_fails_the_job_retryably_and_leaves_the_source_alone(self):
        fill_events(self.db, 3)
        ledger = self.tmp / "ledger.db"
        learning_store.migrate(ledger)
        before = sha(self.db)
        source = learning_api_source.CareerEventsApiSource(learning, TOKEN, get=lambda u, h: (503, {}))
        out = learning_worker_api.run(learning_worker, source, ledger, 10, cfg=Cfg(self.tmp / "decisions.log"))
        self.assertEqual(out["failureCode"], "SOURCE_UNAVAILABLE")
        self.assertNotEqual(out["status"], "SUCCEEDED")
        self.assertEqual(sha(self.db), before)
        self.assertEqual(learning.CareerEventsSource.__name__, "CareerEventsSource")


class Commitments(Base):
    def make_goals(self):
        os.environ["LILITH_OS_WRITE_AUTH"] = "open-acknowledged"
        base = {"title": "SECRET TITLE", "description": "SECRET DESCRIPTION", "source": "SYSTEM_MAINTENANCE",
                "owner": "user", "priority": "NORMAL"}
        app.post_goal(dict(base, type="commitment.once", goalId="g.c1", target={"type": "hermes.cron", "id": "job-1"}))
        app.post_goal(dict(base, type="commitment.routine", goalId="g.c2"))
        app.post_goal(dict(base, type="test_only.synthetic", goalId="g.other"))
        app.post_goal_transition("g.c1", {"action": "activate", "reason": "TEST_ONLY accepted"})
        app.post_goal_transition("g.c1", {"action": "complete",
                                          "reason": "the scheduled run completed; the scheduler recorded no delivery error"})
        os.environ["LILITH_OS_WRITE_AUTH"] = "enforced"

    def test_only_commitment_goals_without_text_and_their_ordered_traces(self):
        self.make_goals()
        out = app.learning_commitments(x_lilith_os_learning_read=TOKEN)
        self.assertEqual(sorted(g["goalId"] for g in out["goals"]), ["g.c1", "g.c2"])
        self.assertNotIn("SECRET", json.dumps(out["goals"]))
        g1 = next(g for g in out["goals"] if g["goalId"] == "g.c1")
        self.assertEqual(set(g1), {"goalId", "type", "lifecycleState", "createdAt", "target"})
        self.assertEqual(g1["target"], {"id": "job-1"})
        states = [s for s, _ in out["traces"]["g.c1"]]
        self.assertEqual(states[-1], "COMPLETED")
        self.assertNotIn("g.other", out["traces"])

    def test_an_empty_store_reads_as_no_commitments(self):
        sqlite3.connect(self.db).close()
        self.assertEqual(app.learning_commitments(x_lilith_os_learning_read=TOKEN), {"goals": [], "traces": {}})

    def test_the_e7_reading_runs_on_the_route(self):
        self.make_goals()

        class Resp:
            def __init__(self, body):
                self.body = body

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps(self.body).encode("utf-8")

        def opener(req, timeout):
            self.assertEqual(req.full_url, "http://127.0.0.1:8765/learning/commitments")
            return Resp(app.learning_commitments(x_lilith_os_learning_read=req.get_header("X-lilith-os-learning-read")))
        goals, traces = commitment_outcomes.load_commitments("http://127.0.0.1:8765", TOKEN, opener=opener)
        summary = commitment_outcomes.summarize(goals, traces, None, [], 4_000_000_000.0, days=100000)
        self.assertEqual(summary["one_time"]["kept_on_time"], 1)
        self.assertEqual(summary["delivery_evidence_on_kept"], {"no_error_recorded": 1})
        self.assertEqual(summary["routine"]["total"], 1)
        self.assertNotIn("SECRET", json.dumps(summary))

    def test_the_consumers_no_longer_open_the_database(self):
        for path in (DEV_LEARNING / "learning_api_source.py", DEV_LEARNING / "learning_worker_api.py",
                     REPO / "scripts" / "cognitive_eval" / "commitment_outcomes.py"):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("sqlite3", text, path.name)
            self.assertNotIn("lilith.db", text, path.name)


if __name__ == "__main__":
    unittest.main()
