# -*- coding: utf-8 -*-
"""Career notify (Phase A4-c1a): pending stage-change notifications for a separate sender. TEST_ONLY; synthetic data.

Covers the scoped credential (its own header only; no intake, general, read or learning token; no loopback trust; no
open modes, at the handler and at the read gate), the closed projection, the expiry window, skipped and erased
applications, the read-only pending read, exact-id marking and replay. Handlers are called directly (CI has no httpx);
the read gate is driven with a minimal request object.
"""
import asyncio
import hashlib
import hmac
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from test_career_intake import SCHEMA, TOKEN as INTAKE_TOKEN, item, new_db  # noqa: F401  (puts the Core API on sys.path)
import app  # noqa: E402
from fastapi import HTTPException  # noqa: E402

NOTIFY_TOKEN = "TEST_ONLY-career-notify-" + "n" * 32
WRITE_TOKEN = "TEST_ONLY-general-write-" + "w" * 32
READ_TOKEN = "TEST_ONLY-general-read-" + "r" * 32
LEARNING_TOKEN = "TEST_ONLY-learning-read-" + "l" * 32
KEY = b"TEST_ONLY-erasure-key-" + b"k" * 32


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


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
        os.environ.update(LILITH_OS_CAREER_NOTIFY_TOKEN=NOTIFY_TOKEN, LILITH_OS_CAREER_INTAKE_TOKEN=INTAKE_TOKEN,
                          LILITH_OS_WRITE_AUTH="enforced", LILITH_OS_WRITE_TOKEN=WRITE_TOKEN,
                          LILITH_OS_READ_AUTH="enforced", LILITH_OS_READ_TOKEN=READ_TOKEN,
                          LILITH_OS_LEARNING_READ_TOKEN=LEARNING_TOKEN)
        for name in ("LILITH_OS_TRUST_LOOPBACK", "LILITH_WORLD_ERASURE_LEDGER", "LILITH_WORLD_ERASURE_KEY"):
            os.environ.pop(name, None)

    def code(self, fn):
        with self.assertRaises(HTTPException) as caught:
            fn()
        return caught.exception.status_code, caught.exception.detail

    def pending(self, cred=NOTIFY_TOKEN):
        return app.career_notifications_pending(x_lilith_os_career_notify=cred)

    def sent(self, ids, cred=NOTIFY_TOKEN):
        return app.career_notifications_sent({"audit_ids": ids}, x_lilith_os_career_notify=cred)

    def changes(self, *items):
        """Record items through the intake route; return its stage changes (one audit row each)."""
        return app.career_intake({"items": list(items)}, x_lilith_os_career_intake=INTAKE_TOKEN)["stage_changes"]

    def sql(self, query, args=()):
        conn = sqlite3.connect(self.db)
        try:
            out = conn.execute(query, args).fetchall()
            conn.commit()
            return out
        finally:
            conn.close()

    def metadata(self, audit_id):
        return json.loads(self.sql("SELECT metadata_json FROM os_audit_log WHERE id = ?", (audit_id,))[0][0])

    def erasure(self, entries):
        d = tempfile.mkdtemp()
        key, ledger = os.path.join(d, "key"), os.path.join(d, "ledger.jsonl")
        Path(key).write_bytes(KEY)
        Path(ledger).write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
        os.environ.update(LILITH_WORLD_ERASURE_KEY=key, LILITH_WORLD_ERASURE_LEDGER=ledger)

    @staticmethod
    def tomb(app_id):
        return hmac.new(KEY, f"career.application|{app_id}".encode(), hashlib.sha256).hexdigest()


