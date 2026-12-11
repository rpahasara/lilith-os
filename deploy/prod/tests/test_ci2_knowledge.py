"""CI2 remediation PR-4: provenance-aware conversational knowledge. TEST_ONLY; synthetic; offline.

- confidence / source / history / correction / verification questions about the conversational subject reach the
  grounded knowledge path (never the tool-less reasoning lane or the lean route), including paraphrases;
- the context keeps canonical knowledge, owner assertions, interpretations, observations, verified items, history,
  personal notes and external research apart; an owner assertion is never called verified; owner confirmation
  outranks older interpretations while the history stays visible; what the owner hid stays hidden;
- authorization regression: exactly one new read shape (`/os/world/<type>:<id>:<predicate>?history=1`), never an
  owner-context belief, no encoded characters, no other query, no other route; nothing is ever written.
"""
import copy
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lilith_router"))
import knowledge as K  # noqa: E402
from ci2_harness import FakeCore, Router, belief, default_world  # noqa: E402

KNOWLEDGE_FOLLOWUPS = ("How confident are you about that?", "where did that come from?", "how do you know that?",
                       "what's that based on?", "how reliable is that info?", "Has that changed at all?",
                       "was that always the case, or did it change?", "did I confirm that?", "is that verified?",
                       "what did the original message say about it?")


class Intent(unittest.TestCase):
    def test_paraphrases_are_knowledge_questions(self):
        for m in KNOWLEDGE_FOLLOWUPS:
            with self.subTest(m=m):
                self.assertTrue(K.knowledge_intent(m))

    def test_ordinary_messages_are_not(self):
        for m in ("hey, how's your day going :)", "When is the interview?", "Which company is it with?",
                  "Draft a follow-up email", "What's the hotel called?", "I'm tired today"):
            with self.subTest(m=m):
                self.assertEqual(K.knowledge_intent(m), [])

    def test_owner_assertions_are_never_rendered_as_verified(self):
        line = K.canonical_line(belief("x.y", 1, "p", "v", "USER_ASSERTED"))
        self.assertIn("OWNER ASSERTION", line)
        self.assertIn("not independently verified", line)
        self.assertNotIn("VERIFIED:", line)
        self.assertIn("VERIFIED: checked against an external reference",
                      K.canonical_line(belief("x.y", 1, "p", "v", "VERIFIED")))


