"""The First Memory host's `career-correction` form (Cognitive Integrity, ADR-0017 D-12..D-15). TEST_ONLY; synthetic.

The owner approves one PENDING career-correction proposal through the existing First Memory host and K-ROOT signer:
the `test_first_memory_dev_vertical` harness unchanged (the real signer core with the DEV runtime wiring behind the
real root bridge on a socket pair, the synthetic K-ROOT host, the owner-device software authenticator) and the real
Core API (`app.py`) with the `test_career_corrections` fixture, reached through the `owner-correction-commit` client
scope exactly as the middleware decides it.

Proved here:
  * one approval applies once, end to end: ISSUE -> full verification -> RESERVE -> commit -> CONFIRM;
  * the commit credential alone authorizes nothing: no approval, another proposal's approval, an edited assertion,
    an unregistered authenticator, an expired challenge and a missing owner registration are all refused, and every
    other client scope is still refused;
  * the exact proposal is bound (the challenge names its id, action digest and base revision) and single use holds
    (a second turn refuses, a re-delivered approval replays without a second effect);
  * the revision check: an approval for a proposal whose base revision moved is refused and its evidence released;
  * recovery: a turn interrupted after the RESERVE (before or after the commit) is resolved by the next turn through
    the Core API's fence (ABANDON or CONFIRM), and nothing new starts while it cannot be resolved;
  * recovery against a commit still in flight: a delayed commit that has not taken the write lock can never land once
    the evidence is fenced and ABANDONed; a commit holding the lock makes the fence wait, so the evidence is CONFIRMed,
    never ABANDONed while committed;
  * the commit credential reaches the host only from root, on fd 4, and only the host's scope may fence.
"""

from __future__ import annotations

import json
import os
import threading
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

import test_career_correction_signer as S
import test_first_memory_dev_vertical as V
from test_first_memory_dev_vertical import HOST, NOW, P, X

CT, app = S.CT, S.app
ISSUED = S.ISSUED
COMMIT_TOKEN = "TEST_ONLY-owner-correction-commit-" + "c" * 32
if app is not None:
    from fastapi import HTTPException


class InProcessCoreApi:
    """`CoreApiClientV1` over the real handlers, with the request context the middleware sets for a client credential
    (the scope decides; a GET is gated like the middleware gates it). `lose` simulates a lost connection."""

    GET = ("GET", "/os/world/corrections/proposals/{proposal_id}")
    POST = ("POST", "/os/world/corrections/apply")
    FENCE = ("POST", "/os/world/corrections/fence")

    def __init__(self, credential=COMMIT_TOKEN):
        self.credential, self.lose, self.down = credential, None, False

    def _context(self, route, fn):
        tokens = [(app._request_peer, app._request_peer.set("127.0.0.1")),
                  (app._request_route, app._request_route.set(route)),
                  (app._request_client, app._request_client.set((self.credential, "first-memory-host")))]
        try:
            return 200, json.loads(json.dumps(fn()))
        except HTTPException as exc:
            return exc.status_code, {"detail": exc.detail}
        finally:
            for var, token in reversed(tokens):
                var.reset(token)

    def proposal(self, proposal_id):
        if self.down:
            raise OSError("TEST_ONLY Core API down")

        def get():
            blocked = app._client_decision()
            if blocked:
                raise HTTPException(status_code=blocked[0], detail=blocked[1])
            return app.get_world_correction_proposal(proposal_id)
        return self._context(self.GET, get)

    def commit(self, proposal_id, approval):
        if self.lose == "before":
            raise OSError("TEST_ONLY connection lost before the request")
        result = self._context(self.POST, lambda: app.post_world_correction_apply(
            {"proposal_id": proposal_id, "approval": dict(approval)}, x_lilith_os_write=None))
        if self.lose == "after":
            raise OSError("TEST_ONLY connection lost after the commit")
        return result

    def fence(self, proposal_id, evidence_id):
        if self.down:
            raise OSError("TEST_ONLY Core API down")
        return self._context(self.FENCE, lambda: app.post_world_correction_fence(
            {"proposal_id": proposal_id, "evidence_id": evidence_id}, x_lilith_os_write=None))