class Authentication(Base):
    CALLS = {
        "/career/notifications/pending": lambda c: app.career_notifications_pending(x_lilith_os_career_notify=c),
        "/career/notifications/sent": lambda c: app.career_notifications_sent({"audit_ids": [1]},
                                                                              x_lilith_os_career_notify=c),
    }

    def test_the_routes_are_exactly_these_and_ask_only_for_their_credential(self):
        routes = {r.path for r in app.app.routes if getattr(r, "path", "").startswith("/career/notifications")}
        self.assertEqual(routes, set(self.CALLS))
        self.assertEqual(app._CAREER_NOTIFY_READS, frozenset({"/career/notifications/pending"}))
        methods = {r.path: r.methods for r in app.app.routes if getattr(r, "path", "") in self.CALLS}
        self.assertEqual(methods, {"/career/notifications/pending": {"GET"}, "/career/notifications/sent": {"POST"}})
        for r in app.app.routes:
            if getattr(r, "path", "") in self.CALLS:
                self.assertEqual({p.alias for p in r.dependant.header_params}, {"x-lilith-os-career-notify"}, r.path)

    def test_unset_or_short_token_refuses_and_changes_nothing(self):
        (change,) = self.changes(item("m1", stage="interview"))
        for value in (None, "short"):
            if value is None:
                os.environ.pop("LILITH_OS_CAREER_NOTIFY_TOKEN", None)
            else:
                os.environ["LILITH_OS_CAREER_NOTIFY_TOKEN"] = value
            for path, call in self.CALLS.items():
                self.assertEqual(self.code(lambda: call(NOTIFY_TOKEN)), (503, "CAREER_NOTIFY_UNCONFIGURED"), path)
        self.assertTrue(self.metadata(change["audit_id"])["notification_pending"])

    def test_every_other_credential_is_refused(self):
        (change,) = self.changes(item("m1", stage="interview"))
        for cred in (None, "", "x" * 40, INTAKE_TOKEN, WRITE_TOKEN, READ_TOKEN, LEARNING_TOKEN, NOTIFY_TOKEN + "x",
                     12345):
            for path, call in self.CALLS.items():
                self.assertEqual(self.code(lambda: call(cred)), (401, "CAREER_NOTIFY_NOT_AUTHENTICATED"), path)
        self.assertTrue(self.metadata(change["audit_id"])["notification_pending"])

    def test_loopback_trust_and_open_modes_do_not_apply(self):
        os.environ.update(LILITH_OS_TRUST_LOOPBACK="1", LILITH_OS_WRITE_AUTH="open-acknowledged",
                          LILITH_OS_READ_AUTH="open-acknowledged")
        token = app._request_peer.set("127.0.0.1")
        self.addCleanup(app._request_peer.reset, token)
        self.assertTrue(app._trusted_local_caller())
        for path, call in self.CALLS.items():
            self.assertEqual(self.code(lambda: call(None))[0], 401, path)

    def test_the_notify_credential_opens_nothing_else(self):
        self.assertEqual(self.code(lambda: app.career_intake({"items": [item("m1")]},
                                                             x_lilith_os_career_intake=NOTIFY_TOKEN))[0], 401)
        self.assertEqual(self.code(lambda: app.career_intake_seen({"message_ids": ["m1"]},
                                                                  x_lilith_os_career_intake=NOTIFY_TOKEN))[0], 401)
        self.assertEqual(self.code(lambda: app.career_intake_notified({"audit_ids": [1]},
                                                                      x_lilith_os_career_intake=NOTIFY_TOKEN))[0], 401)
        self.assertEqual(self.code(lambda: app.create_task({}, x_lilith_os_write=NOTIFY_TOKEN))[0], 401)
        self.assertEqual(app._learning_read_decision(NOTIFY_TOKEN), (401, "LEARNING_READ_NOT_AUTHENTICATED"))
        self.assertEqual(app._read_auth_decision("/career/applications", NOTIFY_TOKEN, trust_local=False),
                         (401, "READ_NOT_AUTHENTICATED"))
        self.assertEqual(dict(self.sql("SELECT 'n', COUNT(*) FROM career_activities")), {"n": 0})


