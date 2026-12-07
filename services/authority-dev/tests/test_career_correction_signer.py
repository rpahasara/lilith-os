"""Career corrections through the real DEV signer (Cognitive Integrity CI-2, ADR-0017 D-12..D-14). TEST_ONLY.

Synthetic career data, throwaway databases, no DEV or PROD contact. The `test_first_memory_dev_vertical` harness
unchanged: the real signer core with the DEV runtime wiring behind the real root bridge on a socket pair, the K-ROOT
registry and witness chain of the synthetic host, and the owner-device software authenticator. The Core API is the
real `app.py` with the `test_career_corrections` fixture; its owner-evidence verifier is the real
`career_correction_authority.CareerCorrectionAuthorityV1` over that signer, in place of the TEST stand-in.

The ADR-0017 validation list, through the real chain: an agent cannot approve; replayed, expired and wrong-target
evidence is refused; a duplicate approval is idempotent; approvals apply in order; a failed apply releases the evidence;
the new purpose is domain-separated from the memory purposes; and the three definitions of the purpose are equal.
"""

from __future__ import annotations

import json
import sys
import unittest
from datetime import timedelta
from unittest import mock

import test_first_memory_dev_vertical as V
from test_first_memory_dev_vertical import HOST, NOW, W, X  # noqa: F401  (paths set up by the harness module)

from lilith_memory import canonical_contracts as C
from lilith_memory import career_correction as CC
from lilith_memory import owner_proof as OP
from lilith_owner_memory import authority_contracts as A
from lilith_owner_memory import career_correction_authority as CCA
from lilith_owner_memory import contracts as K
from lilith_owner_memory import recovery_contracts as R

sys.path.insert(0, str(V.ROOT / "services/core-api/tests"))
try:                                    # the Core API needs its requirements (CI installs them; see the module doc)
    import test_career_corrections as CT
    app = CT.app
except ModuleNotFoundError:             # pragma: no cover - a host without fastapi
    CT = app = None

ISSUED = ["PREPARE", "CONSUME", "ISSUE"]


def _wire(**overrides):
    """A correction action as the Core API derives it (`app._cc_action_wire`)."""
    wire = {"schemaVersion": 1, "actorRefId": "wcp.0123456789abcdef01234567", "operation": C.SUPERSEDE,
            "memoryClass": CC.CAREER_CORRECTION_IDENTITY[0], "subjectNamespace": CC.CAREER_CORRECTION_IDENTITY[1],
            "subjectKey": CC.CAREER_CORRECTION_IDENTITY[2], "valueSchema": CC.CAREER_CORRECTION_VALUE_SCHEMA,
            "payloadDigest": "a" * 64, "expectedActiveRevisionId": "wcr.0", "restoreRevisionId": None,
            "purpose": CC.CAREER_CORRECTION_PURPOSE}
    wire.update(overrides)
    return wire


