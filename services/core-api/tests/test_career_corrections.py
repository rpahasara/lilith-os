# -*- coding: utf-8 -*-
"""Owner career corrections (Cognitive Integrity CI-1, CI-3, CI-4; ADR-0017). TEST_ONLY; synthetic data; throwaway DBs.

Covers the ADR-0017 validation list against the Core API: agent-only approval refused; replayed, expired and wrong-target
evidence refused; duplicates idempotent; conflicting approvals ordered; disputed stays disputed under repeated evidence;
retracted not revived; mixed evidence keeps the genuine record; a failed apply rolls back completely; nothing deleted or
tombstoned. Plus message quarantine at intake, epistemic separation, and propagation into every read view.

The owner-evidence verifier here is a TEST stand-in with the interface CI-2 installs (`app._cc_authority`); the real
signer chain is exercised in services/authority-dev/tests/test_career_correction_signer.py. Handlers are called directly.
"""
import hashlib
import json
import os
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import app  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from test_career_intake import TOKEN, WRITE_TOKEN, item, new_db  # noqa: E402

OWNER_TOKEN = "TEST_ONLY-owner-memory-propose-" + "o" * 32
LEARN_TOKEN = "TEST_ONLY-learning-read-" + "l" * 32
NOTIFY_TOKEN = "TEST_ONLY-career-notify-" + "n" * 32
CRM = ("companies", "people", "job_applications", "career_activities", "career_events")


class FakeOwnerAuthority:
    """TEST stand-in for the CI-2 verifier: evidence is valid only for the exact action digest it names, once."""

    def __init__(self):
        self.calls, self.used = [], set()

    @staticmethod
    def evidence_for(wire, n=1):
        digest = app._cc_digest(wire)
        return {"evidenceId": "aev.test%02d%s" % (n, digest[:20]), "actionDigest": digest}

    def verify(self, wire, approval):
        self.calls.append("verify")
        if approval.get("actionDigest") != app._cc_digest(wire):
            raise app.CorrectionRefused("OWNER_EVIDENCE_REJECTED", 403)
        return {"evidenceId": approval["evidenceId"],
                "evidenceDigest": hashlib.sha256(approval["evidenceId"].encode()).hexdigest(),
                "facts": {"test_only": True}}

    def reserve(self, verified, pid):
        self.calls.append("reserve")
        if verified["evidenceId"] in self.used:
            raise app.CorrectionRefused("EVIDENCE_ALREADY_CONSUMED")
        self.used.add(verified["evidenceId"])

    def confirm(self, verified, pid, cid, revision):
        self.calls.append("confirm")
        return True

    def abandon(self, verified, pid):
        self.calls.append("abandon")
        self.used.discard(verified["evidenceId"])