class ReadGate(Base):
    """The HTTP read gate sends the pending route to the notify decision only."""

    def gate(self, path, headers, peer="203.0.113.9"):
        request = SimpleNamespace(method="GET", url=SimpleNamespace(path=path), headers=headers,
                                  client=SimpleNamespace(host=peer))
        calls = []

        async def call_next(_request):
            calls.append(1)
            return "PASSED"

        result = asyncio.run(app._owner_read_gate(request, call_next))
        return "PASSED" if calls else (result.status_code, json.loads(result.body)["detail"])

    def test_only_the_notify_header_passes_the_gate(self):
        path = "/career/notifications/pending"
        self.assertEqual(self.gate(path, {"x-lilith-os-career-notify": NOTIFY_TOKEN}), "PASSED")
        self.assertEqual(self.gate(path, {}), (401, "CAREER_NOTIFY_NOT_AUTHENTICATED"))
        self.assertEqual(self.gate(path, {"x-lilith-os-read": READ_TOKEN}), (401, "CAREER_NOTIFY_NOT_AUTHENTICATED"))
        self.assertEqual(self.gate(path, {"x-lilith-os-learning-read": LEARNING_TOKEN}),
                         (401, "CAREER_NOTIFY_NOT_AUTHENTICATED"))
        self.assertEqual(self.gate(path, {"x-lilith-os-career-notify": READ_TOKEN}),
                         (401, "CAREER_NOTIFY_NOT_AUTHENTICATED"))

    def test_open_read_mode_and_loopback_do_not_open_the_gate(self):
        os.environ.update(LILITH_OS_READ_AUTH="open-acknowledged", LILITH_OS_TRUST_LOOPBACK="1")
        self.assertEqual(self.gate("/career/notifications/pending", {}, peer="127.0.0.1"),
                         (401, "CAREER_NOTIFY_NOT_AUTHENTICATED"))
        self.assertEqual(self.gate("/career/applications", {}, peer="127.0.0.1"), "PASSED")  # control

    def test_the_notify_header_does_not_open_other_reads(self):
        self.assertEqual(self.gate("/career/applications", {"x-lilith-os-career-notify": NOTIFY_TOKEN}),
                         (401, "READ_NOT_AUTHENTICATED"))
        self.assertEqual(self.gate("/learning/career-events", {"x-lilith-os-career-notify": NOTIFY_TOKEN}),
                         (401, "LEARNING_READ_NOT_AUTHENTICATED"))


