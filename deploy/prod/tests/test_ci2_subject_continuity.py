"""CI2 remediation PR-3: conversational subject continuity and relevance. TEST_ONLY; synthetic; offline.

Generic by construction: the fixture mixes career applications, a garden project and a trip; no production name,
identifier, date or question appears. Follow-ups are paraphrased and include wordings the resolver was not tuned on.
"""
import copy
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lilith_router"))
import subject as S  # noqa: E402
from ci2_harness import FakeCore, Router, belief, default_world  # noqa: E402

A7 = "career.application:7"
A9 = "career.application:9"
GARDEN = "project.garden:herb-bed"
TRIP = "travel.trip:lisbon-2031"

FOLLOWUPS = ("How confident are you about that?", "are you sure about it?", "where does that come from?",
             "how certain is that, honestly?", "and what's their role there?", "Hmm, is that still the case?",
             "what evidence do you have for it?", "Has that changed at all?", "what makes you say that?")


def index(world=None):
    return S.EntityIndex((world or default_world())["beliefs"])


class Resolver(unittest.TestCase):
    def setUp(self):
        self.idx = index()

    def r(self, msg, prev=None):
        return S.resolve(msg, self.idx, prev)

    def test_explicit_references_of_any_kind(self):
        self.assertEqual((self.r("tell me about application 7").method, self.r("tell me about application 7").subject),
                         ("explicit", A7))
        self.assertEqual(self.r("Is the herb bed watered?").subject, GARDEN)
        self.assertEqual(self.r("what do we know about trip lisbon-2031").subject, TRIP)

    def test_names_dates_roles_and_history(self):
        self.assertEqual(self.r("What about Synthetic Confirmed Employer?").method, "name")
        self.assertEqual(self.r("anything new from Synthetic Other Employer?").subject, A9)
        res = self.r("Is Synthetic Message Sender Org still involved?")
        self.assertEqual((res.method, res.subject), ("history", A7))
        self.assertIn("historical", res.note)
        self.assertEqual(self.r("What's on for 14 March?").subject, A7)
        self.assertEqual(self.r("what's happening on March 14th").subject, A7)
        self.assertEqual(self.r("Which company is the interview with?").subject, A7)       # role, no number
        self.assertEqual(self.r("What's the hotel for the Lisbon trip?").subject, TRIP)

    def test_follow_ups_carry_the_previous_subject(self):
        for msg in FOLLOWUPS:
            with self.subTest(msg=msg):
                res = self.r(msg, A7)
                self.assertEqual((res.method, res.subject), ("carried", A7))
                self.assertIsNone(self.r(msg, None).subject)                # nothing to carry: nothing invented

    def test_an_attribute_of_another_entity_moves_the_subject(self):
        self.assertEqual(self.r("and the hotel?", A7).subject, TRIP)
        self.assertEqual(self.r("what's its departure date?", A7).subject, A7)   # pronoun: stays (no departure: asks)

    def test_unrelated_messages_do_not_inherit_the_subject(self):
        for msg in ("hey, how's your day going :)", "What's the weather tomorrow?", "Can you recommend a book?",
                    "I'm tired today", "Which applications are waiting on me?"):
            with self.subTest(msg=msg):
                self.assertIsNone(self.r(msg, A7).subject)

    def test_explicit_topic_switches(self):
        self.assertEqual(self.r("anyway, what's the weather like?", A7).method, "switched")
        self.assertEqual(self.r("change of subject: is the herb bed planted?", A7).subject, GARDEN)
        self.assertEqual(self.r("by the way, how's the trip planning?", A7).subject, TRIP)

    def test_ambiguity_is_reported_not_resolved_by_guessing(self):
        world = default_world()
        world["beliefs"].append(belief("career.application", 9, "interview_at", "2031-04-02T10:00:00Z", "OBSERVED"))
        idx = index(world)
        res = S.resolve("When is the interview?", idx, None)
        self.assertTrue(res.ambiguous)
        self.assertEqual({c[0] for c in res.candidates}, {A7, A9})
        self.assertIn(" or ", S.clarification(res))
        # the conversation's subject settles it
        self.assertEqual(S.resolve("When is the interview?", idx, A9).subject, A9)
        # a date settles it too
        self.assertEqual(S.resolve("Is the interview on 2 April confirmed?", idx, None).subject, A9)

    def test_retracted_beliefs_are_not_resolvable(self):
        world = default_world()
        for b in world["beliefs"]:
            if b["entity_id"] == "9":
                b["lifecycle_state"] = "RETRACTED"
        self.assertIsNone(S.resolve("anything new from Synthetic Other Employer?", index(world), None).subject)