class Base(unittest.TestCase):
    def setUp(self):
        self.db = new_db()
        self.addCleanup(lambda: self.db.exists() and self.db.unlink())
        for patch in (mock.patch.object(app, "DB", self.db), mock.patch.dict(os.environ),
                      mock.patch.object(app, "_world_schema_ready", False),
                      mock.patch.object(app, "_l18_schema_ready", False)):
            patch.start()
            self.addCleanup(patch.stop)
        os.environ.update({"LILITH_OS_CAREER_INTAKE_TOKEN": TOKEN, "LILITH_OS_WRITE_AUTH": "enforced",
                           "LILITH_OS_WRITE_TOKEN": WRITE_TOKEN, "LILITH_OS_OWNER_MEMORY_TOKEN": OWNER_TOKEN,
                           "LILITH_OS_LEARNING_READ_TOKEN": LEARN_TOKEN, "LILITH_OS_CAREER_NOTIFY_TOKEN": NOTIFY_TOKEN})
        for name in ("LILITH_OS_TRUST_LOOPBACK", "LILITH_WORLD_ERASURE_LEDGER"):
            os.environ.pop(name, None)
        patch = mock.patch.object(app, "systemctl_state", lambda unit: {"unit": unit, "available": False})
        patch.start()
        self.addCleanup(patch.stop)
        self.authority = FakeOwnerAuthority()
        for patch in (mock.patch.object(app, "_cc_authority", self.authority), mock.patch.object(app, "_cc_fault", None)):
            patch.start()
            self.addCleanup(patch.stop)
        conn = sqlite3.connect(self.db)
        conn.execute("CREATE TABLE tasks (task_id TEXT PRIMARY KEY)")   # for routes that join it; unused here
        conn.close()

    # ---- helpers ---------------------------------------------------------------------------------------------
    def intake(self, *items):
        """Record messages and ingest them, one synthetic minute apart (the World Model orders equal-authority
        evidence by time; same-second evidence would conflict by its existing R4 rule)."""
        out = app.career_intake({"items": list(items)}, x_lilith_os_career_intake=TOKEN)
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE career_events SET created_at = datetime('2026-12-01 00:00:00', '+' || id || ' minutes')")
        conn.execute("UPDATE career_activities SET occurred_at = datetime('2026-12-01 00:00:00', '+' || id || ' minutes')")
        conn.commit()
        conn.close()
        app.world_ingest_from_events()
        return out

    def fixture(self):
        """Three applications: genuine (A), synthetic test (B), mixed (C: a genuine and a test message)."""
        self.intake(item("m-a1", "applied", "Synthetic Org A", "TEST_ONLY Engineer", "a@a.example.test"))
        self.intake(item("m-a2", "interview", "Synthetic Org A", "TEST_ONLY Engineer", "a@a.example.test"))
        self.intake(item("m-b1", "applied", "Synthetic Test Org B", "TEST_ONLY Tester", "b@b.example.test"))
        self.intake(item("m-c1", "applied", "Synthetic Org C", "TEST_ONLY Analyst", "c@c.example.test"))
        self.intake(item("m-c2", "offer", "Synthetic Org C", "TEST_ONLY Analyst", "test@c.example.test"))
        self.apps = {r["company"]: r["id"] for r in app.career_applications()}
        return self.apps

    def as_client(self, client, path):
        """The request context the middleware sets for a scoped client (credential and matched route)."""
        tokens = (app._request_client.set((client, None)), app._request_route.set(("POST", path)))
        self.addCleanup(lambda: (app._request_route.reset(tokens[1]), app._request_client.reset(tokens[0])))

    def propose(self, action, targets, client=None):
        if client:
            c = app._request_client.set((client, None))
            r = app._request_route.set(("POST", "/os/world/corrections/proposals"))
        try:
            return app.post_world_correction_proposal({"action": action, "targets": targets},
                                                      x_lilith_os_write=None if client else WRITE_TOKEN)
        finally:
            if client:
                app._request_route.reset(r)
                app._request_client.reset(c)

    def apply(self, proposal, n=1, evidence=None):
        evidence = evidence or FakeOwnerAuthority.evidence_for(proposal["action"], n)
        return app.post_world_correction_apply({"proposal_id": proposal["proposal_id"], "approval": evidence},
                                               x_lilith_os_write=WRITE_TOKEN)

    def correct(self, action, targets, n=1):
        return self.apply(self.propose(action, targets), n)

    def code(self, fn):
        with self.assertRaises(HTTPException) as caught:
            fn()
        return caught.exception.status_code, caught.exception.detail

    def beliefs(self, app_id):
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            return {r["predicate"]: dict(r) for r in conn.execute(
                "SELECT * FROM world_belief WHERE entity_type = 'career.application' AND entity_id = ?",
                (str(app_id),))}
        finally:
            conn.close()

    def rows(self, sql, *args):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute(sql, args).fetchall()
        finally:
            conn.close()

    def dump(self):
        conn = sqlite3.connect(self.db)
        try:
            return list(conn.iterdump())
        finally:
            conn.close()

    def visible_companies(self):
        return {a["company"] for a in app.career_applications()}