class Pending(Base):
    def test_closed_projection_of_pending_stage_changes(self):
        c1, c2 = self.changes(item("m1", stage="interview"),
                              item("m2", stage="screening", company="Synthetic Org B", role="TEST_ONLY Analyst",
                                   email="talent@b.example.test", confidence=0.7))
        self.changes(item("m3", stage="applied", company="Synthetic Org C", email="c@c.example.test"))  # no change
        out = self.pending()
        self.assertEqual(out["window_hours"], app.CAREER_NOTIFY_WINDOW_HOURS)
        for n in out["notifications"]:
            self.assertEqual(tuple(n), app.CAREER_NOTIFY_FIELDS)
        got = [{k: v for k, v in n.items() if k != "created_at"} for n in out["notifications"]]
        self.assertEqual(got, [
            {"audit_id": c1["audit_id"], "application_id": c1["application_id"], "company": "Synthetic Org A",
             "role": "TEST_ONLY Engineer", "previous_stage": None, "new_stage": "interview", "confidence": 0.9},
            {"audit_id": c2["audit_id"], "application_id": c2["application_id"], "company": "Synthetic Org B",
             "role": "TEST_ONLY Analyst", "previous_stage": None, "new_stage": "screening", "confidence": 0.7},
        ])
        text = json.dumps(out)
        for absent in ("TEST_ONLY subject", "TEST_ONLY snippet", "example.test", "Synthetic Recruiter", "primary"):
            self.assertNotIn(absent, text)

    def test_previous_stage_is_reported_for_an_advance(self):
        self.changes(item("m1", stage="screening", thread="t1"))
        self.changes(item("m2", stage="interview", thread="t1"))
        stages = [(n["previous_stage"], n["new_stage"]) for n in self.pending()["notifications"]]
        self.assertEqual(stages, [(None, "screening"), ("screening", "interview")])

    def test_only_pending_career_stage_changes_are_offered(self):
        (c1,) = self.changes(item("m1", stage="interview"))
        (c2,) = self.changes(item("m2", stage="offer", company="Synthetic Org B", email="b@b.example.test"))
        self.sql("INSERT INTO os_audit_log(app, action, entity_type, entity_id, metadata_json, before_json, after_json)"
                 " VALUES ('tasks', 'stage_change', 'job_application', ?, ?, '{}', '{\"stage\": \"offer\"}')",
                 (str(c1["application_id"]), json.dumps({"notification_pending": True})))
        self.sql("INSERT INTO os_audit_log(app, action, entity_type, entity_id, metadata_json, before_json, after_json)"
                 " VALUES ('career', 'entity_merge', 'job_application', ?, ?, '{}', '{\"stage\": \"offer\"}')",
                 (str(c1["application_id"]), json.dumps({"notification_pending": True})))
        app.career_intake_notified({"audit_ids": [c2["audit_id"]]}, x_lilith_os_career_intake=INTAKE_TOKEN)
        self.assertEqual([n["audit_id"] for n in self.pending()["notifications"]], [c1["audit_id"]])

    def test_rows_outside_the_window_expire_untouched(self):
        (old,) = self.changes(item("m1", stage="interview"))
        (new,) = self.changes(item("m2", stage="offer", company="Synthetic Org B", email="b@b.example.test"))
        hours = app.CAREER_NOTIFY_WINDOW_HOURS + 1
        self.sql("UPDATE os_audit_log SET timestamp = datetime('now', ?) WHERE id = ?", (f"-{hours} hours", old["audit_id"]))
        before = self.metadata(old["audit_id"])
        self.assertEqual([n["audit_id"] for n in self.pending()["notifications"]], [new["audit_id"]])
        self.assertEqual(self.sent([old["audit_id"], new["audit_id"]])["updated"], 2)  # sent is by id, not window
        self.assertTrue(before["notification_pending"])

    def test_iso_timestamps_inside_the_window_are_offered(self):
        (c,) = self.changes(item("m1", stage="interview"))
        self.sql("UPDATE os_audit_log SET timestamp = strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-1 hours') WHERE id = ?",
                 (c["audit_id"],))
        self.assertEqual([n["audit_id"] for n in self.pending()["notifications"]], [c["audit_id"]])

    def test_a_removed_application_is_skipped(self):
        (c1,) = self.changes(item("m1", stage="interview"))
        (c2,) = self.changes(item("m2", stage="offer", company="Synthetic Org B", email="b@b.example.test"))
        self.sql("DELETE FROM job_applications WHERE id = ?", (c1["application_id"],))
        self.assertEqual([n["audit_id"] for n in self.pending()["notifications"]], [c2["audit_id"]])

    def test_malformed_rows_are_skipped(self):
        (c1,) = self.changes(item("m1", stage="interview"))
        (c2,) = self.changes(item("m2", stage="offer", company="Synthetic Org B", email="b@b.example.test"))
        self.sql("UPDATE os_audit_log SET after_json = 'not json' WHERE id = ?", (c1["audit_id"],))
        self.assertEqual([n["audit_id"] for n in self.pending()["notifications"]], [c2["audit_id"]])
        self.sql("UPDATE os_audit_log SET after_json = '{\"stage\": \"hacked\"}' WHERE id = ?", (c2["audit_id"],))
        self.assertEqual(self.pending()["notifications"], [])

    def test_at_most_the_batch_limit_oldest_first(self):
        n = app.CAREER_NOTIFY_MAX + 5
        self.changes(*[item(f"m{i}", stage="interview", company=f"Synthetic Org {i}", email=f"r{i}@x.example.test")
                       for i in range(n)])
        got = [x["audit_id"] for x in self.pending()["notifications"]]
        self.assertEqual(len(got), app.CAREER_NOTIFY_MAX)
        self.assertEqual(got, sorted(got))
        self.sent(got)
        self.assertEqual(len(self.pending()["notifications"]), 5)

    def test_forget_erased_applications_are_never_offered(self):
        (c1,) = self.changes(item("m1", stage="interview"))
        (c2,) = self.changes(item("m2", stage="offer", company="Synthetic Org B", email="b@b.example.test"))
        self.erasure([{"erasure_id": "e1", "state": "COMPLETE", "through_event_id": 0,
                       "tombstones": [self.tomb(c1["application_id"])]}])
        self.assertEqual([n["audit_id"] for n in self.pending()["notifications"]], [c2["audit_id"]])

    def test_an_unreadable_or_pending_erasure_ledger_refuses(self):
        self.changes(item("m1", stage="interview"))
        self.erasure([{"erasure_id": "e1", "state": "PENDING", "through_event_id": 0, "tombstones": []}])
        self.assertEqual(self.code(self.pending), (503, "CAREER_NOTIFY_ERASURE_UNAVAILABLE"))
        os.environ["LILITH_WORLD_ERASURE_KEY"] = os.path.join(tempfile.gettempdir(), "no-such-key-TEST_ONLY")
        self.assertEqual(self.code(self.pending), (503, "CAREER_NOTIFY_ERASURE_UNAVAILABLE"))

    def test_pending_is_read_only_and_never_creates_the_store(self):
        self.changes(item("m1", stage="interview"))
        digest = file_hash(self.db)
        for _ in range(3):
            self.pending()
        self.assertEqual(file_hash(self.db), digest)
        self.db.unlink()
        self.assertEqual(self.code(self.pending), (503, "SOURCE_UNAVAILABLE"))
        self.assertEqual(self.code(lambda: self.sent([1])), (503, "SOURCE_UNAVAILABLE"))
        self.assertFalse(self.db.exists())