class Store(unittest.TestCase):
    def test_isolated_per_conversation_and_bounded_in_time_and_turns(self):
        now = [0.0]
        st = S.SubjectStore(max_turns=3, ttl=60, clock=lambda: now[0])
        st.update("a", S.Resolution("explicit", A7))
        self.assertEqual(st.previous("a"), A7)
        self.assertIsNone(st.previous("b"))
        for _ in range(2):
            st.update("a", S.Resolution("none"))
        self.assertEqual(st.previous("a"), A7)
        st.update("a", S.Resolution("none"))
        self.assertIsNone(st.previous("a"))                                  # stale after 3 turns
        st.update("a", S.Resolution("explicit", A7))
        now[0] = 61
        self.assertIsNone(st.previous("a"))                                  # stale after the TTL
        st.update("a", S.Resolution("explicit", A7))
        st.update("a", S.Resolution("switched"))
        self.assertIsNone(st.previous("a"))

    def test_the_store_holds_references_only(self):
        st = S.SubjectStore()
        st.update("k", S.resolve("Which company is the interview with?", index()))
        self.assertEqual(set(st._d["k"]), {"ref", "turns", "at"})


class Ranking(unittest.TestCase):
    def test_subject_first_owner_assertions_before_interpretations(self):
        w = default_world()["beliefs"]
        ranked = S.rank_beliefs(w, "how confident are you", A7)
        self.assertTrue(all(b["key"].startswith(A7 + ":") for b in ranked[:5]))
        self.assertEqual(ranked[0]["epistemic_state"], "USER_ASSERTED")

    def test_question_words_pull_the_matching_fact_first(self):
        ranked = S.rank_beliefs(default_world()["beliefs"], "when is the interview", A7)
        self.assertEqual(ranked[0]["predicate"], "interview_at")

    def test_other_beliefs_rank_by_relevance_not_key_order(self):
        ranked = S.rank_beliefs(default_world()["beliefs"], "which hotel are we staying at", None)
        self.assertEqual(ranked[0]["predicate"], "hotel")


def big_world(n=400):
    world = default_world()
    noise = [belief("career.application", 1000 + i, p, "TEST_ONLY noise %d %s" % (i, p))
             for i in range(n) for p in ("company", "role", "status")]
    world["beliefs"] = noise + world["beliefs"]           # all sort before the subject in key order
    return world