class EpistemicSeparation(Base):
    def test_classified_fields_are_inferred_and_the_activity_time_observed(self):
        a = self.fixture()["Synthetic Org A"]
        b = self.beliefs(a)
        self.assertEqual({p: b[p]["epistemic_state"] for p in ("status", "role", "company", "last_activity")},
                         {"status": "INFERRED", "role": "INFERRED", "company": "INFERRED",
                          "last_activity": "OBSERVED"})
        self.assertEqual(b["status"]["value_json"], '"interview"')
        notes = [r[0] for r in self.rows("SELECT note FROM world_belief_evidence WHERE belief_key = ?",
                                         "career.application:%s:status" % a)]
        self.assertTrue(any("classified_by:python" in (n or "") for n in notes))
        labels = next(x for x in app.career_applications() if x["id"] == a)["correction"]["labels"]
        self.assertEqual(labels, {"stage": "interpreted", "role": "interpreted", "company": "interpreted"})
        activity = app.career_activity()[0]
        self.assertEqual((activity["knowledge"]["message"], activity["knowledge"]["activity_type"]),
                         ("received", "interpreted"))
        self.assertEqual({f: v["label"] for f, v in activity["knowledge"]["fields"].items()},
                         {"stage": "interpreted", "role": "interpreted", "company": "interpreted"})

    def test_pre_existing_observed_career_beliefs_are_relabelled_once_with_a_trace(self):
        app.career_intake({"items": [item("m-old")]}, x_lilith_os_career_intake=TOKEN)
        conn = app.db()
        app._ensure_world_schema(conn)
        for pred, val in (("status", "applied"), ("role", "TEST_ONLY Engineer")):   # as the old ingestion wrote it
            app.submit_observation("career.application", 1, pred, val, conn=conn, origin_ref="job_applications/1")
        conn.close()
        app.world_ingest_from_events()
        b = self.beliefs(1)
        self.assertEqual((b["status"]["epistemic_state"], b["role"]["epistemic_state"]), ("INFERRED", "INFERRED"))
        self.assertEqual(len(self.rows("SELECT 1 FROM world_belief_trace WHERE reconciliation_reason ="
                                       " 'relabel_model_classification'")), 2)
        app.world_ingest_from_events()
        app.world_ingest_career()
        self.assertEqual(len(self.rows("SELECT 1 FROM world_belief_trace WHERE reconciliation_reason ="
                                       " 'relabel_model_classification'")), 2)

    def test_verified_needs_an_external_reference_never_an_owner_approval(self):
        app.career_intake({"items": [item("m-v")]}, x_lilith_os_career_intake=TOKEN)
        for ref in (None, "", "EXTERNAL:", "wco.0123456789abcdef01234567", "EXTERNAL:owner-approval",
                    "OWNER_APPROVED_PROPOSAL:x", "EXTERNAL:wcp.x"):
            with self.assertRaises(ValueError):
                app.apply_verified_delta("career.application", 1, "status", "offer", verification_ref=ref)
        self.assertEqual(app.apply_verified_delta("career.application", 1, "status", "offer",
                                                  verification_ref="EXTERNAL:synthetic-registry-check")["action"],
                         "created")

    def test_owner_confirmation_is_user_asserted_not_verified(self):
        a = self.fixture()["Synthetic Org A"]
        self.correct("confirm", [{"kind": "field", "ref": a, "field": "stage", "value": "final_interview"}])
        status = self.beliefs(a)["status"]
        self.assertEqual((status["epistemic_state"], status["value_json"]), ("USER_ASSERTED", '"final_interview"'))
        src = self.rows("SELECT source_class FROM world_belief_evidence WHERE belief_key = ? ORDER BY id DESC LIMIT 1",
                        "career.application:%s:status" % a)[0][0]
        self.assertEqual(src, "OWNER_CONFIRMATION")
        view = next(x for x in app.career_applications() if x["id"] == a)
        self.assertEqual((view["stage"], view["correction"]["labels"]["stage"]), ("final_interview", "you_confirmed"))