class Sent(Base):
    def test_marks_exactly_the_given_pending_rows(self):
        c1, c2 = self.changes(item("m1", stage="interview"),
                              item("m2", stage="offer", company="Synthetic Org B", email="b@b.example.test"))
        self.assertEqual(self.sent([c1["audit_id"]]), {"updated": 1})
        meta = self.metadata(c1["audit_id"])
        self.assertEqual((meta["notification_pending"], meta["notification_sent"]), (0, 1))
        self.assertEqual(meta["source"], "python")  # the rest of the metadata is kept
        self.assertTrue(self.metadata(c2["audit_id"])["notification_pending"])
        self.assertEqual([n["audit_id"] for n in self.pending()["notifications"]], [c2["audit_id"]])

    def test_a_replay_changes_nothing(self):
        (c,) = self.changes(item("m1", stage="interview"))
        self.assertEqual(self.sent([c["audit_id"], c["audit_id"]]), {"updated": 1})
        rows = self.sql("SELECT * FROM os_audit_log ORDER BY id")
        self.assertEqual(self.sent([c["audit_id"]]), {"updated": 0})
        self.assertEqual(self.sql("SELECT * FROM os_audit_log ORDER BY id"), rows)

    def test_other_audit_rows_cannot_be_changed(self):
        (c,) = self.changes(item("m1", stage="interview"))
        for app_name, action in (("tasks", "stage_change"), ("career", "entity_merge"), ("career", "stage_change")):
            self.sql("INSERT INTO os_audit_log(app, action, metadata_json) VALUES (?, ?, ?)",
                     (app_name, action, json.dumps({"notification_pending": False, "other": 1})))
        rows = self.sql("SELECT * FROM os_audit_log WHERE id != ? ORDER BY id", (c["audit_id"],))
        ids = [r[0] for r in rows]
        self.assertEqual(self.sent(ids + [10_000]), {"updated": 0})
        self.assertEqual(self.sql("SELECT * FROM os_audit_log WHERE id != ? ORDER BY id", (c["audit_id"],)), rows)

    def test_invalid_lists_are_refused_before_any_write(self):
        (c,) = self.changes(item("m1", stage="interview"))
        bad = [None, {}, {"audit_ids": []}, {"audit_ids": "1"}, {"audit_ids": [0]}, {"audit_ids": [-1]},
               {"audit_ids": [True]}, {"audit_ids": ["1"]}, {"audit_ids": [1.0]},
               {"audit_ids": list(range(1, app.CAREER_NOTIFY_MAX + 2))}]
        for payload in bad:
            self.assertEqual(self.code(lambda: app.career_notifications_sent(
                payload, x_lilith_os_career_notify=NOTIFY_TOKEN))[0], 400, payload)
        self.assertTrue(self.metadata(c["audit_id"])["notification_pending"])

    def test_a_locked_store_refuses_cleanly(self):
        (c,) = self.changes(item("m1", stage="interview"))
        holder = sqlite3.connect(self.db, isolation_level=None)
        holder.execute("BEGIN EXCLUSIVE")
        self.addCleanup(holder.close)
        with mock.patch.object(app, "_career_conn",
                               lambda: sqlite3.connect(self.db, timeout=0.05, isolation_level=None)):
            self.assertEqual(self.code(lambda: self.sent([c["audit_id"]])), (503, "SOURCE_UNAVAILABLE"))
        holder.execute("ROLLBACK")
        self.assertTrue(self.metadata(c["audit_id"])["notification_pending"])


if __name__ == "__main__":
    unittest.main()
