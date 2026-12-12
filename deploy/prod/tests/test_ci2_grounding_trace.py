"""CI2 remediation PR-2: per-turn grounding telemetry. TEST_ONLY; synthetic data; offline (ci2_harness.FakeCore).

What is checked
- the turn record names the resolved subject and method, the route and fallbacks, every World-Model read (scope and
  correction revision), the beliefs put into the context (pseudonym, type, predicate, epistemic state), each context
  section (included, size, truncated), Executive selection and why, and the context source categories;
- it states inclusion only (`model_use: "not_observed"`), and it agrees with what the lanes actually received;
- privacy: no message text, belief value, entity id, goal title or raw belief key reaches the log; identifiers are
  keyed pseudonyms that the owner can resolve with the local key and nobody can without it; no weaker digest is
  substituted when the key is unusable;
- telemetry changes nothing: with every telemetry call failing, each turn routes and grounds exactly the same;
- retention: the record rides on the existing turn line of decisions.log; the only new file is the key.
"""
import json
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ci2_harness import FakeCore, Router, default_world  # noqa: E402

TURNS = ("What do you know about application 7?",
         "How confident are you about that?",
         "hey, how's your day going :)",
         "Is the herb bed planted yet?",
         "Which applications are waiting on me?")


def strip_volatile(result):
    return json.loads(json.dumps(result, sort_keys=True, default=str)) if result else result


class Telemetry(unittest.TestCase):
    def setUp(self):
        self.r = Router()
        self.addCleanup(self.r.close)

    def test_an_explicit_subject_turn_is_fully_described(self):
        self.r.turn("What do you know about application 7?")
        g = self.r.last_grounding()
        self.assertEqual((g["schema"], g["model_use"]), (1, "not_observed"))
        self.assertEqual((g["subject"]["kind"], g["subject"]["method"]), ("career.application", "explicit_number"))
        self.assertRegex(g["subject"]["ref"], r"^s\.[0-9a-f]{16}$")
        self.assertEqual(g["route"][0], {"lane": "cognitive", "outcome": "live", "reason": "belief"})
        self.assertEqual(g["world_reads"], [{"scope": "entity", "ok": True, "beliefs": 5, "correction_revision": 2}])
        b = g["beliefs"]
        self.assertEqual((b["available"], b["shown"], b["focus"], b["pseudonyms"]), (5, 5, "explicit_entity", "hmac"))
        self.assertEqual({i["predicate"] for i in b["items"]}, {"company", "role", "status", "interview_at", "genuine"})
        self.assertIn({"ref": mock.ANY, "entity_type": "career.application", "predicate": "company",
                       "epistemic": "USER_ASSERTED", "lifecycle": "ACTIVE"}, b["items"])
        sect = g["sections"][0]
        self.assertEqual((sect["name"], sect["included"], sect["truncated"]), ("world_grounding", True, False))
        self.assertEqual(sect["chars"], g["context_chars"])
        self.assertRegex(g["context_mac"], r"^c\.[0-9a-f]{16}$")
        self.assertEqual(g["sources"], ["world_model"])

    def test_the_owner_can_resolve_pseudonyms_with_the_local_key_only(self):
        self.r.turn("What do you know about application 7?")
        g = self.r.last_grounding()
        gt = self.r.gi._gt
        keys = [b["key"] for b in default_world()["beliefs"]]
        resolved = gt.resolve([i["ref"] for i in g["beliefs"]["items"]] + [g["subject"]["ref"]],
                              keys + ["career.application:7"])
        self.assertEqual(resolved[g["subject"]["ref"]], "career.application:7")
        self.assertTrue(all(v.startswith("career.application:7:") for k, v in resolved.items()
                            if k.startswith("b.")))
        self.assertEqual(len(resolved), 6)
        other = os.urandom(32)
        self.assertEqual(gt.resolve([g["subject"]["ref"]], ["career.application:7"], key=other), {})

    def test_the_record_matches_what_the_reasoning_lane_received(self):
        self.r.turn("What do you know about application 7?")
        self.r.turn("How confident are you about that?")
        g = self.r.last_grounding()
        ri = self.r.reasoning_inputs[-1]
        self.assertEqual(g["route"][0]["lane"], "reasoning")
        self.assertEqual(g["beliefs"]["shown"], len(ri["relevantBeliefs"]))
        gt = self.r.gi._gt
        self.assertEqual([i["ref"] for i in g["beliefs"]["items"]],
                         [gt.pseudonym(x["key"]) for x in ri["relevantBeliefs"]])
        self.assertEqual(g["executive"]["in_context"], bool(ri.get("currentFocus")))
        if g["executive"]["selected"]:
            self.assertEqual(g["executive"]["why"], ri.get("workspaceSelectionReason"))

    def test_a_casual_turn_names_its_sources_and_no_world_read(self):
        self.r.turn("hey, how's your day going :)")
        g = self.r.last_grounding()
        self.assertNotIn("world_reads", g)
        self.assertIn({"lane": "social", "outcome": "groq_lean", "reason": None}, g["route"])
        self.assertEqual(g["sources"], ["persona", "personal_profile", "recent_turns"])

    def test_truncation_is_recorded(self):
        with mock.patch.object(self.r.W, "MAX_GROUNDING_CHARS", 400):
            self.r.turn("What do you know about application 7?")
        g = self.r.last_grounding()
        self.assertTrue(g["truncated"])
        self.assertTrue(g["sections"][0]["truncated"])
        self.assertEqual(g["context_chars"], 400)

    def test_a_grounding_failure_is_a_recorded_fallback(self):
        with mock.patch.object(self.r.W, "build_grounding", side_effect=RuntimeError("synthetic")):
            self.r.turn("What do you know about application 7?")
        self.assertIn({"lane": "cognitive", "reason": "grounding_unavailable"}, self.r.last_grounding()["fallbacks"])