class CareerCorrectionPurposeContractTests(unittest.TestCase):
    """The signer, the typed Core contract and app.py name one purpose; the signer attests nothing else for it."""

    def test_the_three_definitions_are_equal(self):
        self.assertEqual((W.CAREER_CORRECTION_PURPOSE, W.CAREER_CORRECTION_IDENTITY, W.CAREER_CORRECTION_VALUE_SCHEMA),
                         (CC.CAREER_CORRECTION_PURPOSE, CC.CAREER_CORRECTION_IDENTITY,
                          CC.CAREER_CORRECTION_VALUE_SCHEMA))
        if app is not None:
            self.assertEqual((app.CC_PURPOSE, app.CC_IDENTITY, app.CC_VALUE_SCHEMA),
                             (CC.CAREER_CORRECTION_PURPOSE, CC.CAREER_CORRECTION_IDENTITY,
                              CC.CAREER_CORRECTION_VALUE_SCHEMA))
        self.assertEqual(W.SIGNER_PURPOSES, frozenset({C.LONG_TERM_PERSONAL_PROJECT_RECALL,
                                                       W.RELATIONSHIP_ORIGIN_PURPOSE, W.CAREER_CORRECTION_PURPOSE}))
        signer = W.CareerCorrectionActionV1(*(_wire()[k] for k in CC._WIRE))
        self.assertEqual(signer.action_digest, CC.from_wire(_wire()).action_digest)

    def parse(self, action):
        with self.assertRaises(W.ProtocolError) as caught:
            W.parse_issue_request({"challengeId": "och.x", "action": action, "assertion": {}, "ownerCredential": {}})
        return caught.exception.code

    def test_the_purpose_is_domain_separated(self):
        codename = {"memoryClass": "SYNTHETIC_PROJECT_CODENAME_FACT", "subjectNamespace": "project.synthetic",
                    "subjectKey": "codename", "valueSchema": "ProjectCodenameV1"}
        refused = {
            "the correction tuple under the codename purpose": _wire(purpose=C.LONG_TERM_PERSONAL_PROJECT_RECALL),
            "the correction tuple under the origin purpose": _wire(purpose=W.RELATIONSHIP_ORIGIN_PURPOSE),
            "another tuple under the correction purpose": _wire(**codename),
            "another value schema": _wire(valueSchema="OwnerRelationshipOriginV1"),
            "CREATE": _wire(operation=C.CREATE, expectedActiveRevisionId=None),
            "FORGET": _wire(operation=C.FORGET),
            "an unknown purpose": _wire(purpose="OWNER_CAREER_CORRECTION_V2"),
        }
        for name, action in refused.items():
            with self.subTest(name):
                self.assertEqual(self.parse(action), "INVALID_ACTION")
        # a well-formed correction action passes the action check (and stops at the empty assertion)
        self.assertEqual(self.parse(_wire()), "INVALID_ASSERTION")


