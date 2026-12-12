"""CI2 remediation fix: what the first DEV runtime run found (TEST_ONLY; synthetic; offline).

The offline fixtures had drifted from the real Core API wire: /os/world beliefs carried a `history` field the real
wire does not have, corrected beliefs were marked differently, and the names and states used were always the full
registered value. Against a real Core API the resolver then missed names said by their head word ("Halcyon" for
"Halcyon Synthetic Systems"), never matched an earlier value, and could not tell that "the interview" means the
entities whose status is interview. These tests use the real wire shape (FakeCore now strips `history` from
/os/world beliefs, and earlier values come only from GET /os/world/{key}?history=1).
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lilith_router"))
import knowledge as K  # noqa: E402
import subject as S  # noqa: E402
from ci2_harness import FakeCore, Router, belief, default_world  # noqa: E402


def world_of(*bs):
    return {"beliefs": list(bs), "meta": {"total": len(bs), "correction_revision": 0}}


def corp(eid, company, status="applied", role="TEST_ONLY Role", **kw):
    t = "career.application"
    return [belief(t, eid, "company", company, **kw), belief(t, eid, "status", status),
            belief(t, eid, "role", role)]


class HeadWordNames(unittest.TestCase):
    def setUp(self):
        self.idx = S.EntityIndex(corp(1, "Halcyon Synthetic Systems") + corp(2, "Quarry Synthetic Analytics") +
                                 corp(3, "Riverbend Synthetic Co"))

    def test_a_name_said_by_its_head_word_resolves(self):
        for msg, eid in (("what's going on with Halcyon", "1"), ("the Quarry one", "2"),
                         ("where am I with riverbend?", "3")):
            with self.subTest(msg=msg):
                r = S.resolve(msg, self.idx)
                self.assertEqual((r.method, r.subject), ("name", "career.application:" + eid))

    def test_a_shared_or_later_word_does_not(self):
        for msg in ("any synthetic news?", "how are the systems doing?", "is the analytics team hiring?"):
            with self.subTest(msg=msg):
                self.assertIsNone(S.resolve(msg, self.idx).subject)

    def test_the_full_name_still_resolves(self):
        self.assertEqual(S.resolve("anything from Halcyon Synthetic Systems?", self.idx).subject,
                         "career.application:1")


class StateWords(unittest.TestCase):
    def test_the_interview_means_the_entities_whose_state_is_interview(self):
        idx = S.EntityIndex(corp(1, "Halcyon Synthetic Systems", "interview") +
                            corp(2, "Quarry Synthetic Analytics", "interview") + corp(3, "Riverbend Synthetic Co"))
        r = S.resolve("what time should I be ready for the interview?", idx)
        self.assertTrue(r.ambiguous)
        self.assertEqual({c[0] for c in r.candidates}, {"career.application:1", "career.application:2"})
        one = S.EntityIndex(corp(1, "Halcyon Synthetic Systems", "interview") + corp(3, "Riverbend Synthetic Co"))
        self.assertEqual(S.resolve("what time is the interview?", one).subject, "career.application:1")

    def test_a_state_word_is_one_signal_not_two(self):
        w = default_world()
        w["beliefs"].append(belief("career.application", 9, "interview_at", "2031-04-02T10:00:00Z", "OBSERVED"))
        self.assertTrue(S.resolve("When is the interview?", S.EntityIndex(w["beliefs"])).ambiguous)


class Phrasing(unittest.TestCase):
    def test_requests_for_stored_information_are_questions(self):
        for m in ("remind me what's going on with Halcyon", "tell me about the Porto trip", "catch me up on Quarry",
                  "what's the latest with the raised bed", "recap the Riverbend situation"):
            with self.subTest(m=m):
                self.assertTrue(S.is_question(m))
        for m in ("thanks, that helps", "I'm heading out now", "lol ok"):
            with self.subTest(m=m):
                self.assertFalse(S.is_question(m))

    def test_unseen_provenance_phrasings(self):
        for m in ("is that stage right?", "is that date really accurate?", "what did you have it down as before?",
                  "what was the previous status?"):
            with self.subTest(m=m):
                self.assertTrue(K.knowledge_intent(m))
        for m in ("what should I bring before the interview starts", "is the hotel near the station?"):
            with self.subTest(m=m):
                self.assertEqual(K.knowledge_intent(m), [])


class WireShape(unittest.TestCase):
    def test_the_fixture_world_wire_has_no_history(self):
        core = FakeCore()
        self.assertTrue(all("history" not in b for b in core.answer("/os/world", {})["beliefs"]))

    def test_an_earlier_value_resolves_through_the_history_read(self):
        r = Router(subject_mode="live")
        self.addCleanup(r.close)
        r.gi._subject.STORE.clear()
        r.turn("any news from Synthetic Message Sender Org?")
        g = r.last_grounding()
        self.assertEqual((g["subject"]["method"], g["subject"]["kind"]), ("history", "career.application"))
        hist = [p for _, p in r.core.requests if p.endswith("?history=1")]
        self.assertTrue(hist and all(p.startswith("/os/world/career.application:7:") for p in hist))
        self.assertTrue(all(r.W._path_allowed(p) for _, p in r.core.requests))
        self.assertEqual(r.core.writes(), [])

    def test_index_history_reads_are_bounded_and_only_for_corrected_beliefs(self):
        w = default_world()
        for i in range(20):
            w["beliefs"].append(belief("project.synthetic", "p%d" % i, "status", "TEST_ONLY state %d" % i,
                                       "USER_ASSERTED", revision=1))
        r = Router(core=FakeCore(world=w), subject_mode="live")
        self.addCleanup(r.close)
        r.turn("hey, how's your day going :)")
        hist = [p for _, p in r.core.requests if p.endswith("?history=1")]
        self.assertLessEqual(len(hist), r.W.HISTORY_INDEX_MAX)

    def test_withheld_history_is_not_indexed(self):
        w = default_world()
        for b in w["beliefs"]:
            if b["key"] == "career.application:7:company":
                b["history_override"] = {"withheld": "owner_retracted", "values": [], "trace": []}
        r = Router(core=FakeCore(world=w), subject_mode="live")
        self.addCleanup(r.close)
        r.gi._subject.STORE.clear()
        r.turn("any news from Synthetic Message Sender Org?")
        self.assertNotEqual(r.last_grounding()["subject"]["method"], "history")


if __name__ == "__main__":
    unittest.main()