class EndToEnd(unittest.TestCase):
    def router(self, world=None, **cfg):
        cfg.setdefault("subject_mode", "live")
        r = Router(core=FakeCore(world=world), **cfg)
        self.addCleanup(r.close)
        r.gi._subject.STORE.clear()
        return r

    def test_the_subject_outranks_an_unrelated_executive_focus(self):
        r = self.router()
        r.turn("What do you know about application 7?")
        res = r.turn("what makes you say that?")                     # grounded path: subject block, no goal
        self.assertEqual(r.last_grounding()["subject"]["method"], "carried")
        if res.get("combined_ephemeral"):
            self.assertIn("CONVERSATIONAL SUBJECT", res["combined_ephemeral"])
            self.assertNotIn("application 2", res["combined_ephemeral"])
        for msg in ("How confident are you about that?", "how sure are you of it?"):
            n = len(r.reasoning_inputs)
            r.turn(msg)
            self.assertEqual(len(r.reasoning_inputs), n + 1, msg)
            ri = r.reasoning_inputs[-1]
            self.assertEqual(ri["conversationSubject"]["entityType"], "career.application")
            self.assertTrue(all(b["key"].startswith(A7 + ":") for b in ri["relevantBeliefs"]))
            self.assertIsNone(ri["currentFocus"])
            self.assertEqual(ri["goalCandidates"], [])
            self.assertNotIn("application 2", str(ri))
            g = r.last_grounding()
            self.assertEqual((g["subject"]["method"], g["executive"]["selected"], g["executive"]["why"]),
                             ("carried", False, "conversational_subject"))
            self.assertIn({"name": "executive_focus", "included": False, "reason": "unrelated_to_subject",
                           "chars": 0, "truncated": False}, g["sections"])

    def test_a_goal_about_the_subject_stays_in_context(self):
        r = self.router()
        r.turn("Anything new from Synthetic Other Employer?")
        r.turn("How confident are you about that?")
        ri = r.reasoning_inputs[-1]
        self.assertTrue(any("target=career.application:9" in g for g in ri["goalCandidates"]))
        self.assertFalse(any("target=career.application:2" in g for g in ri["goalCandidates"]))

    def test_a_plain_factual_question_is_grounded_with_the_corrected_value_and_history(self):
        r = self.router()
        res = r.turn("Which company is the interview with?")
        self.assertEqual(res["mode"], "cognitive")
        ce = res["combined_ephemeral"]
        self.assertIn("CONVERSATIONAL SUBJECT", ce)
        self.assertIn("company = Synthetic Confirmed Employer", ce)
        self.assertIn("stated or confirmed by the owner (not independently verified)", ce)
        self.assertIn("earlier recorded values (history", ce)
        self.assertLess(ce.index("CONVERSATIONAL SUBJECT"), ce.index("OTHER WORLD MODEL BELIEFS"))

    def test_an_ambiguous_question_gets_a_question_back(self):
        world = default_world()
        world["beliefs"].append(belief("career.application", 9, "interview_at", "2031-04-02T10:00:00Z", "OBSERVED"))
        r = self.router(world)
        res = r.turn("When is the interview?")
        self.assertEqual(res["mode"], "clarify")
        self.assertIn(" or ", res["final_response"])
        self.assertIn("Synthetic Confirmed Employer", res["final_response"])
        self.assertIn("Synthetic Other Employer", res["final_response"])
        self.assertNotIn("application 2", res["final_response"])
        self.assertEqual(r.reasoning_inputs, [])

    def test_topic_switch_and_unrelated_turns_do_not_leak_the_subject(self):
        r = self.router()
        r.turn("What do you know about application 7?")
        r.turn("anyway, what's the weather like?")
        r.turn("how sure are you about that?")
        ri = r.reasoning_inputs[-1] if r.reasoning_inputs else {}
        self.assertNotIn("conversationSubject", ri)

    def test_conversations_and_users_are_isolated(self):
        r = self.router()
        r.turn("What do you know about application 7?", session="agent:main:telegram:dm:A", user="A", chat="A")
        r.turn("How confident are you about that?", session="agent:main:telegram:dm:B", user="B", chat="B")
        self.assertNotIn("conversationSubject", r.reasoning_inputs[-1])
        r.turn("How confident are you about that?", session="agent:main:telegram:dm:A", user="A", chat="A")
        self.assertEqual(r.reasoning_inputs[-1]["conversationSubject"]["resolvedBy"], "carried")

    def test_non_career_subjects_work_the_same_way(self):
        r = self.router()
        res = r.turn("What's the hotel for the Lisbon trip?")
        self.assertIn("travel.trip", res["combined_ephemeral"])
        self.assertIn("hotel = Synthetic Harbour Hotel", res["combined_ephemeral"])
        r.turn("How confident are you about that?")
        self.assertEqual(r.reasoning_inputs[-1]["conversationSubject"]["entityType"], "travel.trip")

    def test_the_subject_survives_the_context_budget(self):
        r = self.router(big_world())
        res = r.turn("Which company is the interview with?")
        ce = res["combined_ephemeral"]
        self.assertLessEqual(len(ce), r.W.MAX_GROUNDING_CHARS)
        for pred in ("company", "role", "status", "interview_at", "genuine"):
            self.assertIn("- %s = " % pred, ce.split("OTHER WORLD MODEL BELIEFS")[0])
        r.turn("How confident are you about that?")
        keys = [b["key"] for b in r.reasoning_inputs[-1]["relevantBeliefs"]]
        self.assertEqual(len(keys), 5)
        self.assertTrue(all(k.startswith(A7 + ":") for k in keys))

    def test_a_subject_question_never_takes_the_lean_path(self):
        r = self.router()
        tctx = r.gi._tc.begin()
        tctx.subject_grounded = True
        self.assertEqual(r.gi._lean_skip_reason("Is the herb bed planted?", tctx), "grounded_subject")

    def test_only_allowlisted_reads_and_no_writes(self):
        r = self.router()
        for msg in ("What do you know about application 7?",) + FOLLOWUPS + ("Is the herb bed planted yet?",):
            r.turn(msg)
        self.assertEqual(r.core.writes(), [])
        self.assertTrue(all(r.W._path_allowed(path) for _, path in r.core.requests))

    def test_the_log_stays_private_with_subjects_live(self):
        r = self.router()
        msgs = ("Which company is the interview with?",) + FOLLOWUPS[:3] + ("What's the hotel for the Lisbon trip?",
                                                                          "Is Synthetic Message Sender Org still involved?")
        for m in msgs:
            r.turn(m)
        log = r.log.read_text(encoding="utf-8")
        idx = index()
        forbidden = set(msgs) | {e.label() for e in idx.entities.values()} | {
            v for e in idx.entities.values() for v in list(e.values.values()) + e.history_values if len(v) > 8}
        # a value is a leak when it appears as a JSON string, or as a substring when it is long enough to be specific
        self.assertEqual(sorted(s for s in forbidden if json.dumps(s) in log or (len(s) > 12 and s in log)), [])
        methods = [t["grounding"]["subject"]["method"] for t in r.turn_records()]
        self.assertEqual(methods[:4], ["role", "carried", "carried", "carried"])
        self.assertIn("history", methods)

    def test_off_and_shadow_change_nothing(self):
        runs = {}
        for mode in ("off", "shadow"):
            r = self.router(subject_mode=mode)
            r.turn("What do you know about application 7?")
            r.turn("How confident are you about that?")
            ri = r.reasoning_inputs[-1]
            runs[mode] = {k: v for k, v in ri.items() if k not in ("correlationId", "timestamp")}
            self.assertNotIn("conversationSubject", ri)
            self.assertIsNotNone(ri["currentFocus"])                 # the pre-PR-3 behaviour, for rollback
        self.assertEqual(runs["off"], runs["shadow"])
        self.assertEqual(r.last_grounding()["subject"]["mode"], "shadow")


if __name__ == "__main__":
    unittest.main()