@unittest.skipUnless(X.POSIX and CT is not None, "ownership and modes are POSIX; the Core API needs its requirements")
class CareerCorrectionSignerTests(unittest.TestCase):
    _H = V.FirstMemoryDevVerticalTests                       # the signer harness helpers, without its tests
    copy_db = staticmethod(_H.copy_db)
    forget_first_interaction = _H.forget_first_interaction
    register_owner = _H.register_owner
    set_config = _H.set_config
    make_core = _H.make_core
    record_ledger_advance = _H.record_ledger_advance
    paths = _H.paths
    host = _H.host
    owner_signs = _H.owner_signs
    journal_ops = _H.journal_ops
    _B = CT.Base if CT is not None else object               # the Core API correction fixture
    if CT is not None:
        intake = _B.intake
        fixture = _B.fixture
        propose = _B.propose
        code = _B.code
        dump = _B.dump
        rows = _B.rows
        visible_companies = _B.visible_companies

    def setUp(self):
        V.FirstMemoryDevVerticalTests.setUp(self)
        CT.Base.setUp(self)
        self.register_owner()
        host = self.host()
        registration = host._registration()
        registry_root, head, epoch = host._authority()
        signer = host._signer
        ledger_epoch = R.ledger_epoch_id(epoch, HOST.ENVIRONMENT)
        owner_context = K.AcceptanceContextV1(
            deployment_environment=HOST.ENVIRONMENT, authority_domain=signer.authority_domain,
            logical_owner_id=signer.logical_owner_id, owner_principal=registration.owner_principal,
            rp_id=registration.rp_id, origin=registration.origin, policy_version=signer.policy_version,
            registry_tuple_version=registration.registry_tuple_version, ledger_epoch=ledger_epoch,
            privacy_notice_version=registration.privacy_notice_version,
            broker_releases=frozenset(registration.broker_releases))
        authority_context = A.AuthorityVerificationContextV1(
            environment=HOST.ENVIRONMENT, purpose=A.NEW_ADMISSION, registry_root=registry_root,
            trusted_minimum_registry_version=head["registryVersion"], expected_recovery_epoch=epoch,
            policy_version=signer.policy_version)
        self.challenge_context = {
            "protocol": OP.PROTOCOL, "schemaVersion": K.CHALLENGE_V2_SCHEMA_VERSION,
            "ownerPrincipal": registration.owner_principal,
            "privacyNoticeVersion": registration.privacy_notice_version, "rpId": registration.rp_id,
            "deploymentEnvironment": HOST.ENVIRONMENT, "authorityDomain": signer.authority_domain,
            "logicalOwnerId": signer.logical_owner_id, "policyVersion": signer.policy_version,
            "registryTupleVersion": registration.registry_tuple_version, "ledgerEpoch": ledger_epoch}
        self.uses = HOST.SignerEvidenceUseLedgerV1(self.transport)
        self.real = CCA.CareerCorrectionAuthorityV1(
            owner_context=owner_context, authority_context=authority_context, registry_provider=lambda: head,
            evidence_use_ledger=self.uses, refusal=app.CorrectionRefused)
        patch = mock.patch.object(app, "_cc_authority", self.real)
        patch.start()
        self.addCleanup(patch.stop)

    # ---- the owner's workstation ceremony (D-15), synthetic ---------------------------------------------------
    def approve(self, proposal, signer=None):
        """Review -> the owner signs the challenge for exactly this proposal -> the K-ROOT signer issues evidence."""
        challenge = CCA.challenge_for(proposal["action"], self.challenge_context, now=NOW)
        offer = {"webauthnChallenge": challenge.webauthn_challenge().hex()}
        answer = (signer or self.owner_signs)(offer)
        credential = dict(self.public["credential"])
        result = self.transport.issue({"challengeId": challenge["challengeId"], "action": proposal["action"],
                                       "assertion": answer["assertion"], "ownerCredential": credential,
                                       "challenge": json.loads(challenge.canonical_bytes())})
        if result.get("status") != "ISSUED":
            return None, result
        return {"evidence": result["evidence"], "challenge": challenge.canonical_bytes().decode("ascii"),
                "challengeRecord": result["challengeRecord"], "assertion": answer["assertion"],
                "ownerCredential": credential}, result

    def apply(self, proposal, approval):
        return app.post_world_correction_apply({"proposal_id": proposal["proposal_id"], "approval": approval},
                                               x_lilith_os_write=CT.WRITE_TOKEN)

    def use_status(self, approval):
        record = self.uses.lookup(approval["evidence"]["evidenceId"])
        return None if record is None else record.get("state")

    # ---- tests -----------------------------------------------------------------------------------------------
    def test_one_owner_approved_correction_applies_through_the_real_signer(self):
        b = self.fixture()["Synthetic Test Org B"]
        proposal = self.propose("retract", [{"kind": "application", "ref": b}])
        approval, _ = self.approve(proposal)
        result = self.apply(proposal, approval)
        self.assertTrue(result["authority_confirmed"], result)
        self.assertNotIn("Synthetic Test Org B", self.visible_companies())
        self.assertEqual(self.journal_ops(), ["GENESIS"] + ISSUED + ["RESERVE", "CONFIRM"])
        self.assertEqual(self.rows("SELECT evidence_id FROM world_correction")[0][0],
                         approval["evidence"]["evidenceId"])
        self.assertEqual(self.use_status(approval), "CONSUMED")

    def test_an_agent_cannot_approve(self):
        b = self.fixture()["Synthetic Test Org B"]
        proposal = self.propose("retract", [{"kind": "application", "ref": b}], client=CT.OWNER_TOKEN)
        # an authenticator the owner never registered: the signer issues nothing
        foreign = V.Path(self.tmp.name) / "foreign"
        foreign.mkdir(mode=0o700)
        V.OWNER.create(foreign / "k", foreign / "p.json", now=NOW)
        approval, refused = self.approve(proposal, signer=lambda offer: self.owner_signs(offer, key=foreign / "k"))
        self.assertIsNone(approval)
        self.assertNotEqual(refused.get("status"), "ISSUED")
        self.assertEqual(self.journal_ops(), ["GENESIS"])
        # evidence an agent fabricates or edits is refused by the verifier
        genuine, _ = self.approve(proposal)
        forged = {**genuine, "evidence": {**genuine["evidence"], "evidenceId": "aev.forged"}}
        status, detail = self.code(lambda: self.apply(proposal, forged))
        self.assertEqual(status, 403)
        self.assertTrue(detail.startswith("OWNER_EVIDENCE_REJECTED:"), detail)
        # and an agent's credential can never call apply, whatever it carries
        tokens = (app._request_client.set((CT.OWNER_TOKEN, None)),
                  app._request_route.set(("POST", "/os/world/corrections/apply")))
        try:
            self.assertEqual(self.code(lambda: app.post_world_correction_apply(
                {"proposal_id": proposal["proposal_id"], "approval": genuine}, x_lilith_os_write=None))[0], 403)
        finally:
            app._request_route.reset(tokens[1])
            app._request_client.reset(tokens[0])
        self.assertIn("Synthetic Test Org B", self.visible_companies())
        self.assertEqual(self.rows("SELECT COUNT(*) FROM world_correction")[0][0], 0)
        self.assertIsNone(self.use_status(genuine))                       # never reserved

    def test_wrong_target_is_refused_and_a_duplicate_is_idempotent(self):
        apps = self.fixture()
        p1 = self.propose("retract", [{"kind": "application", "ref": apps["Synthetic Test Org B"]}])
        p2 = self.propose("confirm", [{"kind": "application", "ref": apps["Synthetic Org A"]}])
        a1, _ = self.approve(p1)
        status, detail = self.code(lambda: self.apply(p2, a1))           # p1's approval names p1's action only
        self.assertEqual(status, 403)
        self.assertTrue(detail.startswith("OWNER_EVIDENCE_REJECTED:"), detail)
        first = self.apply(p1, a1)
        again = self.apply(p1, a1)                                       # the same approval, delivered twice
        self.assertEqual((again["correction_id"], again["replayed"]), (first["correction_id"], True))
        self.assertEqual(self.journal_ops(), ["GENESIS"] + ISSUED + ["RESERVE", "CONFIRM"])   # used once
        # a replayed owner assertion cannot buy a second issuance for another proposal
        captured = {}

        def once(offer):
            captured.setdefault("answer", self.owner_signs(offer))
            return captured["answer"]

        self.approve(p2, signer=once)
        approval, refused = self.approve(p2, signer=once)
        self.assertIsNone(approval)
        self.assertIn("OWNER", json.dumps(refused))

    def test_an_expired_proposal_is_refused_before_the_evidence_is_used(self):
        b = self.fixture()["Synthetic Test Org B"]
        proposal = self.propose("retract", [{"kind": "application", "ref": b}])
        approval, _ = self.approve(proposal)
        later = app._cc_stamp(app.datetime.now(app.timezone.utc) + timedelta(hours=app.CC_TTL_HOURS + 1))
        with mock.patch.object(app, "_cc_stamp", lambda *a: later):
            self.assertEqual(self.code(lambda: self.apply(proposal, approval)), (410, "PROPOSAL_EXPIRED"))
        self.assertIsNone(self.use_status(approval))
        self.assertIn("Synthetic Test Org B", self.visible_companies())

    def test_approvals_apply_in_order_and_a_moved_revision_releases_the_evidence(self):
        apps = self.fixture()
        p1 = self.propose("retract", [{"kind": "application", "ref": apps["Synthetic Test Org B"]}])
        p2 = self.propose("confirm", [{"kind": "application", "ref": apps["Synthetic Org A"]}])
        a1, _ = self.approve(p1)
        a2, _ = self.approve(p2)
        self.apply(p1, a1)
        self.assertEqual(self.code(lambda: self.apply(p2, a2)), (409, "REVISION_MOVED"))
        self.assertEqual(self.use_status(a2), "ABANDONED")
        self.assertEqual(self.journal_ops(), ["GENESIS"] + ISSUED + ISSUED + ["RESERVE", "CONFIRM", "RESERVE",
                                                                             "ABANDON"])

    def test_a_failed_apply_rolls_back_and_releases_the_evidence(self):
        b = self.fixture()["Synthetic Test Org B"]
        proposal = self.propose("retract", [{"kind": "application", "ref": b}])
        approval, _ = self.approve(proposal)
        before = self.dump()

        def fault(point):
            if point == "after_correction_row":
                raise RuntimeError("TEST_ONLY fault")

        with mock.patch.object(app, "_cc_fault", fault), self.assertRaises(RuntimeError):
            self.apply(proposal, approval)
        self.assertEqual(self.dump(), before)
        self.assertEqual(self.use_status(approval), "ABANDONED")
        self.assertIn("Synthetic Test Org B", self.visible_companies())


if __name__ == "__main__":
    unittest.main()
