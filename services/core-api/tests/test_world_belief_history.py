# -*- coding: utf-8 -*-
"""CI2 remediation PR-4: read-only belief history on GET /os/world/{key}?history=1. TEST_ONLY; synthetic; throwaway DBs.

History says how a belief came to hold its value (earlier values with epistemic state and source class, and the
reconciliation trace) without reviving anything the owner hid, and reading it writes nothing. The router's read
credential gains no new route: /os/world/{key} was already in its scope.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import app  # noqa: E402
from test_career_corrections import Base  # noqa: E402

ROUTER_READ = frozenset({
    ("GET", "/os/world"), ("GET", "/os/world/{key}"), ("GET", "/os/tasks"), ("GET", "/os/drafts"),
    ("GET", "/os/goals"), ("GET", "/os/goals/focus"), ("GET", "/career/applications"), ("GET", "/os/owner-memory"),
})


class BeliefHistory(Base):
    def key(self, app_id, pred):
        return "career.application:%s:%s" % (app_id, pred)

    def read(self, key, history=1):
        before = self.dump()
        out = app.os_world_key(key, history=history)
        self.assertEqual(self.dump(), before, "a history read wrote to the database")
        return out

    def test_without_the_flag_the_response_is_unchanged(self):
        a = self.fixture()["Synthetic Org A"]
        self.assertNotIn("history", self.read(self.key(a, "company"), history=0))

    def test_an_owner_confirmation_keeps_the_received_value_as_history(self):
        a = self.fixture()["Synthetic Org A"]
        self.correct("confirm", [{"kind": "field", "ref": a, "field": "company",
                                  "value": "Synthetic Confirmed Employer"}])
        out = self.read(self.key(a, "company"))
        self.assertEqual((out["value"], out["epistemic_state"]), ("Synthetic Confirmed Employer", "USER_ASSERTED"))
        h = out["history"]
        received = [v for v in h["values"] if v["value"] == "Synthetic Org A"]
        self.assertTrue(received)
        self.assertTrue(all(not v["current"] for v in received))
        self.assertEqual(h["values"][-1]["value"], "Synthetic Confirmed Employer")
        self.assertTrue(h["values"][-1]["current"])
        self.assertEqual(h["values"][-1]["source_class"], "OWNER_CONFIRMATION")
        self.assertEqual(h["trace"][-1]["new_epistemic"], "USER_ASSERTED")
        self.assertTrue(h["trace"][-1]["reason"].startswith("owner_confirmed:"))
        self.assertIsNone(h["withheld"])

    def test_a_retracted_field_has_no_history(self):
        a = self.fixture()["Synthetic Org A"]
        self.correct("retract", [{"kind": "field", "ref": a, "field": "company"}])
        h = self.read(self.key(a, "company"))["history"]
        self.assertEqual(h, {"withheld": "owner_retracted", "values": [], "trace": []})

    def test_evidence_from_a_retracted_message_is_left_out(self):
        c = self.fixture()["Synthetic Org C"]
        before = [v["value"] for v in self.read(self.key(c, "status"))["history"]["values"]]
        self.assertIn("offer", before)
        self.correct("retract", [{"kind": "message", "ref": "m-c2"}])
        h = self.read(self.key(c, "status"))["history"]
        self.assertNotIn("offer", [v["value"] for v in h["values"]])
        self.assertGreaterEqual(h["withheld"], 1)

    def test_the_router_scope_is_unchanged(self):
        self.assertEqual(app.CLIENT_SCOPES["router-read"][1], ROUTER_READ)


if __name__ == "__main__":
    unittest.main()