class Authority(Base):
    def test_apply_is_refused_without_an_installed_owner_verifier(self):
        a = self.fixture()["Synthetic Test Org B"]
        p = self.propose("retract", [{"kind": "application", "ref": a}])
        with mock.patch.object(app, "_cc_authority", None):
            self.assertEqual(self.code(lambda: self.apply(p)), (503, "CORRECTION_AUTHORITY_UNAVAILABLE"))
        self.assertIn("Synthetic Test Org B", self.visible_companies())

    def test_an_agent_can_propose_but_never_apply(self):
        a = self.fixture()["Synthetic Test Org B"]
        conn = app.db()
        try:
            app._cc_schema(conn)      # the correction tables exist; only rows are compared
            conn.commit()
        finally:
            conn.close()
        before = self.dump()
        p = self.propose("retract", [{"kind": "application", "ref": a}], client=OWNER_TOKEN)
        self.assertIn("Synthetic Test Org B", self.visible_companies())       # proposing changes nothing visible
        proposals = app.get_world_corrections()["proposals"]
        self.assertEqual(proposals[0]["proposed_by"], "agent:owner-memory-propose")
        self.assertEqual(len([line for line in self.dump() if line not in before]), 1)   # one proposal row only
        c = app._request_client.set((OWNER_TOKEN, None))
        r = app._request_route.set(("POST", "/os/world/corrections/apply"))
        try:
            self.assertEqual(self.code(lambda: app.post_world_correction_apply(
                {"proposal_id": p["proposal_id"], "approval": FakeOwnerAuthority.evidence_for(p["action"])},
                x_lilith_os_write=None)), (403, "CLIENT_SCOPE_DENIED"))
            # even a scope that listed the apply route would be refused: no agent applies (D-13)
            with mock.patch.dict(app.CLIENT_SCOPES, {"owner-memory-propose": (
                    "LILITH_OS_OWNER_MEMORY_TOKEN",
                    app.CLIENT_SCOPES["owner-memory-propose"][1] | {("POST", "/os/world/corrections/apply")})}):
                self.assertEqual(self.code(lambda: app.post_world_correction_apply(
                    {"proposal_id": p["proposal_id"], "approval": FakeOwnerAuthority.evidence_for(p["action"])},
                    x_lilith_os_write=None)), (403, "CORRECTION_APPROVAL_NOT_AGENT"))
        finally:
            app._request_route.reset(r)
            app._request_client.reset(c)
        self.assertEqual(self.authority.calls, [])

    def test_the_host_commit_credential_alone_applies_nothing(self):
        """The First Memory host's `owner-correction-commit` scope reaches apply, but the Core API then needs the owner's
        own WebAuthn proof over that proposal (the real chain: authority-dev test_career_correction_host)."""
        a = self.fixture()["Synthetic Test Org B"]
        p = self.propose("retract", [{"kind": "application", "ref": a}])
        commit = "TEST_ONLY-owner-correction-commit-" + "c" * 32
        os.environ["LILITH_OS_OWNER_CORRECTION_TOKEN"] = commit
        before = self.dump()
        shapes = {k: {} for k in app.CC_APPROVAL_FIELDS}
        c = app._request_client.set((commit, None))
        r = app._request_route.set(("POST", "/os/world/corrections/apply"))
        try:
            for approval, refusal in (({}, (400, "OWNER_APPROVAL_MALFORMED")),
                                      (FakeOwnerAuthority.evidence_for(p["action"]), (400, "OWNER_APPROVAL_MALFORMED")),
                                      (shapes, (400, "OWNER_APPROVAL_MALFORMED")),
                                      (dict(shapes, challenge="{}"), (503, "OWNER_REGISTRATION_UNAVAILABLE"))):
                with self.subTest(refusal=refusal):
                    self.assertEqual(self.code(lambda: app.post_world_correction_apply(
                        {"proposal_id": p["proposal_id"], "approval": approval}, x_lilith_os_write=None)), refusal)
            app._request_route.set(("POST", "/os/world/corrections/proposals"))
            self.assertEqual(self.code(lambda: app.post_world_correction_proposal(
                {"action": "retract", "targets": [{"kind": "application", "ref": a}]}, x_lilith_os_write=None)),
                (403, "CLIENT_SCOPE_DENIED"))
        finally:
            app._request_route.reset(r)
            app._request_client.reset(c)
        self.assertEqual(self.dump(), before)
        self.assertEqual(self.authority.calls, [])
        self.assertIn("Synthetic Test Org B", self.visible_companies())

    def test_wrong_target_and_replayed_evidence_are_refused(self):
        apps = self.fixture()
        p1 = self.propose("retract", [{"kind": "application", "ref": apps["Synthetic Test Org B"]}])
        p2 = self.propose("dispute", [{"kind": "application", "ref": apps["Synthetic Org C"]}])
        wrong = FakeOwnerAuthority.evidence_for(p1["action"])
        self.assertEqual(self.code(lambda: self.apply(p2, evidence=wrong)), (403, "OWNER_EVIDENCE_REJECTED"))
        self.apply(p1, evidence=wrong)
        # the same evidence again on the same proposal: the first result, no second effect
        again = self.apply(p1, evidence=wrong)
        self.assertTrue(again["replayed"])
        self.assertEqual(len(self.rows("SELECT 1 FROM world_correction")), 1)
        # other evidence for an applied proposal: refused
        self.assertEqual(self.code(lambda: self.apply(p1, n=2)), (409, "PROPOSAL_ALREADY_APPLIED"))

    def test_evidence_already_used_is_refused(self):
        apps = self.fixture()
        p1 = self.propose("retract", [{"kind": "application", "ref": apps["Synthetic Test Org B"]}])
        self.apply(p1)
        p2 = self.propose("dispute", [{"kind": "application", "ref": apps["Synthetic Org C"]}])
        used = FakeOwnerAuthority.evidence_for(p1["action"])
        reuse = dict(used, actionDigest=app._cc_digest(p2["action"]))   # a verifier bug that accepted it
        self.assertEqual(self.code(lambda: self.apply(p2, evidence=reuse)), (409, "EVIDENCE_ALREADY_USED"))

    def test_an_expired_proposal_is_refused(self):
        p = self.propose("retract", [{"kind": "application", "ref": self.fixture()["Synthetic Test Org B"]}])
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE world_correction_proposal SET expires_at = '2000-01-01T00:00:00Z'")
        conn.commit()
        conn.close()
        self.assertEqual(self.code(lambda: self.apply(p)), (410, "PROPOSAL_EXPIRED"))
        self.assertEqual(app.get_world_corrections()["proposals"][0]["status"], "EXPIRED")

    def test_conflicting_approvals_are_ordered(self):
        apps = self.fixture()
        p1 = self.propose("retract", [{"kind": "application", "ref": apps["Synthetic Test Org B"]}])
        p2 = self.propose("confirm", [{"kind": "application", "ref": apps["Synthetic Test Org B"]}])
        self.apply(p1)
        self.assertEqual(self.code(lambda: self.apply(p2)), (409, "REVISION_MOVED"))
        self.assertEqual(self.authority.calls[-1], "abandon")
        self.assertEqual(self.code(lambda: self.propose("confirm", [{"kind": "application",
                                                                     "ref": apps["Synthetic Test Org B"]}])),
                         (409, "TARGET_ALREADY_CORRECTED"))

    def test_ingestion_between_review_and_approval_makes_the_approval_stale(self):
        apps = self.fixture()
        p = self.propose("dispute", [{"kind": "application", "ref": apps["Synthetic Org A"]}])
        self.intake(item("m-a3", "final_interview", "Synthetic Org A", "TEST_ONLY Engineer", "a@a.example.test"))
        self.assertEqual(self.code(lambda: self.apply(p)), (409, "STALE_TARGET"))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM world_correction")[0][0], 0)

    def test_a_failed_apply_rolls_back_completely(self):
        apps = self.fixture()
        for point in ("after_correction_row", "after_scopes", "after_beliefs", "after_audit"):
            p = self.propose("retract", [{"kind": "message", "ref": "m-c2"}])
            before = self.dump()

            def fail(at, point=point):
                if at == point:
                    raise RuntimeError("TEST_ONLY injected fault")

            with mock.patch.object(app, "_cc_fault", fail):
                with self.assertRaises(RuntimeError):
                    self.apply(p)
            self.assertEqual(self.dump(), before, point)
            self.assertEqual(self.authority.calls[-1], "abandon", point)
        self.apply(p)                                          # the same approval then completes
        self.assertEqual(next(x for x in app.career_applications() if x["id"] == apps["Synthetic Org C"])["stage"],
                         "applied")

    def test_scope_rows_are_append_only(self):
        self.correct("retract", [{"kind": "application", "ref": self.fixture()["Synthetic Test Org B"]}])
        conn = sqlite3.connect(self.db)
        try:
            for sql in ("DELETE FROM world_correction_scope", "DELETE FROM world_correction",
                        "UPDATE world_correction_scope SET state = 'CONFIRMED'"):
                with self.assertRaises(sqlite3.DatabaseError):
                    conn.execute(sql)
        finally:
            conn.close()