class DelayedCommit(InProcessCoreApi):
    """The commit request leaves, the Core API holds it at `point` (a fault point in the apply handler), and the host's
    connection gives up: the commit is still in flight when the host next recovers. `release()` lets it continue."""

    def __init__(self, point):
        super().__init__()
        self.point, self.reached, self.go, self.outcome = point, threading.Event(), threading.Event(), []
        self.thread = None

    def gate(self, point):
        if point == self.point and threading.current_thread() is self.thread:
            self.reached.set()
            assert self.go.wait(20), "TEST_ONLY gate never released"

    def commit(self, proposal_id, approval):
        self.thread = threading.Thread(target=lambda: self.outcome.append(
            InProcessCoreApi.commit(self, proposal_id, approval)), daemon=True)
        self.thread.start()
        assert self.reached.wait(20), "TEST_ONLY commit never reached " + self.point
        raise OSError("TEST_ONLY the host's connection gave up; the commit is still in flight")

    def release(self):
        self.go.set()
        self.thread.join(20)
        return self.outcome[0]


@unittest.skipUnless(X.POSIX and CT is not None, "ownership and modes are POSIX; the Core API needs its requirements")
class CareerCorrectionHostTests(unittest.TestCase):
    _S = S.CareerCorrectionSignerTests                       # the signer harness and the Core API fixture
    copy_db = staticmethod(_S.copy_db)
    forget_first_interaction, register_owner = _S.forget_first_interaction, _S.register_owner
    set_config, make_core, record_ledger_advance = _S.set_config, _S.make_core, _S.record_ledger_advance
    paths, owner_signs, journal_ops = _S.paths, _S.owner_signs, _S.journal_ops
    approve, use_status = _S.approve, _S.use_status
    if CT is not None:
        intake, fixture, propose = CT.Base.intake, CT.Base.fixture, CT.Base.propose
        code, dump, rows, visible_companies = CT.Base.code, CT.Base.dump, CT.Base.rows, CT.Base.visible_companies

    def setUp(self):
        self._S.setUp(self)
        os.environ["LILITH_OS_OWNER_CORRECTION_TOKEN"] = COMMIT_TOKEN
        os.environ["LILITH_OS_OWNER_REGISTRATION"] = str(self.signer.path(P.OWNER_REGISTRATION))
        for patch in (mock.patch.object(app, "_CC_REGISTRATION_OWNER_UID", X.UID),
                      mock.patch.object(app, "_cc_now", lambda: NOW),
                      mock.patch.object(app, "_cc_authority", None)):   # the host commit never uses it
            patch.start()
            self.addCleanup(patch.stop)
        self.journal = Path(self.tmp.name) / "f9-drill" / "career-correction.journal.json"
        self.client = InProcessCoreApi()
        self.offers = []

    def host(self, **paths):
        journal = Path(self.tmp.name) / "f9-drill" / "career-correction.journal.json"
        return V.FirstMemoryDevVerticalTests.host(self, correction_journal=journal, **paths)

    def signs(self, offer):
        self.offers.append(offer)
        return self.owner_signs(offer)

    def correct(self, proposal, signer=None, client=None):
        return HOST.career_correction(self.host(), proposal["proposal_id"], client or self.client,
                                      signer or self.signs)

    def evidence_ids(self):
        return [r[0] for r in self.rows("SELECT evidence_id FROM world_correction")]

    def as_commit(self, proposal, approval, credential=COMMIT_TOKEN):
        return InProcessCoreApi(credential).commit(proposal["proposal_id"], approval)

    # ---- the turn ----------------------------------------------------------------------------------------------
    def test_the_owner_approves_one_correction_through_the_host(self):
        b = self.fixture()["Synthetic Test Org B"]
        proposal = self.propose("retract", [{"kind": "application", "ref": b}], client=CT.OWNER_TOKEN)
        result = self.correct(proposal)
        self.assertEqual((result["status"], result["signerUse"], result["action"]), ("APPLIED", "CONSUMED", "retract"))
        self.assertNotIn("Synthetic Test Org B", self.visible_companies())
        self.assertEqual(self.journal_ops(), ["GENESIS"] + ISSUED + ["RESERVE", "CONFIRM"])
        self.assertFalse(self.journal.exists())
        (offer,) = self.offers
        self.assertEqual((offer["proposalId"], offer["action"], offer["actionDigest"]),
                         (proposal["proposal_id"], "retract", app._cc_digest(proposal["action"])))
        (evidence_id,) = self.evidence_ids()
        self.assertEqual(self.use_status({"evidence": {"evidenceId": evidence_id}}), "CONSUMED")
        authority = json.loads(self.rows("SELECT authority_json FROM world_correction")[0][0])
        self.assertIn("core-api-owner-proof", json.dumps(authority))
        # single use: the proposal is no longer pending, so a second turn starts nothing
        with self.assertRaises(HOST.HostRefused) as caught:
            self.correct(proposal)
        self.assertEqual(caught.exception.code, "PROPOSAL_NOT_PENDING")
        self.assertEqual(self.journal_ops(), ["GENESIS"] + ISSUED + ["RESERVE", "CONFIRM"])

    def test_the_commit_credential_alone_authorizes_nothing(self):
        apps = self.fixture()
        p1 = self.propose("retract", [{"kind": "application", "ref": apps["Synthetic Test Org B"]}])
        p2 = self.propose("confirm", [{"kind": "application", "ref": apps["Synthetic Org A"]}])
        a1, _ = self.approve(p1)
        foreign = Path(self.tmp.name) / "foreign"
        foreign.mkdir(mode=0o700)
        V.OWNER.create(foreign / "k", foreign / "p.json", now=NOW)
        challenge = json.loads(a1["challenge"])
        stranger = V.OWNER.sign_assertion(V.OWNER.load_private(foreign / "k"), self.public["credential"],
                                          bytes.fromhex(app._hashlib.sha256(
                                              app.CC_CHALLENGE_DOMAIN + a1["challenge"].encode()).hexdigest()))
        edited = dict(a1["assertion"], signature=a1["assertion"]["signature"][:-4] + "AAAA")
        refused = {
            "no approval": (p1, {}, 400, "OWNER_APPROVAL_MALFORMED"),
            "another proposal's approval": (p2, a1, 403, "OWNER_PROOF_REJECTED:ACTION_BINDING_MISMATCH"),
            "an edited assertion": (p1, dict(a1, assertion=edited), 403,
                                    "OWNER_PROOF_REJECTED:INVALID_WEBAUTHN_ASSERTION"),
            "an unregistered authenticator": (p1, dict(a1, assertion=stranger), 403,
                                              "OWNER_PROOF_REJECTED:INVALID_WEBAUTHN_ASSERTION"),
            "another challenge's evidence": (p1, dict(a1, evidence=dict(a1["evidence"], challengeId="och.other")),
                                             403, "OWNER_PROOF_REJECTED:EVIDENCE_BINDING_MISMATCH"),
        }
        for name, (proposal, approval, status, detail) in refused.items():
            with self.subTest(name):
                self.assertEqual(self.as_commit(proposal, approval), (status, {"detail": detail}))
        with self.subTest("an expired challenge"), \
                mock.patch.object(app, "_cc_now", lambda: NOW + timedelta(seconds=60)):
            self.assertEqual(self.as_commit(p1, a1), (403, {"detail": "OWNER_PROOF_REJECTED:CHALLENGE_EXPIRED"}))
        with self.subTest("no owner registration"):
            os.environ.pop("LILITH_OS_OWNER_REGISTRATION")
            self.assertEqual(self.as_commit(p1, a1), (503, {"detail": "OWNER_REGISTRATION_UNAVAILABLE"}))
            os.environ["LILITH_OS_OWNER_REGISTRATION"] = str(self.signer.path(P.OWNER_REGISTRATION))
        with self.subTest("a writable owner registration"):
            path = self.signer.path(P.OWNER_REGISTRATION)
            mode = os.stat(path).st_mode
            os.chmod(path, 0o666)
            self.assertEqual(self.as_commit(p1, a1), (503, {"detail": "OWNER_REGISTRATION_UNAVAILABLE"}))
            os.chmod(path, mode)
        for name, credential, status in (("an agent's scope", CT.OWNER_TOKEN, 403),
                                         ("an unknown credential", "x" * 40, 401)):
            with self.subTest(name):
                self.assertEqual(self.as_commit(p1, a1, credential)[0], status)
        with self.subTest("the commit scope cannot propose"):
            self.assertEqual(self.code(lambda: self.propose(
                "retract", [{"kind": "application", "ref": apps["Synthetic Org C"]}], client=COMMIT_TOKEN))[0], 403)
        self.assertEqual(self.evidence_ids(), [])
        self.assertIn("Synthetic Test Org B", self.visible_companies())
        self.assertIsNone(self.use_status(a1))                             # never reserved
        # the genuine approval still applies once; delivering it again replays without a second effect
        first = self.as_commit(p1, a1)
        again = self.as_commit(p1, a1)
        self.assertEqual((first[0], again[0], again[1]["replayed"]), (200, 200, True))
        self.assertEqual(again[1]["correction_id"], first[1]["correction_id"])
        self.assertEqual(self.evidence_ids(), [a1["evidence"]["evidenceId"]])
        self.assertEqual(challenge["memoryItemId"], p1["proposal_id"])

    def test_a_moved_revision_is_refused_and_the_evidence_released(self):
        apps = self.fixture()
        p1 = self.propose("retract", [{"kind": "application", "ref": apps["Synthetic Test Org B"]}])
        p2 = self.propose("confirm", [{"kind": "application", "ref": apps["Synthetic Org A"]}])
        self.assertEqual(self.correct(p1)["status"], "APPLIED")
        with self.assertRaises(HOST.HostRefused) as caught:      # the host sees the stale proposal and signs nothing
            self.correct(p2)
        self.assertEqual(caught.exception.code, "PROPOSAL_STALE")
        self.assertEqual(len(self.offers), 1)
        # an approval made before the move: the Core API's revision check refuses it, the host releases the evidence
        p3 = self.propose("confirm", [{"kind": "application", "ref": apps["Synthetic Org C"]}])
        p4 = self.propose("dispute", [{"kind": "application", "ref": apps["Synthetic Org A"]}])

        case = self

        class MovesTheRevision(InProcessCoreApi):
            def commit(self, proposal_id, approval):
                if proposal_id == p4["proposal_id"]:              # another approval lands first
                    other, _ = case.approve(p3)
                    case.assertEqual(case.as_commit(p3, other)[0], 200)
                return InProcessCoreApi.commit(self, proposal_id, approval)

        result = self.correct(p4, client=MovesTheRevision())
        self.assertEqual((result["status"], result["reason"], result["release"]),
                         ("REFUSED", "REVISION_MOVED", "RECOVERED"))
        self.assertEqual([op for op in self.journal_ops() if op in ("RESERVE", "CONFIRM", "ABANDON")],
                         ["RESERVE", "CONFIRM", "RESERVE", "ABANDON"])
        self.assertFalse(self.journal.exists())
        self.assertEqual(len(self.evidence_ids()), 2)

    # ---- interrupted operations ------------------------------------------------------------------------------
    def test_interrupted_before_the_commit_is_abandoned_by_the_next_turn(self):
        b = self.fixture()["Synthetic Test Org B"]
        proposal = self.propose("retract", [{"kind": "application", "ref": b}])
        self.client.lose = "before"
        self.assertEqual(self.correct(proposal)["status"], "INTERRUPTED")
        pending = json.loads(self.journal.read_bytes())
        self.assertEqual(self.use_status({"evidence": {"evidenceId": pending["evidenceId"]}}), "RESERVED")
        self.assertEqual(self.evidence_ids(), [])
        # while the Core API cannot answer, the use stays pending and nothing new starts
        self.client.lose, self.client.down = None, True
        self.assertEqual(self.correct(proposal)["status"], "UNRESOLVED")
        self.assertTrue(self.journal.exists())
        self.assertEqual(len(self.offers), 1)
        # the next turn releases the stranded evidence, then approves afresh
        self.client.down = False
        result = self.correct(proposal)
        self.assertEqual((result["status"], result["recovered"], result["signerUse"]),
                         ("APPLIED", "RECOVERED", "CONSUMED"))
        self.assertEqual(self.use_status({"evidence": {"evidenceId": pending["evidenceId"]}}), "ABANDONED")
        self.assertEqual([op for op in self.journal_ops() if op in ("RESERVE", "CONFIRM", "ABANDON")],
                         ["RESERVE", "ABANDON", "RESERVE", "CONFIRM"])
        self.assertNotEqual(self.evidence_ids(), [pending["evidenceId"]])
        self.assertFalse(self.journal.exists())

    def test_interrupted_after_the_commit_is_confirmed_by_the_next_turn(self):
        apps = self.fixture()
        proposal = self.propose("retract", [{"kind": "application", "ref": apps["Synthetic Test Org B"]}])
        self.client.lose = "after"
        self.assertEqual(self.correct(proposal)["status"], "INTERRUPTED")
        pending = json.loads(self.journal.read_bytes())
        self.assertEqual(self.evidence_ids(), [pending["evidenceId"]])          # committed, not yet confirmed
        self.assertEqual(self.use_status({"evidence": {"evidenceId": pending["evidenceId"]}}), "RESERVED")
        self.client.lose = None
        recovered = HOST.recover_correction(self.host().correction(), self.client)
        self.assertEqual((recovered["status"], recovered["signerUse"]), ("RECOVERED", "CONSUMED"))
        self.assertEqual(self.use_status({"evidence": {"evidenceId": pending["evidenceId"]}}), "CONSUMED")
        self.assertFalse(self.journal.exists())
        self.assertIsNone(HOST.recover_correction(self.host().correction(), self.client))
        self.assertNotIn("Synthetic Test Org B", self.visible_companies())

    # ---- recovery against a commit still in flight -----------------------------------------------------------
    def interrupted(self, point):
        """One approval whose commit is held at `point` while the host's turn ends INTERRUPTED."""
        apps = self.fixture()
        proposal = self.propose("retract", [{"kind": "application", "ref": apps["Synthetic Test Org B"]}])
        client = DelayedCommit(point)
        patch = mock.patch.object(app, "_cc_fault", client.gate)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(client.go.set)
        self.assertEqual(self.correct(proposal, client=client)["status"], "INTERRUPTED")
        pending = json.loads(self.journal.read_bytes())
        self.assertEqual(self.use_status({"evidence": {"evidenceId": pending["evidenceId"]}}), "RESERVED")
        return client, pending

    def test_a_delayed_commit_cannot_land_after_recovery_abandons_its_evidence(self):
        client, pending = self.interrupted("before_lock")         # verified and reserved, the write lock not yet taken
        recovered = HOST.recover_correction(self.host().correction(), self.client)
        self.assertEqual((recovered["status"], recovered["signerUse"]), ("RECOVERED", "ABANDONED"))
        self.assertEqual(self.use_status({"evidence": {"evidenceId": pending["evidenceId"]}}), "ABANDONED")
        self.assertEqual(client.release(), (409, {"detail": "EVIDENCE_FENCED"}))   # the late commit is refused
        self.assertEqual(self.evidence_ids(), [])
        self.assertIn("Synthetic Test Org B", self.visible_companies())
        self.assertFalse(self.journal.exists())
        self.assertEqual([op for op in self.journal_ops() if op in ("RESERVE", "CONFIRM", "ABANDON")],
                         ["RESERVE", "ABANDON"])
        # the fence is final: the same evidence never commits, whoever delivers it
        self.assertEqual(self.client.fence(pending["proposalId"], pending["evidenceId"])[1]["state"], "FENCED")

    def test_a_commit_holding_the_lock_makes_recovery_wait_and_confirm(self):
        client, pending = self.interrupted("after_correction_row")   # inside the write lock, not yet committed
        asked = []

        class FenceWhileHeld(InProcessCoreApi):
            def fence(self, proposal_id, evidence_id):
                asked.append(evidence_id)                         # the commit is released only once the fence is asked
                threading.Timer(0.5, client.go.set).start()
                return InProcessCoreApi.fence(self, proposal_id, evidence_id)

        recovered = HOST.recover_correction(self.host().correction(), FenceWhileHeld())
        self.assertEqual(asked, [pending["evidenceId"]])
        self.assertEqual((recovered["status"], recovered["signerUse"]), ("RECOVERED", "CONSUMED"))
        status, body = client.release()
        self.assertEqual((status, body["correction_id"]), (200, recovered["correctionId"]))
        self.assertEqual(self.evidence_ids(), [pending["evidenceId"]])
        self.assertEqual(self.use_status({"evidence": {"evidenceId": pending["evidenceId"]}}), "CONSUMED")
        self.assertEqual([op for op in self.journal_ops() if op in ("RESERVE", "CONFIRM", "ABANDON")],
                         ["RESERVE", "CONFIRM"])                  # never ABANDONed while committed
        self.assertNotIn("Synthetic Test Org B", self.visible_companies())
        self.assertFalse(self.journal.exists())

    def test_only_the_host_scope_may_fence(self):
        apps = self.fixture()
        proposal = self.propose("retract", [{"kind": "application", "ref": apps["Synthetic Test Org B"]}])
        for name, credential, status in (("an agent's scope", CT.OWNER_TOKEN, 403),
                                         ("an unknown credential", "x" * 40, 401)):
            with self.subTest(name):
                got = InProcessCoreApi(credential).fence(proposal["proposal_id"], "aev.synthetic")
                self.assertEqual(got[0], status)
        with self.subTest("the owner's write token (no client)"):
            with mock.patch.object(app, "_write_auth_state", lambda: "open-acknowledged"):
                self.assertEqual(self.code(lambda: app.post_world_correction_fence(
                    {"proposal_id": proposal["proposal_id"], "evidence_id": "aev.synthetic"}, x_lilith_os_write=None)),
                    (403, "CORRECTION_FENCE_HOST_ONLY"))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM world_correction_fence")[0][0], 0)

    # ---- the connection (root-only, delivered on fd 4) and the bridge form -------------------------------------
    def test_the_connection_is_loopback_and_arrives_on_its_descriptor(self):
        good = {"schemaVersion": 1, "coreApiUrl": "http://127.0.0.1:8000", "credential": COMMIT_TOKEN}

        def parse(document):
            try:
                return HOST.parse_correction_client(json.dumps(document).encode())
            except HOST.HostRefused as exc:
                return exc.code

        self.assertIsInstance(parse(good), HOST.CoreApiClientV1)
        for name, document in (("a remote URL", dict(good, coreApiUrl="http://192.0.2.1:8000")),
                               ("https elsewhere", dict(good, coreApiUrl="https://example.test")),
                               ("a short credential", dict(good, credential="short")),
                               ("an extra field", dict(good, extra=1)), ("not an object", [good])):
            with self.subTest(name):
                self.assertEqual(parse(document), "CORRECTION_CLIENT_INVALID")
        with self.subTest("oversized"):
            self.assertEqual(parse(dict(good, credential="c" * 5000)), "CORRECTION_CLIENT_INVALID")
        read, write = os.pipe()
        os.write(write, json.dumps(good).encode())
        os.close(write)
        self.assertIsInstance(HOST.correction_client_from_fd(read), HOST.CoreApiClientV1)
        with self.assertRaises(OSError):
            os.fstat(read)                                      # consumed and closed
        with self.assertRaises(HOST.HostRefused) as caught:     # no descriptor: nothing to commit with
            HOST.correction_client_from_fd(read)
        self.assertEqual(caught.exception.code, "CORRECTION_CLIENT_UNAVAILABLE")
        self.assertFalse(hasattr(HOST.HostPathsV1(), "correction_client"))     # no file path the host could read

    def test_the_bridge_and_the_host_name_the_one_new_form(self):
        self.assertEqual(V.ROOT_CLI.FIRST_MEMORY_FORMS, ("remember", "recall", HOST.CORRECTION_FORM))
        self.assertTrue(V.ROOT_CLI._SESSION.match("wcp.0123456789abcdef01234567"))
        self.assertEqual(HOST.main(["career-correction"]), 2)                    # USAGE, before any bridge
        self.assertEqual(HOST.main(["forget", "wcp.0123456789abcdef01234567"]), 2)
        with self.assertRaises(HOST.HostRefused) as caught:
            HOST.career_correction(self.host(), "wcp.../../x", self.client, self.signs)
        self.assertEqual(caught.exception.code, "PROPOSAL_ID_INVALID")


if __name__ == "__main__":
    unittest.main()
