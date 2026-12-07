"""The owner-evidence verifier for career corrections (Cognitive Integrity CI-2, ADR-0017 D-12..D-14). TEST/DEV only.

The Core API (`app.py`, CAREER CORRECTIONS) refuses every correction apply until an object with
`verify / reserve / confirm / abandon` is installed as `app._cc_authority`. This is that object, built only from the
existing First Memory chain, unchanged:

  * the owner's WebAuthn proof over an `OwnerMemoryChallengeV2` that names the correction action
    (`admission_v2.verify_owner_authority` -> `verifier.verify_owner_proof`);
  * the `OwnerEvidenceV2` the existing K-ROOT signer issued for exactly that action and challenge, checked against the
    trusted registry (`authority_verifier.verify_owner_evidence`);
  * single use on the signer's own durable evidence-use ledger (RESERVE before any effect, CONFIRM after the commit,
    ABANDON on rollback), the same ledger the L04 V2 adapter uses.

No new authority: nothing here signs, holds a key or decides. An agent can never produce an approval: it would need the
owner's authenticator and the signer. `challenge_for` builds the challenge the owner signs for one proposal (the
workstation ceremony, D-15); the Core API itself never builds or holds one.

    owner proof + signer evidence + single use  ->  one correction applied, in order, once
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping

from lilith_memory import career_correction as CC
from lilith_memory import canonical_contracts as C

from . import admission_v2 as V2
from . import authority_contracts as A
from . import contracts as K

APPROVAL_FIELDS = frozenset({"evidence", "challenge", "challengeRecord", "assertion", "ownerCredential"})
CHALLENGE_TTL = timedelta(seconds=60)   # the owner-proof maximum: review first, then sign; the proposal has its own expiry


def _instant(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def request_digest(action: CC.CareerCorrectionActionV1) -> str:
    """What the owner is asked to approve: this proposal's action, nothing else."""
    request = {"protocol": "LILITH_CAREER_CORRECTION_APPROVAL", "proposalId": action.actor_ref_id,
               "actionDigest": action.action_digest}
    return hashlib.sha256(json.dumps(request, sort_keys=True).encode("ascii")).hexdigest()


def challenge_for(action_wire: Mapping[str, Any], challenge_context: Mapping[str, Any], *, now: datetime,
                  challenge_id: str | None = None) -> K.OwnerMemoryChallengeV2:
    """The owner challenge for one correction proposal (the same V2 challenge First Memory uses)."""
    action = CC.from_wire(action_wire)
    return K.OwnerMemoryChallengeV2.from_dict({
        **dict(challenge_context), "challengeId": challenge_id or "och.cc1." + secrets.token_hex(16),
        "actionDigest": action.action_digest, "requestDigest": request_digest(action),
        "payloadDigest": action.payload_digest, "operation": action.operation, "memoryClass": action.memory_class,
        "subjectNamespace": action.subject_namespace, "subjectKey": action.subject_key, "purpose": action.purpose,
        "memoryItemId": action.actor_ref_id, "expectedActiveRevisionId": action.expected_active_revision_id,
        "restoreTargetRevisionId": None, "restoreTargetDigest": None,
        "nonce": base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii"), "issuedAt": _instant(now), "expiresAt": _instant(now + CHALLENGE_TTL)})


class CareerCorrectionAuthorityV1:
    """`app._cc_authority`: owner proof + K-ROOT signer evidence + signer-side single use. Every refusal is
    `refusal(code, status)` (the Core API's `CorrectionRefused`), with a closed code and never a career value."""

    def __init__(self, *, owner_context: K.AcceptanceContextV1, authority_context: A.AuthorityVerificationContextV1,
                 registry_provider: Callable[[], Mapping[str, Any]], evidence_use_ledger: Any,
                 refusal: Callable[..., Exception]):
        for method in ("reserve", "confirm", "abandon"):
            if not callable(getattr(evidence_use_ledger, method, None)):
                raise TypeError("the evidence-use ledger is incomplete")
        self._owner, self._authority = owner_context, authority_context
        self._registry, self._uses, self._refusal = registry_provider, evidence_use_ledger, refusal

    def verify(self, wire: Mapping[str, Any], approval: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(approval, Mapping) or set(approval) != APPROVAL_FIELDS:
            raise self._refusal("OWNER_APPROVAL_MALFORMED", 400)
        try:
            action = CC.from_wire(wire)
        except (C.ContractError, TypeError, ValueError):
            raise self._refusal("PROPOSAL_INTEGRITY", 500)
        challenge = approval["challenge"]
        if not isinstance(challenge, str):
            raise self._refusal("OWNER_APPROVAL_MALFORMED", 400)
        challenge_json = challenge.encode("utf-8")
        try:
            verified = V2.verify_owner_authority(
                owner_context=self._owner, authority_context=self._authority, action=action,
                challenge_json=challenge_json, challenge_record=approval["challengeRecord"],
                assertion=approval["assertion"], owner_credential=approval["ownerCredential"],
                registry=self._registry(), evidence=approval["evidence"], expected_evidence_id=None)
        except V2.Reject as exc:
            raise self._refusal("OWNER_EVIDENCE_REJECTED:" + exc.reason, 403)
        # The challenge must name this proposal's approval request, not another request over the same action.
        if verified.owner.challenge["requestDigest"] != request_digest(action):
            raise self._refusal("OWNER_EVIDENCE_REJECTED:REQUEST_MISMATCH", 403)
        envelope = verified.evidence
        return {"evidenceId": envelope["evidenceId"], "evidenceDigest": verified.evidence_digest,
                "challengeId": envelope["challengeId"], "actionDigest": envelope["actionDigest"],
                "facts": {k: v for k, v in dict(verified.authority_facts).items()
                          if isinstance(v, (str, int, bool)) or v is None}}

    def reserve(self, verified: Mapping[str, Any], proposal_id: str) -> None:
        result = self._uses.reserve(evidence_id=verified["evidenceId"], evidence_digest=verified["evidenceDigest"],
                                    challenge_id=verified["challengeId"], proposal_ref_id=proposal_id,
                                    action_digest=verified["actionDigest"])
        if getattr(result, "status", None) != "RESERVED":
            raise self._refusal("EVIDENCE_ALREADY_USED")

    def confirm(self, verified: Mapping[str, Any], proposal_id: str, correction_id: str, revision: int) -> bool:
        result = self._uses.confirm(evidence_id=verified["evidenceId"], proposal_ref_id=proposal_id,
                                    admission_id=correction_id, revision_id="wcr.%d" % revision)
        return getattr(result, "status", None) == "CONSUMED"

    def abandon(self, verified: Mapping[str, Any], proposal_id: str) -> None:
        self._uses.abandon(evidence_id=verified["evidenceId"], proposal_ref_id=proposal_id)