class NoRevival(Base):
    def test_a_disputed_application_stays_disputed_under_repeated_and_new_evidence(self):
        a = self.fixture()["Synthetic Org A"]
        self.correct("dispute", [{"kind": "application", "ref": a}])
        for _ in range(10):
            app.world_ingest_career()
        self.intake(item("m-a4", "offer", "Synthetic Org A", "TEST_ONLY Engineer", "a@a.example.test"))
        b = self.beliefs(a)
        self.assertEqual(b["status"]["lifecycle_state"], "CONFLICTED")
        self.assertEqual(b["status"]["value_json"], '"interview"')
        self.assertEqual(self.rows("SELECT COUNT(*) FROM world_belief_conflict WHERE belief_key = ? AND resolved_at"
                                   " IS NULL AND reason LIKE 'owner_disputed:%'",
                                   "career.application:%s:status" % a)[0][0], 1)
        view = next(x for x in app.career_applications() if x["id"] == a)
        self.assertEqual(view["correction"]["state"], "DISPUTED")
        world = app.os_world(entity_type="career.application", entity_id=str(a))
        self.assertEqual({w["predicate"]: (w["owner_correction"] or {}).get("state") for w in world["beliefs"]}
                         ["status"], "DISPUTED")

    def test_a_retracted_application_is_never_revived(self):
        b = self.fixture()["Synthetic Test Org B"]
        self.correct("retract", [{"kind": "application", "ref": b}])
        self.intake(item("m-b2", "interview", "Synthetic Test Org B", "TEST_ONLY Tester", "b@b.example.test"))
        for _ in range(10):
            app.world_ingest_career()
            app.world_ingest_from_events()
        self.assertTrue(all(v["lifecycle_state"] == "SUPERSEDED" for v in self.beliefs(b).values()))
        self.assertNotIn("Synthetic Test Org B", self.visible_companies())
        self.assertNotIn(b, [x["application_id"] for x in app.career_activity()])
        self.assertTrue(self.rows("SELECT 1 FROM world_belief_trace WHERE belief_key = ? AND reconciliation_reason"
                                  " = 'owner_correction_holds'", "career.application:%s:status" % b))
        held = self.rows("SELECT superseded FROM world_belief_evidence WHERE belief_key = ? ORDER BY id DESC LIMIT 1",
                         "career.application:%s:status" % b)
        self.assertEqual(held[0][0], 1)           # recorded, never reactivating
        self.assertEqual([x for x in app.os_world(entity_type="career.application")["beliefs"]
                          if x["entity_id"] == str(b)], [])

    def test_the_owner_memory_path_cannot_revive_a_retracted_career_belief(self):
        b = self.fixture()["Synthetic Test Org B"]
        self.correct("retract", [{"kind": "application", "ref": b}])
        app.submit_user_assertion("career.application", b, "status", "offer")     # any other writer
        self.assertEqual(self.beliefs(b)["status"]["lifecycle_state"], "SUPERSEDED")

    def test_a_restore_from_a_pre_correction_backup_is_detectable(self):
        # A restored DB without the correction would show the record again: the correction revision tells consumers.
        b = self.fixture()["Synthetic Test Org B"]
        self.assertEqual(app.get_world_correction_revision()["revision"], 0)
        self.correct("retract", [{"kind": "application", "ref": b}])
        self.assertEqual(app.get_world_correction_revision()["revision"], 1)

    def test_evidence_contradicting_an_owner_confirmation_becomes_a_conflict(self):
        a = self.fixture()["Synthetic Org A"]
        self.correct("confirm", [{"kind": "field", "ref": a, "field": "stage", "value": "interview"}])
        self.intake(item("m-a5", "rejected", "Synthetic Org A", "TEST_ONLY Engineer", "a@a.example.test"))
        status = self.beliefs(a)["status"]
        self.assertEqual((status["value_json"], status["epistemic_state"], status["lifecycle_state"]),
                         ('"interview"', "USER_ASSERTED", "CONFLICTED"))
        app.world_ingest_career()          # repetition of the owner's value never clears the owner conflict
        self.assertEqual(self.beliefs(a)["status"]["lifecycle_state"], "CONFLICTED")


