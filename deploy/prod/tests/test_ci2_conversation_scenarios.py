"""CI2 remediation: scripted whole conversations with subject and knowledge live (TEST_ONLY; synthetic; offline).

Each scenario is a sequence of (message, expected route, expected subject method, expected subject kind). None of the
messages is a production question; several are deliberately phrased in ways no other test uses. The checks run on
the router's own output and its telemetry, so they hold whichever model answers.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ci2_harness import FakeCore, Router, belief, default_world  # noqa: E402

ANY = object()

SCENARIOS = {
    "career follow-ups, a casual aside, then a different domain": [
        ("so who's the interview actually with?", "cognitive", "role", "career.application"),
        ("ok and how sure are you about that one", "knowledge", "carried", "career.application"),
        ("was it always that company?", "knowledge", "carried", "career.application"),
        ("lol ok. long day today", "social", "none", None),
        ("is the herb bed doing ok?", "cognitive", "explicit", "project.garden"),
        ("how do you know that", "knowledge", "carried", "project.garden"),
    ],
    "explicit switch clears the subject; a date picks it back up": [
        ("tell me what you know about application 7", "cognitive", "explicit", "career.application"),
        ("anyway, totally different question: what should I cook tonight?", ANY, "switched", None),
        ("where did that come from?", ANY, "none", None),
        ("what's on for the 14th of March?", "cognitive", "date", "career.application"),
    ],
    "a historical name resolves to the corrected entity": [
        ("any news from Synthetic Message Sender Org?", "cognitive", "history", "career.application"),
        ("is that the same as before or did it change?", "knowledge", "carried", "career.application"),
    ],
    "a trip, a pronoun, then an attribute of something else": [
        ("which hotel did we book for the Lisbon trip?", "cognitive", "role", "travel.trip"),
        ("and when do we leave for it?", "cognitive", "carried", "travel.trip"),
        ("and the interview?", "cognitive", "role", "career.application"),
    ],
}


class Scenarios(unittest.TestCase):
    def run_scenario(self, turns, world=None):
        r = Router(core=FakeCore(world=world), subject_mode="live", knowledge_mode="live")
        r.gi._subject.STORE.clear()
        self.addCleanup(r.close)
        for msg, route, method, kind in turns:
            res = r.turn(msg) or {}
            g = r.last_grounding()
            with self.subTest(msg=msg):
                if route is not ANY:
                    self.assertEqual(res.get("mode"), route)
                self.assertEqual(g["subject"]["method"], method)
                self.assertEqual(g["subject"]["kind"], kind)
                # an unrelated Executive goal never drives a turn that has a subject
                if kind:
                    self.assertNotIn("Prepare a follow-up for application 2", str(res))
                    self.assertFalse((g.get("executive") or {}).get("selected", False))
        self.assertEqual(r.core.writes(), [])
        self.assertTrue(all(r.W._path_allowed(p) for _, p in r.core.requests))
        return r

    def test_scenarios(self):
        for name, turns in SCENARIOS.items():
            with self.subTest(scenario=name):
                self.run_scenario(turns)

    def test_ambiguity_then_resolution_by_the_owner(self):
        world = default_world()
        world["beliefs"].append(belief("career.application", 9, "interview_at", "2031-04-02T10:00:00Z", "OBSERVED"))
        r = self.run_scenario([
            ("when's the interview again?", "clarify", "ambiguous", None),
            ("the one with Synthetic Other Employer", ANY, "name", "career.application"),
            ("and how confident are you in that date?", "knowledge", "carried", "career.application"),
        ], world)
        self.assertEqual(r.turn_records()[0]["grounding"]["route"][-1],
                         {"lane": "subject", "outcome": "clarify", "reason": "ambiguous:2"})


if __name__ == "__main__":
    unittest.main()
