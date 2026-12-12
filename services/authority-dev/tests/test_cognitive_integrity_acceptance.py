"""Cognitive Integrity integrated acceptance (CI-1..CI-5, ADR-0017): one complete workflow. TEST_ONLY; synthetic.

One synthetic career email goes all the way through, in order:

  1. receive    the real ingest runner (`career_ingest_api.run`) with a synthetic mailbox and classifier submits it
                through the real intake client into the real Core API (`app.py`);
  2. interpret  the classifier's reading is recorded as an interpretation (INFERRED), the email itself as received;
  3. display    Career, Beliefs (World Model), the Memory Archive records and the Atlas entities all show it;
  4. propose    LILITH, through the owner-memory-propose client scope, proposes "this was a test email" for the
                message (named by its activity, never by a mailbox id); the dry run names every consumer;
  5. approve    the owner approves with the existing K-ROOT DEV signer and the synthetic owner authenticator: the
                `test_first_memory_dev_vertical` harness (real signer core, real root bridge, synthetic K-ROOT host),
                verified by `career_correction_authority.CareerCorrectionAuthorityV1`, single use (RESERVE/CONFIRM);
  6. propagate  Career, Beliefs, Archive, Atlas, the router's World-Model grounding (its governed read and its policy
                rule), the learning feed and the notification sender no longer carry the wrong interpretation, and
                nothing was deleted;
  7. no revival the same message, delivered again, is never classified or recorded, so the wrong interpretation
                cannot come back.

Nothing contacts DEV, PROD, Gmail or a model. With LILITH_CI_ACCEPTANCE_OUT set, the step results (no row content
beyond the synthetic labels) are written there as JSON for the acceptance record.
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

import test_career_correction_signer as S
import test_first_memory_dev_vertical as V
from test_first_memory_dev_vertical import X

CT, app = S.CT, S.app
REPO = V.ROOT
sys.path.insert(0, str(REPO / "deploy/prod/career"))
sys.path.insert(0, str(REPO / "deploy/prod"))
try:                                    # the Core API and the router policy need the Core API requirements
    import career_ingest_api as INGEST
    import test_career_intake_client as IC
    from lilith_router import world_context as ROUTER
except ModuleNotFoundError:             # pragma: no cover - a host without fastapi
    INGEST = IC = ROUTER = None

COMPANY = "Synthetic Acceptance Org"
ROLE = "TEST_ONLY Platform Engineer"
MESSAGE = "m-acceptance-test-1"
NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)


def _interpreting_classifier(ext):
    """A synthetic classifier that reads the test email as a genuine interview (the wrong interpretation)."""
    def classify(message):
        ext.classified.append(message["message_id"])
        return {"decision": "career", "company": COMPANY, "domain": "acceptance.example.test", "role": ROLE,
                "stage": "interview", "recruiter_name": "Synthetic Recruiter", "confidence": 0.91,
                "source": "lilith", "model_calls": 1}
    return classify


@unittest.skipUnless(X.POSIX and CT is not None and INGEST is not None,
                     "ownership and modes are POSIX; the Core API needs its requirements")
class CognitiveIntegrityAcceptance(unittest.TestCase):
    _S = S.CareerCorrectionSignerTests                       # the signer harness and the Core API fixture
    setUp = _S.setUp
    copy_db = staticmethod(_S.copy_db)
    forget_first_interaction, register_owner = _S.forget_first_interaction, _S.register_owner
    set_config, make_core, record_ledger_advance = _S.set_config, _S.make_core, _S.record_ledger_advance
    paths, host, owner_signs, journal_ops = _S.paths, _S.host, _S.owner_signs, _S.journal_ops
    approve, apply, use_status = _S.approve, _S.apply, _S.use_status
    code, dump, rows, visible_companies = _S.code, _S.dump, _S.rows, _S.visible_companies
    beliefs = CT.Base.beliefs if CT is not None else None

    def record(self, step, check, ok, observed=""):
        self.results.append({"step": step, "check": check, "ok": bool(ok), "observed": observed})
        self.assertTrue(ok, "%s: %s (%s)" % (step, check, observed))

    def ingest(self, ext):
        client = IC.client_mod.CareerIntakeClient(token=IC.TOKEN, api="http://127.0.0.1:8765",
                                                  post=lambda u, b, h: IC.handler_post(u, b, h))
        lines = []
        result = INGEST.run(ext, client, now=NOW, out=lines.append)
        app.world_ingest_from_events()
        return result

    def views(self, app_id):
        """What each consumer sees of the application."""
        records = [r for r in app.memory_records()["records"] if COMPANY in json.dumps(r)]
        atlas = app.memory_entities()
        world = app.os_world(entity_type="career.application", entity_id=str(app_id))["beliefs"]
        learning = app.learning_career_events(after=0, limit=app.LEARNING_MAX_BATCH,
                                              x_lilith_os_learning_read=CT.LEARN_TOKEN)["rows"]
        notify = app.career_notifications_pending(x_lilith_os_career_notify=CT.NOTIFY_TOKEN)["notifications"]
        return {
            "career": COMPANY in self.visible_companies(),
            "pipeline": COMPANY in json.dumps(app.career_pipeline()),
            "beliefs": sorted(b["predicate"] for b in world),
            "archive": len(records),
            "atlas": "application_%s" % app_id in {e["id"] for e in atlas["entities"]},
            "atlas_label": COMPANY in {e.get("label") for e in atlas["entities"]},
            "learning": app_id in [r.get("entity_id") for r in learning],
            "notify": app_id in [n.get("application_id") for n in notify],
            "overview": app.os_overview()["career"]["applications"],
        }

    def test_one_synthetic_email_from_receipt_to_corrected_knowledge(self):
        self.results, completed = [], False
        try:
            # 1. receive -------------------------------------------------------------------------------------
            ext = IC.fake_extractor([IC.message(MESSAGE, subject="TEST_ONLY interview invitation",
                                                sender="Synthetic Recruiter <hr@acceptance.example.test>")])
            ext.classify = _interpreting_classifier(ext)
            first = self.ingest(ext)
            self.record("1 receive", "the email is classified once and recorded once",
                        ext.classified == [MESSAGE] and first["counts"]["career"] == 1, first["counts"])
            app_id = next(a["id"] for a in app.career_applications() if a["company"] == COMPANY)

            # 2. interpret -----------------------------------------------------------------------------------
            beliefs = self.beliefs(app_id)
            states = {p: beliefs[p]["epistemic_state"] for p in ("status", "role", "company")}
            self.record("2 interpret", "stage, role and company are interpretations (INFERRED)",
                        states == {p: "INFERRED" for p in states}, states)
            labels = next(a for a in app.career_applications() if a["id"] == app_id)["correction"]["labels"]
            self.record("2 interpret", "Career labels them interpreted", set(labels.values()) == {"interpreted"},
                        labels)
            activity = app.career_activity()[0]                            # the one email received
            self.record("2 interpret", "the email is received, its type interpreted",
                        (activity["knowledge"]["message"], activity["knowledge"]["activity_type"])
                        == ("received", "interpreted")
                        and {f["label"] for f in activity["knowledge"]["fields"].values()} == {"interpreted"},
                        activity["knowledge"])

            # 3. display -------------------------------------------------------------------------------------
            before = self.views(app_id)
            self.record("3 display", "Career, Beliefs, Archive and Atlas show the interpretation",
                        before["career"] and {"status", "role", "company"} <= set(before["beliefs"])
                        and before["archive"] >= 1 and before["atlas"], before)
            crm_before = {t: self.rows("SELECT * FROM %s ORDER BY id" % t) for t in CT.CRM}

            # 4. propose (LILITH proposes; the owner decides) ------------------------------------------------
            activity_id = self.rows("SELECT id FROM career_activities WHERE source_message_id = ?", MESSAGE)[0][0]
            proposal = CT.Base.propose(self, "quarantine", [{"kind": "message", "ref": "activity:%d" % activity_id}],
                                       client=CT.OWNER_TOKEN)
            self.record("4 propose", "an agent's proposal is pending, names the message, and dry-runs every view",
                        proposal["status"] == "PENDING"
                        and proposal["document"]["targets"] == [{"kind": "message", "ref": MESSAGE}]
                        and set(proposal["preview"][0]["consumers"]) == {
                            "career", "archive_records", "atlas_timeline", "world_model", "router_grounding",
                            "learning"},
                        proposal["status"])
            tokens = (app._request_client.set((CT.OWNER_TOKEN, None)),
                      app._request_route.set(("POST", "/os/world/corrections/apply")))
            try:
                status, _ = self.code(lambda: app.post_world_correction_apply(
                    {"proposal_id": proposal["proposal_id"], "approval": {}}, x_lilith_os_write=None))
            finally:
                app._request_route.reset(tokens[1])
                app._request_client.reset(tokens[0])
            self.record("4 propose", "the agent's credential cannot apply it", status == 403, status)

            # 5. approve (the owner, with the existing K-ROOT DEV signer) ------------------------------------
            approval, issued = self.approve(proposal)
            self.record("5 approve", "the signer issues owner evidence for exactly this proposal",
                        approval is not None, issued.get("status"))
            applied = self.apply(proposal, approval)
            self.record("5 approve", "the correction applies once, confirmed by the signer's single-use ledger",
                        applied["authority_confirmed"] and self.use_status(approval) == "CONSUMED"
                        and self.journal_ops() == ["GENESIS", "PREPARE", "CONSUME", "ISSUE", "RESERVE", "CONFIRM"],
                        self.journal_ops())

            # 6. propagate -----------------------------------------------------------------------------------
            after = self.views(app_id)
            self.record("6 propagate", "Career, pipeline and overview no longer show it",
                        not after["career"] and not after["pipeline"]
                        and after["overview"] == before["overview"] - 1, after)
            self.record("6 propagate", "Beliefs: no active interpretation remains (all superseded)",
                        after["beliefs"] == []
                        and all(b["lifecycle_state"] == "SUPERSEDED" for b in self.beliefs(app_id).values()),
                        after["beliefs"])
            self.record("6 propagate", "Archive and Atlas no longer carry it",
                        after["archive"] == 0 and not after["atlas"] and not after["atlas_label"], after)
            self.record("6 propagate", "learning and notification consumers skip it",
                        not after["learning"] and not after["notify"], after)
            grounding = app.os_world(entity_type="career.application", entity_id=str(app_id))
            self.record("6 propagate", "router grounding: the governed read returns nothing to assert, and the "
                        "policy forbids reviving it from raw sources",
                        grounding["beliefs"] == [] and ROUTER._OWNER_CORRECTION_RULE in ROUTER._LEGACY.FALLBACK_POLICY,
                        grounding["meta"]["correction_revision"])
            self.record("6 propagate", "nothing was deleted (CRM rows identical)",
                        {t: self.rows("SELECT * FROM %s ORDER BY id" % t) for t in CT.CRM} == crm_before)

            # 7. no revival ----------------------------------------------------------------------------------
            ext.classified.clear()
            again = self.ingest(ext)
            resent = CT.item(MESSAGE, "offer", COMPANY, ROLE, "hr@acceptance.example.test")
            direct = app.career_intake({"items": [resent]}, x_lilith_os_career_intake=CT.TOKEN)
            app.world_ingest_from_events()
            self.record("7 no revival", "the ingest runner skips the quarantined email before classification",
                        ext.classified == [] and again["counts"]["intake_quarantine"] == 1, again["counts"])
            self.record("7 no revival", "intake refuses it even when submitted directly",
                        direct["recorded"] == 0 and direct["quarantined"] == 1, direct)
            self.record("7 no revival", "every view still shows the correction",
                        self.views(app_id) == after and self.beliefs(app_id)["status"]["lifecycle_state"]
                        == "SUPERSEDED", self.views(app_id))
            completed = True
        finally:
            out = os.environ.get("LILITH_CI_ACCEPTANCE_OUT")
            if out:
                Path(out).write_text(json.dumps({"acceptance": "COGNITIVE_INTEGRITY_SYNTHETIC",
                                                 "passed": completed and all(r["ok"] for r in self.results),
                                                 "steps": self.results}, indent=1, sort_keys=True, default=str) + "\n",
                                     encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