class MixedEvidenceAndQuarantine(Base):
    def test_a_message_can_be_named_by_the_activity_it_produced(self):
        c = self.fixture()["Synthetic Org C"]
        latest = next(a for a in app.career_activity() if a["application_id"] == c)      # m-c2, the newest
        self.assertNotIn("source_message_id", latest)                                    # never shown to a view
        p = self.propose("quarantine", [{"kind": "message", "ref": "activity:%d" % latest["id"]}])
        self.assertEqual(p["document"]["targets"], [{"kind": "message", "ref": "m-c2"}])
        self.assertEqual(self.code(lambda: self.propose("quarantine", [{"kind": "message", "ref": "activity:999"}])),
                         (404, "UNKNOWN_TARGET"))

    def test_retracting_one_message_keeps_the_genuine_record(self):
        c = self.fixture()["Synthetic Org C"]
        self.assertEqual(next(x for x in app.career_applications() if x["id"] == c)["stage"], "offer")
        self.correct("retract", [{"kind": "message", "ref": "m-c2"}])
        view = next(x for x in app.career_applications() if x["id"] == c)
        self.assertEqual((view["stage"], view["activities"], view["correction"]["hidden_messages"]), ("applied", 1, 1))
        self.assertEqual(json.loads(self.beliefs(c)["status"]["value_json"]), "applied")
        self.assertEqual(self.beliefs(c)["status"]["lifecycle_state"], "ACTIVE")
        titles = [r["summary"] for r in app.memory_records()["records"] if r["entities"][0]["id"] == "application_%s" % c]
        self.assertEqual(titles, ["TEST_ONLY subject m-c1"])
        self.assertEqual(app.career_pipeline().get("offer"), None)
        app.world_ingest_career()          # the raw stored stage (offer) never comes back
        self.assertEqual(json.loads(self.beliefs(c)["status"]["value_json"]), "applied")

    def test_a_quarantined_message_is_refused_at_intake_and_counted(self):
        self.fixture()
        self.correct("quarantine", [{"kind": "message", "ref": "m-test-new"}])
        seen = app.career_intake_seen({"message_ids": ["m-test-new", "m-a1", "m-unseen"]},
                                      x_lilith_os_career_intake=TOKEN)
        self.assertEqual(seen, {"seen": ["m-a1", "m-test-new"], "quarantined": ["m-test-new"]})
        before = self.rows("SELECT COUNT(*) FROM career_activities")[0][0]
        out = app.career_intake({"items": [item("m-test-new"), item("m-real-new", company="Synthetic Org D")]},
                                x_lilith_os_career_intake=TOKEN)
        self.assertEqual((out["recorded"], out["quarantined"], out["duplicates"]), (1, 1, 0))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM career_activities")[0][0], before + 1)

    def test_quarantining_a_recorded_test_message_hides_its_application_everywhere(self):
        b = self.fixture()["Synthetic Test Org B"]
        self.correct("quarantine", [{"kind": "message", "ref": "m-b1"}])
        self.assertNotIn("Synthetic Test Org B", self.visible_companies())
        entities = {e["id"] for e in app.memory_entities()["entities"]}
        self.assertNotIn("application_%s" % b, entities)
        self.assertNotIn("Synthetic Test Org B", {e["label"] for e in app.memory_entities()["entities"]})
        self.assertTrue(all(v["lifecycle_state"] == "SUPERSEDED" for v in self.beliefs(b).values()))
        self.assertEqual(app.os_overview()["career"]["applications"], 2)