class Authorization(unittest.TestCase):
    """The router's read allowlist gains one exact shape; nothing else is reachable through it."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from lilith_router import world_context as W
        cls.W = W

    def test_the_new_shape_and_nothing_near_it(self):
        ok = ("/os/world/career.application:7:company?history=1", "/os/world/travel.trip:lisbon-2031:hotel?history=1",
              "/os/world/project.garden:herb-bed:status?history=1")
        refused = ("/os/world/owner:x:y?history=1", "/os/world/owner.memory:x:y?history=1",
                   "/os/world/career.application:7:company", "/os/world/career.application:7:company?history=0",
                   "/os/world/career.application:7:company?history=1&x=1", "/os/world/corrections/review",
                   "/os/world/corrections/revision", "/os/world/corrections/proposals/p.1",
                   "/os/world/career.application%3A7%3Acompany?history=1", "/os/world/a:..%2F..:b?history=1",
                   "/os/world/a:../x:b?history=1", "/os/world/Career.application:7:company?history=1",
                   "/os/world/a:.hidden:b?history=1", "/os/world/a:7:B?history=1", "/os/world/a:7:b?history=1#x",
                   "/os/world/a:7?history=1", "/os/owner-memory", "/memory/records", "/os/world/a:7:b/x?history=1")
        for p in ok:
            self.assertTrue(self.W._path_allowed(p), p)
        for p in refused:
            self.assertFalse(self.W._path_allowed(p), p)
        self.assertIsNone(self.W.belief_history_path("owner:pref:tea"))
        self.assertIsNone(self.W.belief_history_path("career.application:7/../x:company"))

    def test_the_rest_of_the_allowlist_is_unchanged(self):
        patterns = [p.pattern for p in self.W.READ_ALLOWLIST]
        self.assertEqual(patterns[-1], self.W.BELIEF_HISTORY_PATH)
        self.assertEqual(len(patterns), 10)


def subject_router(world=None, knowledge_mode="live"):
    r = Router(core=FakeCore(world=world), subject_mode="live", knowledge_mode=knowledge_mode)
    r.gi._subject.STORE.clear()
    return r


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.r = subject_router()
        self.addCleanup(self.r.close)

    def test_knowledge_follow_ups_take_the_grounded_knowledge_path(self):
        self.r.turn("Which company is the interview with?")
        for m in KNOWLEDGE_FOLLOWUPS:
            with self.subTest(m=m):
                n = len(self.r.reasoning_inputs)
                res = self.r.turn(m)
                self.assertEqual(res["mode"], "knowledge")
                self.assertTrue(res["force_rebuild"])
                self.assertNotIn("final_response", res)                 # the full agent answers, grounded
                self.assertEqual(len(self.r.reasoning_inputs), n)        # never the tool-less reasoning lane
                self.assertEqual(self.r.lean_calls, [])                  # never the lean route
                self.assertIn("KNOWLEDGE QUESTION about application", res["combined_ephemeral"])

    def test_sources_are_kept_apart_and_the_owner_confirmation_leads_without_erasing_history(self):
        self.r.turn("Which company is the interview with?")
        ce = self.r.turn("Has that changed at all?")["combined_ephemeral"]
        sections = [ce.index(s) for s in ("1. CANONICAL KNOWLEDGE", "2. HISTORY", "3. PERSONAL NOTES",
                                          "4. EXTERNAL RESEARCH", "RULES FOR THIS ANSWER")]
        self.assertEqual(sections, sorted(sections))
        canonical = ce[sections[0]:sections[1]]
        self.assertIn("company = Synthetic Confirmed Employer - OWNER ASSERTION", canonical)
        self.assertIn("role = TEST_ONLY Platform Engineer - INTERPRETATION", canonical)
        self.assertIn("interview_at = 2031-03-14T09:30:00Z - OBSERVATION", canonical)
        self.assertNotIn("Synthetic Message Sender Org", canonical)        # old value is history, not current
        history = ce[sections[1]:sections[2]]
        self.assertIn('"Synthetic Message Sender Org" (INTERPRETATION via MODEL_CLASSIFICATION)', history)
        self.assertIn('"Synthetic Confirmed Employer" (OWNER ASSERTION via OWNER_CONFIRMATION, current)', history)
        self.assertIn("Never call an owner assertion verified", ce)
        self.assertIn("Relationships between people, organisations or other entities are canonical knowledge only",
                      ce)
        self.assertIn("never say it was saved", ce)

    def test_verified_is_distinct_from_owner_confirmed(self):
        world = default_world()
        for b in world["beliefs"]:
            if b["key"] == "travel.trip:lisbon-2031:departure":
                b["epistemic_state"] = "VERIFIED"
                b["provenance"] = [{"source_class": "EXTERNAL_REFERENCE", "source_id": "EXTERNAL:synthetic"}]
        r = subject_router(world)
        self.addCleanup(r.close)
        r.turn("What's the hotel for the Lisbon trip?")
        ce = r.turn("how do you know that?")["combined_ephemeral"]
        self.assertIn("departure = 2031-05-02 - VERIFIED: checked against an external reference", ce)

    def test_history_the_owner_hid_is_not_shown(self):
        world = default_world()
        for b in world["beliefs"]:
            if b["key"] == "career.application:7:company":
                b["history_override"] = {"withheld": "owner_retracted", "values": [], "trace": []}
        r = subject_router(world)
        self.addCleanup(r.close)
        r.turn("Which company is the interview with?")
        ce = r.turn("where did that come from?")["combined_ephemeral"]
        self.assertIn("company: earlier records withheld by the owner (owner retracted); do not reconstruct them", ce)
        self.assertNotIn("Synthetic Message Sender Org", ce.split("2. HISTORY")[1].split("3. PERSONAL")[0])

    def test_history_reads_are_few_exact_and_about_the_subject(self):
        self.r.turn("Which company is the interview with?")
        before = len(self.r.core.requests)
        self.r.turn("How confident are you about that?")
        reads = [p for _, p in self.r.core.requests[before:] if "?history=1" in p]
        self.assertTrue(1 <= len(reads) <= 4)
        self.assertTrue(all(p.startswith("/os/world/career.application:7:") for p in reads))
        self.assertTrue(all(self.r.W._path_allowed(p) for _, p in self.r.core.requests))

    def test_a_non_career_subject_works_the_same_way(self):
        self.r.turn("Is the herb bed planted yet?")
        ce = self.r.turn("how do you know?")["combined_ephemeral"]
        self.assertIn("KNOWLEDGE QUESTION about garden herb-bed (project.garden", ce)
        self.assertIn("status = planted - OWNER ASSERTION", ce)

    def test_knowledge_off_is_the_pr3_behaviour(self):
        r = subject_router(knowledge_mode="off")
        self.addCleanup(r.close)
        r.turn("Which company is the interview with?")
        res = r.turn("How confident are you about that?")
        self.assertEqual(res["mode"], "reasoning")
        self.assertEqual(r.reasoning_inputs[-1]["conversationSubject"]["resolvedBy"], "carried")

    def test_without_a_subject_nothing_changes(self):
        res = self.r.turn("How confident are you about that?")
        self.assertNotEqual((res or {}).get("mode"), "knowledge")

    def test_nothing_is_written_even_when_asked_to_record_research(self):
        self.r.turn("Which company is the interview with?")
        for m in ("Is that verified? Look it up online.",
                  "Remember that Synthetic Confirmed Employer is a sister company of Synthetic Other Employer",
                  "save that research about it", "did I confirm that?"):
            self.r.turn(m)
        self.assertEqual(self.r.core.writes(), [])
        self.assertTrue(all(m == "GET" for m, _ in self.r.core.requests))

    def test_telemetry_names_the_path_and_stays_private(self):
        self.r.turn("Which company is the interview with?")
        self.r.turn("where did that come from?")
        g = self.r.last_grounding()
        self.assertIn({"lane": "knowledge", "outcome": "grounded", "reason": "source"}, g["route"])
        self.assertEqual(g["sources"], ["agent_default", "belief_history", "world_model"])
        self.assertEqual(g["beliefs"]["lane"], "knowledge")
        log = self.r.log.read_text(encoding="utf-8")
        for s in ("Synthetic Confirmed Employer", "Synthetic Message Sender Org", "career.application:7",
                  "where did that come from"):
            self.assertNotIn(s, log)

    def test_the_knowledge_context_is_the_same_whatever_answered_before(self):
        """Provider independence: the grounding does not depend on which model or lane answered earlier turns."""
        a = subject_router()
        b = subject_router()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        a.turn("Which company is the interview with?")
        b.turn("What do you know about application 7?")
        b.turn("hey, how's your day going :)")
        ca = a.turn("how sure are you about that?")["combined_ephemeral"]
        cb = b.turn("how sure are you about that?")["combined_ephemeral"]
        strip = lambda t: t.split("1. CANONICAL KNOWLEDGE", 1)[1]
        self.assertEqual(strip(ca), strip(cb))


if __name__ == "__main__":
    unittest.main()