class Privacy(unittest.TestCase):
    def setUp(self):
        self.r = Router()
        self.addCleanup(self.r.close)

    def test_no_text_value_id_or_raw_key_reaches_the_log(self):
        for t in TURNS:
            self.r.turn(t)
        log = self.r.log.read_text(encoding="utf-8")
        forbidden = set(TURNS)
        for b in default_world()["beliefs"]:
            forbidden.add(b["key"])
            if isinstance(b["value"], str):
                forbidden.add(b["value"])
            for h in b.get("history") or []:
                forbidden.add(h["value"])
        forbidden |= {"Prepare a follow-up for application 2", "Decide on the offer", "g.synthetic-focus",
                      "herb-bed", "lisbon-2031", "wco.synthetic7"}
        leaked = sorted(s for s in forbidden if json.dumps(s)[1:-1] in log and (len(s) > 12 or json.dumps(s) in log))
        self.assertEqual(leaked, [])
        self.assertIsNone(re.search(r"career\.application[:/]\d", log))
        for rec in self.r.turn_records():
            self.assertIn("grounding", rec)

    def test_an_unusable_key_omits_pseudonyms_and_never_falls_back_to_a_plain_hash(self):
        keyfile = self.r.log.with_name("telemetry.key")
        keyfile.write_bytes(b"short")
        self.r.gi._gt._KEY_CACHE.clear()
        self.r.turn("What do you know about application 7?")
        g = self.r.last_grounding()
        self.assertEqual(g["beliefs"]["pseudonyms"], "unavailable")
        self.assertTrue(all(i["ref"] is None for i in g["beliefs"]["items"]))
        self.assertIsNone(g["subject"]["ref"])
        self.assertNotIn("context_mac", g)

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_the_key_is_private_to_its_owner(self):
        self.r.turn("What do you know about application 7?")
        self.assertEqual(os.stat(self.r.log.with_name("telemetry.key")).st_mode & 0o777, 0o600)

    def test_retention_is_the_existing_decision_log(self):
        for t in TURNS:
            self.r.turn(t)
        self.assertEqual(sorted(p.name for p in self.r.log.parent.iterdir()), ["decisions.log", "telemetry.key"])


class NoBehaviourChange(unittest.TestCase):
    """Every telemetry call failing leaves every turn exactly as it was (routing, grounding text, reads)."""

    def run_all(self, broken):
        core = FakeCore()
        r = Router(core=core)
        try:
            if broken:
                for name in ("note_subject", "note_route", "note_fallback", "note_world_read", "note_beliefs",
                             "note_section", "note_context_text", "note_executive", "note_sources", "begin",
                             "summary"):
                    setattr(r.gi._gt, name, mock.Mock(side_effect=RuntimeError("telemetry down")))
            out = [strip_volatile(r.turn(t)) for t in TURNS]
            return out, [x for x in core.requests], [x.get("mode") for x in out if x], r.reasoning_inputs
        finally:
            r.close()

    def test_routing_and_grounding_are_identical_with_telemetry_failing(self):
        ok, broken = self.run_all(False), self.run_all(True)
        self.assertEqual(ok[0], broken[0])
        self.assertEqual(ok[1], broken[1])
        strip = lambda ris: [{k: v for k, v in ri.items() if k not in ("correlationId", "timestamp")} for ri in ris]
        self.assertEqual(strip(ok[3]), strip(broken[3]))

    def test_nothing_is_written_to_the_core_api(self):
        core = FakeCore()
        r = Router(core=core)
        try:
            for t in TURNS:
                r.turn(t)
        finally:
            r.close()
        self.assertEqual(core.writes(), [])


if __name__ == "__main__":
    unittest.main()