class RevokeAndNoDeletion(Base):
    def test_revoke_restores_and_nothing_is_ever_deleted(self):
        apps = self.fixture()
        crm_before = {t: self.rows("SELECT * FROM %s ORDER BY id" % t) for t in CRM}
        evidence_count = self.rows("SELECT COUNT(*) FROM world_belief_evidence")[0][0]
        b, c = apps["Synthetic Test Org B"], apps["Synthetic Org C"]
        r1 = self.correct("retract", [{"kind": "application", "ref": b}], n=1)
        r2 = self.correct("retract", [{"kind": "message", "ref": "m-c2"}], n=2)
        r3 = self.correct("dispute", [{"kind": "field", "ref": apps["Synthetic Org A"], "field": "role"}], n=3)
        for r, n in ((r1, 4), (r2, 5), (r3, 6)):
            self.correct("revoke", [{"kind": "correction", "ref": r["correction_id"]}], n=n)
        self.assertEqual({t: self.rows("SELECT * FROM %s ORDER BY id" % t) for t in CRM}, crm_before)
        self.assertGreaterEqual(self.rows("SELECT COUNT(*) FROM world_belief_evidence")[0][0], evidence_count)
        self.assertEqual(self.visible_companies(), {"Synthetic Org A", "Synthetic Test Org B", "Synthetic Org C"})
        self.assertEqual(json.loads(self.beliefs(c)["status"]["value_json"]), "offer")
        self.assertEqual({v["lifecycle_state"] for v in self.beliefs(b).values()}, {"ACTIVE"})
        a_role = self.beliefs(apps["Synthetic Org A"])["role"]
        self.assertEqual(a_role["lifecycle_state"], "ACTIVE")
        self.assertEqual(self.rows("SELECT COUNT(*) FROM world_correction_scope WHERE revoked_at IS NULL")[0][0], 0)
        self.assertEqual(app.get_world_correction_revision()["revision"], 6)
        self.assertEqual(self.code(lambda: self.propose("revoke", [{"kind": "correction", "ref": r1["correction_id"]}])),
                         (409, "TARGET_ALREADY_CORRECTED"))

    def test_no_correction_touches_forget_or_tombstones(self):
        apps = self.fixture()
        tables_before = {r[0] for r in self.rows("SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.correct("retract", [{"kind": "application", "ref": apps["Synthetic Test Org B"]}])
        created = {r[0] for r in self.rows("SELECT name FROM sqlite_master WHERE type = 'table'")} - tables_before
        self.assertTrue(all(t.startswith("world_correction") for t in created), created)
        self.assertFalse(any("tomb" in t or "forget" in t or "erasure" in t for t in created))


class Propagation(Base):
    def test_learning_and_notifications_skip_hidden_records_without_stalling(self):
        apps = self.fixture()
        self.correct("retract", [{"kind": "application", "ref": apps["Synthetic Test Org B"]}])
        rows = app.learning_career_events(after=0, limit=10, x_lilith_os_learning_read=LEARN_TOKEN)["rows"]
        self.assertNotIn(apps["Synthetic Test Org B"], [r["entity_id"] for r in rows])
        self.assertEqual(len(rows), 4)
        one = app.learning_career_events(after=2, limit=1, x_lilith_os_learning_read=LEARN_TOKEN)["rows"]
        self.assertEqual(one[0]["id"], 4)                     # event 3 (the hidden one) is passed over
        pending = app.career_notifications_pending(x_lilith_os_career_notify=NOTIFY_TOKEN)["notifications"]
        self.assertNotIn(apps["Synthetic Test Org B"], [n["application_id"] for n in pending])

    def test_the_dry_run_names_every_consumer_and_changes_nothing(self):
        apps = self.fixture()
        before = self.dump()
        p = self.propose("retract", [{"kind": "message", "ref": "m-c2"}])
        preview = p["preview"][0]
        self.assertEqual(preview["application_id"], apps["Synthetic Org C"])
        self.assertEqual((preview["before"]["values"]["stage"], preview["after"]["values"]["stage"]),
                         ("offer", "applied"))
        self.assertEqual(set(preview["consumers"]), {"career", "archive_records", "atlas_timeline", "world_model",
                                                     "router_grounding", "learning"})
        self.assertEqual([line for line in self.dump() if line not in before and "world_correction_proposal" not in line
                          and "sqlite_sequence" not in line and "CREATE" not in line], [])

    def test_the_frozen_action_matches_the_typed_contract(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from lilith_memory import career_correction as CC
        p = self.propose("retract", [{"kind": "application", "ref": self.fixture()["Synthetic Test Org B"]}])
        typed = CC.from_wire(p["action"])
        self.assertEqual(typed.action_digest, p["action_digest"])
        self.assertEqual((CC.CAREER_CORRECTION_PURPOSE, CC.CAREER_CORRECTION_IDENTITY, CC.CAREER_CORRECTION_VALUE_SCHEMA),
                         (app.CC_PURPOSE, app.CC_IDENTITY, app.CC_VALUE_SCHEMA))


if __name__ == "__main__":
    unittest.main()
