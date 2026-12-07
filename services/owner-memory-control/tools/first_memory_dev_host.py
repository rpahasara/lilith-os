#!/usr/bin/env python3
"""First Memory DEV host: one owner-run runtime connection from a conversation turn to canonical L04 and back.

A narrow, separate runtime (never the `/os/conversation` relay, never Hermes, never the Next.js UI). It composes the
accepted `first_memory_conversation.FirstMemoryConversationV1` with real DEV components only:

- the ONE authoritative Privacy DB (F9c2 `f9-drill/privacy_governance.f9drill.db`) behind the current-boot
  `PrivacyFreshnessGate` (`PrivacyBindingV1`: the stale Core API path, a changed boot, an older store or a pending
  FORGET refuse explicitly);
- the F9c2 cognitive (L04) DB with the durable admission link (`first_memory_l04_migration.py`);
- the governed project-codename tuple (`GOVERNED_TUPLE`) and the owner-provided relationship-origin tuple
  (`ORIGIN_TUPLE`; schema v3, `relationship_origin_migration`), never the suppressed First Interaction identity, and
  the server-owned canonical config (`lilith_memory.config.load`): creation of each kind stays DISABLED until the
  owner sets `canonicalLtmEnabled` and that kind's capability in that root-owned file;
- the root-installed owner registration (`/etc/lilith-owner-proof-dev/owner-registration.json`) for the owner
  principal, RP, settings and registered PUBLIC credentials;
- the installed K-ROOT trust anchor and registry (`/etc/lilith-authority-dev`) for the L04 V2 authority contexts;
- the real authority signer, reached ONLY through the root bridge on inherited fd 3
  (`lilith_authority_root.cli.run_first_memory`, form `lilith-authority-ledger-dev first-memory`): governed
  `ISSUE_OWNER_EVIDENCE` and the evidence-use operations. The host never sends a hold snapshot; the bridge adds the
  one it reads itself.

Identity: this process holds NO root privilege at any time. The root bridge (release code only) checks that this
host's tree is root-controlled, then forks it and drops it permanently to `lilith` (real, effective and saved uid/gid;
no supplementary groups) before exec. The host refuses to run if any of its uids or gids is 0, so it can neither
regain root nor change the code root runs. Every database file it touches is written as `lilith`.

Closed forms (one turn per invocation; text on stdin, one JSON object per line on stdout):

    remember <session>    stdin: the utterance, then (after the printed offer) the owner's assertion JSON
    recall   <session>    stdin: the utterance, or exactly `hermes_memory_context.CONTEXT_REQUEST` for the read-only
                          canonical memory context of a new conversation (every ACCEPTED kind, never chat history)
    career-correction <proposalId>
                          Cognitive Integrity (ADR-0017): the owner approves one PENDING career-correction proposal.
                          The printed offer names the proposal and the WebAuthn challenge; stdin: the owner's
                          assertion JSON. The signer issues evidence, the host verifies it in full, RESERVEs it on
                          the signer ledger, commits through the Core API (which verifies the owner's proof itself)
                          and CONFIRMs, or ABANDONs on a refusal. A journal makes an interrupted turn recoverable.

Nothing here signs, holds a key, chooses a signed digest, or reads a private key. A refusal is explicit.

    owner-run host != authority;  admitted != true;  recall reads canonical storage only
"""

from __future__ import annotations

import json
import os
import re
import socket
import struct
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Protocol

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
for _path in (ROOT / "services/core-api", ROOT / "services/owner-memory-control", ROOT / "services/authority-dev",
              ROOT / "services/recovery-witness"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from lilith_authority_dev import profile as SIGNER_PROFILE  # noqa: E402
from lilith_authority_dev import protocol as AP  # noqa: E402
from lilith_authority_host import inputs as HI  # noqa: E402
from lilith_memory import canonical_authority as CA  # noqa: E402
from lilith_memory import canonical_contracts as C  # noqa: E402
from lilith_memory import canonical_store  # noqa: E402
from lilith_memory import career_correction as CC  # noqa: E402
from lilith_memory import config as CONFIG  # noqa: E402
from lilith_memory import learning_v2  # noqa: E402
from lilith_memory import memory_action_v2 as MA  # noqa: E402
from lilith_memory import memory_v2  # noqa: E402
from lilith_memory import owner_proof as OP  # noqa: E402
from lilith_memory import privacy_freshness as F  # noqa: E402
from lilith_memory import privacy_governance as PG  # noqa: E402
from lilith_owner_memory import accepted_read_v2 as AR  # noqa: E402
from lilith_owner_memory import authority_contracts as A  # noqa: E402
from lilith_owner_memory import career_correction_authority as CCA  # noqa: E402
from lilith_owner_memory import contracts as K  # noqa: E402
from lilith_owner_memory import first_memory_conversation as FMC  # noqa: E402
from lilith_owner_memory import hermes_memory_context as HMC  # noqa: E402
from lilith_owner_memory import l04_v2_adapter as AD  # noqa: E402
from lilith_owner_memory import recovery_contracts as R  # noqa: E402

ENVIRONMENT = "dev"
DRILL = Path("/home/lilith/.hermes/lilith-os-dev/f9-drill")
# The governed DEV_SYNTHETIC project-codename tuple: the one identity the signer, L04 and the accepted read compose.
GOVERNED_TUPLE = memory_v2.MemoryTuplePolicyV1(
    memory_class="SYNTHETIC_PROJECT_CODENAME_FACT", subject_namespace="project.synthetic", subject_key="codename",
    value_schema=learning_v2.VALUE_SCHEMA, capability=C.CANONICAL_MEMORY_PROJECT_CODENAME_MUTATE,
    read_allowed=True, write_allowed=True)
# The owner-provided relationship-origin tuple (memory_action_v2.RELATIONSHIP_ORIGIN); its statement is the owner's.
ORIGIN_TUPLE = memory_v2.MemoryTuplePolicyV1(
    *MA.RELATIONSHIP_ORIGIN_IDENTITY, value_schema=MA.RELATIONSHIP_ORIGIN_VALUE_SCHEMA,
    capability=MA.CANONICAL_MEMORY_RELATIONSHIP_ORIGIN_CREATE, read_allowed=True, write_allowed=True)
TUPLES = (GOVERNED_TUPLE, ORIGIN_TUPLE)
KIND_CAPABILITY = {FMC.CODENAME.name: GOVERNED_TUPLE.capability, FMC.RELATIONSHIP_ORIGIN.name: ORIGIN_TUPLE.capability}


@dataclass(frozen=True)
class HostPathsV1:
    """Every fixed path. The defaults are DEV; TEST passes temporary ones (and the matching stale/authoritative)."""

    privacy_db: Path = FMC.AUTHORITATIVE_PRIVACY_DB
    authoritative_privacy_db: Path = FMC.AUTHORITATIVE_PRIVACY_DB    # PrivacyBindingV1 refuses any other DB
    stale_privacy_db: Path = FMC.STALE_PRIVACY_DB
    cognitive_db: Path = DRILL / "cognitive_memory.f9drill.db"
    actor_secret: Path = DRILL / "actor-authority.f9drill.key"
    privacy_secret: Path = DRILL / "privacy-authority.f9drill.key"
    canonical_config: Path = Path("/etc/lilith-first-memory-dev/canonical-config.json")
    host_root: Path = Path("/")          # where /etc/lilith-authority-dev and /etc/lilith-owner-proof-dev live
    host_owner_uid: int = 0
    # career corrections: the pending signer-use journal (the Core API connection arrives from root on fd 4)
    correction_journal: Path = DRILL / "career-correction.journal.json"


DEV_PATHS = HostPathsV1()

# OWNER_PROD (D-7, owner decision 2026-11-05: isolated canonical store). The canonical store, its Privacy DB and its
# two NEW secrets live in a directory of their own on `lilith-01`, created empty by the inert install (R3b). LILITH's
# live Core API stores and her two 15B2a keys in `PROD_LIVE_DATA` are never opened, migrated or reused; the host
# refuses (PROD_PATH_IN_LIVE_DATA) if any PROD store path is inside that directory. The canonical-config path is the
# DEV one (naming debt). The stale path is one PROD never has; the binding refuses if it ever appears.
PROD_CANONICAL = Path("/home/lilith/.hermes/lilith-os/canonical")
PROD_LIVE_DATA = Path("/home/lilith/.hermes/lilith-os/data")
PROD_PATHS = HostPathsV1(
    privacy_db=PROD_CANONICAL / "privacy_governance.db",
    authoritative_privacy_db=PROD_CANONICAL / "privacy_governance.db",
    stale_privacy_db=PROD_CANONICAL / "privacy_governance.stale.db", cognitive_db=PROD_CANONICAL / "cognitive_memory.db",
    actor_secret=PROD_CANONICAL / "actor_authority.key", privacy_secret=PROD_CANONICAL / "privacy_authority.key",
    correction_journal=PROD_CANONICAL / "career-correction.journal.json")
STORE_FIELDS = ("privacy_db", "authoritative_privacy_db", "stale_privacy_db", "cognitive_db", "actor_secret",
                "privacy_secret", "correction_journal")


def prod_live_data_reason(paths: HostPathsV1) -> str | None:
    """None, or PROD_PATH_IN_LIVE_DATA when any store path of an OWNER_PROD host lies in LILITH's live data directory
    (under `host_root`, so a TEST root is judged the same way)."""
    live = Path(os.path.normpath(Path(paths.host_root) / PROD_LIVE_DATA.relative_to("/")))
    for field in STORE_FIELDS:
        path = Path(os.path.normpath(getattr(paths, field)))
        if path == live or live in path.parents:
            return "PROD_PATH_IN_LIVE_DATA"
    return None
PRIVACY_ENVIRONMENT = {"dev": "DEV_SYNTHETIC", "prod": "OWNER_PROD"}


class HostRefused(RuntimeError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _need(condition: bool, code: str) -> None:
    if not condition:
        raise HostRefused(code)


# ------------------------------------------------------------------------------------------------- identity ---

BRIDGE_FD = 3                       # lilith_authority_root.cli.BRIDGE_FD


def unprivileged_reason(resuid: tuple[int, int, int] | None = None,
                        resgid: tuple[int, int, int] | None = None) -> str | None:
    """None only when no real, effective or saved uid/gid is 0 (so root can never be regained)."""
    resuid = os.getresuid() if resuid is None else resuid
    resgid = os.getresgid() if resgid is None else resgid
    return "HOST_HAS_ROOT_IDENTITY" if 0 in resuid or 0 in resgid else None


# ------------------------------------------------------------------------------------------------- signer ---

class SignerTransportV1(Protocol):
    def issue(self, payload: Mapping[str, Any]) -> Mapping[str, Any]: ...

    def use(self, operation: str, payload: Mapping[str, Any]) -> Mapping[str, Any]: ...


class BridgeTransportV1:
    """The host side of the root bridge: one length-prefixed JSON request, one response. No hold snapshot."""

    def __init__(self, conn: socket.socket):
        self._conn = conn

    def _call(self, operation: str, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        body = json.dumps({"operation": operation, "payload": dict(payload)}, sort_keys=True,
                          separators=(",", ":")).encode("utf-8")
        _need(len(body) <= AP.MAX_FRAME_BYTES, "BRIDGE_REQUEST_TOO_LARGE")
        self._conn.sendall(struct.pack(">I", len(body)) + body)
        header = self._recv(4)
        length = struct.unpack(">I", header)[0]
        if not 0 < length <= AP.MAX_FRAME_BYTES:
            raise ValueError("invalid bridge response length")
        value = json.loads(self._recv(length))
        if not isinstance(value, dict):
            raise ValueError("invalid bridge response")
        return value

    def _recv(self, size: int) -> bytes:
        data = b""
        while len(data) < size:
            chunk = self._conn.recv(size - len(data))
            if not chunk:
                raise OSError("the bridge closed")
            data += chunk
        return data

    def issue(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._call(AP.ISSUE_OWNER_EVIDENCE, payload)

    def use(self, operation: str, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._call(operation, payload)


def action_dict(action: C.FrozenMemoryActionV1) -> dict[str, Any]:
    return {"schemaVersion": action.schema_version, "actorRefId": action.actor_ref_id, "operation": action.operation,
            "memoryClass": action.memory_class, "subjectNamespace": action.subject_namespace,
            "subjectKey": action.subject_key, "valueSchema": action.value_schema,
            "payloadDigest": action.payload_digest, "expectedActiveRevisionId": action.expected_active_revision_id,
            "restoreRevisionId": action.restore_revision_id, "purpose": action.purpose}


class SignerIssuerV1:
    """`first_memory_conversation.OwnerEvidenceIssuerV1` on the governed signer: it journals PREPARE/CONSUME/ISSUE
    itself at issue time (single use), so `prepare` only keeps the exact challenge for the issue request."""

    def __init__(self, transport: SignerTransportV1):
        self._transport = transport
        self._challenges: dict[str, dict[str, Any]] = {}

    def prepare(self, challenge_json: bytes) -> None:
        challenge = json.loads(challenge_json)
        self._challenges[challenge["challengeId"]] = challenge

    def issue(self, challenge_id: str, action: C.FrozenMemoryActionV1, assertion: Mapping[str, Any],
              credential: Mapping[str, Any]) -> FMC.IssuedEvidenceV1:
        challenge = self._challenges.pop(challenge_id, None)
        if challenge is None:
            raise FMC.FirstMemoryRefused("CHALLENGE_NOT_PREPARED")
        try:
            result = self._transport.issue({
                "challengeId": challenge_id, "action": action_dict(action), "assertion": dict(assertion),
                "ownerCredential": dict(credential), "challenge": challenge})      # the bridge adds the hold snapshot
        except (OSError, ValueError) as exc:
            raise FMC.FirstMemoryRefused("SIGNER_UNREACHABLE:" + type(exc).__name__) from exc
        if not isinstance(result, Mapping) or result.get("status") != "ISSUED":
            value = result if isinstance(result, Mapping) else {}
            reason = str(value.get("reason") or value.get("status") or "SIGNER_REFUSED")
            detail = value.get("detail")                                    # a closed reason code, never a value
            raise FMC.FirstMemoryRefused(reason if not isinstance(detail, str) else f"{reason}:{detail}")
        return FMC.IssuedEvidenceV1(dict(result["evidence"]), dict(result["challengeRecord"]))


@dataclass(frozen=True)
class UseResultV1:
    status: str
    reason: Optional[str] = None
    record: Optional[Mapping[str, Any]] = None


class SignerEvidenceUseLedgerV1:
    """The authority-side evidence-use ledger the L04 V2 adapter and accepted read need (reserve, confirm, abandon,
    lookup), served by the signer's durable, witness-backed ledger."""

    def __init__(self, transport: SignerTransportV1):
        self._transport = transport

    def _write(self, operation: str, expected: str, **fields: Any) -> UseResultV1:
        try:
            result = self._transport.use(operation, dict(fields))             # the bridge adds the hold snapshot
        except (OSError, ValueError) as exc:
            return UseResultV1("REFUSED", "SIGNER_UNREACHABLE:" + type(exc).__name__)
        if not isinstance(result, Mapping) or result.get("status") != expected:
            return UseResultV1("REFUSED", str((result or {}).get("reason") or (result or {}).get("status")))
        return UseResultV1(expected, None, result.get("record"))

    def reserve(self, *, evidence_id: str, evidence_digest: str, challenge_id: str, proposal_ref_id: str,
                action_digest: str) -> UseResultV1:
        return self._write(AP.RESERVE_EVIDENCE_USE, "RESERVED", evidenceId=evidence_id, evidenceDigest=evidence_digest,
                           challengeId=challenge_id, proposalRefId=proposal_ref_id, actionDigest=action_digest)

    def confirm(self, *, evidence_id: str, proposal_ref_id: str, admission_id: str, revision_id: str) -> UseResultV1:
        return self._write(AP.CONFIRM_EVIDENCE_USE, "CONSUMED", evidenceId=evidence_id, proposalRefId=proposal_ref_id,
                           admissionId=admission_id, revisionId=revision_id)

    def abandon(self, *, evidence_id: str, proposal_ref_id: str) -> UseResultV1:
        return self._write(AP.ABANDON_EVIDENCE_USE, "ABANDONED", evidenceId=evidence_id, proposalRefId=proposal_ref_id)

    def lookup(self, evidence_id: Any) -> Mapping[str, Any] | None:
        if not isinstance(evidence_id, str):
            return None
        try:
            result = self._transport.use(AP.LOOKUP_EVIDENCE_USE, {"evidenceId": evidence_id})
        except (OSError, ValueError):
            return None                                                     # fail closed: no use record
        if not isinstance(result, Mapping) or result.get("status") != "OK" or result.get("use") is None:
            return None
        return dict(result["use"])


# --------------------------------------------------------------------------------------------- composition ---

@dataclass(frozen=True)
class ComposedV1:
    conversation: FMC.FirstMemoryConversationV1
    creation_enabled: bool                                 # the root-owned canonical config, read for this turn
    registered_credentials: tuple[Mapping[str, Any], ...]  # the registered owner PUBLIC credentials
    enabled_kinds: frozenset = frozenset()                 # the kinds whose capability that config activates
    hermes_floor: Callable[[str], bool] = lambda kind: False  # a FORGET of that kind also erases the Hermes store


class FirstMemoryDevHostV1:
    """Builds a FRESH composition per `compose()` from fixed inputs; holds no memory or session state itself."""

    def __init__(self, *, transport: SignerTransportV1, paths: HostPathsV1 = DEV_PATHS,
                 freshness: Optional[F.PrivacyFreshnessGate] = None,
                 now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc), environment: str = ENVIRONMENT):
        _need(environment in PRIVACY_ENVIRONMENT, "DEPLOYMENT_INVALID")
        if environment == "prod":
            reason = prod_live_data_reason(paths)
            _need(reason is None, reason or "")
        self._transport, self._paths, self._freshness, self._now = transport, paths, freshness, now_fn
        self._env = environment
        self._signer = SIGNER_PROFILE.runtime_profile(environment)

    # inputs, re-read per composition ------------------------------------------------------------------------

    def _registration(self) -> HI.OwnerRegistrationV1:
        registration, reason = HI.read_owner_registration(environment=self._env, root=self._paths.host_root,
                                                          owner_uid=self._paths.host_owner_uid)
        _need(registration is not None, str(reason))
        return registration

    def _authority(self) -> tuple[A.TrustedRegistryRootV1, dict[str, Any], A.RecoveryEpochV1]:
        inputs = HI.read_host_inputs(environment=self._env, root=self._paths.host_root,
                                     owner_uid=self._paths.host_owner_uid)
        _need(inputs.registry_root is not None and inputs.registries, "AUTHORITY_INPUTS_INCOMPLETE")
        head = max(inputs.registries, key=lambda registry: registry["registryVersion"])
        return inputs.registry_root, head, A.RecoveryEpochV1.from_dict(head["recoveryEpoch"])

    def _config(self) -> CONFIG.RuntimeConfig:
        return CONFIG.load(self._paths.canonical_config)

    def _owner_contexts(self, registration: HI.OwnerRegistrationV1,
                        epoch: A.RecoveryEpochV1) -> tuple[K.AcceptanceContextV1, dict[str, Any]]:
        """The owner acceptance context and the V2 challenge context, from the registration and the signer profile."""
        ledger_epoch = R.ledger_epoch_id(epoch, self._env)
        owner_context = K.AcceptanceContextV1(
            deployment_environment=self._env, authority_domain=self._signer.authority_domain,
            logical_owner_id=self._signer.logical_owner_id, owner_principal=registration.owner_principal,
            rp_id=registration.rp_id, origin=registration.origin, policy_version=self._signer.policy_version,
            registry_tuple_version=registration.registry_tuple_version, ledger_epoch=ledger_epoch,
            privacy_notice_version=registration.privacy_notice_version,
            broker_releases=frozenset(registration.broker_releases))
        challenge_context = {
            "protocol": OP.PROTOCOL, "schemaVersion": K.CHALLENGE_V2_SCHEMA_VERSION,
            "ownerPrincipal": registration.owner_principal,
            "privacyNoticeVersion": registration.privacy_notice_version, "rpId": registration.rp_id,
            "deploymentEnvironment": self._env, "authorityDomain": self._signer.authority_domain,
            "logicalOwnerId": self._signer.logical_owner_id, "policyVersion": self._signer.policy_version,
            "registryTupleVersion": registration.registry_tuple_version, "ledgerEpoch": ledger_epoch}
        return owner_context, challenge_context

    def now(self) -> datetime:
        return self._now()

    def correction(self) -> "CorrectionPartsV1":
        """A FRESH career-correction composition: the registration, the K-ROOT inputs and the signer bridge only
        (no canonical memory store and no Privacy binding: a correction touches neither)."""
        registration = self._registration()
        registry_root, head, epoch = self._authority()
        owner_context, challenge_context = self._owner_contexts(registration, epoch)
        uses = SignerEvidenceUseLedgerV1(self._transport)
        authority = CCA.CareerCorrectionAuthorityV1(
            owner_context=owner_context,
            authority_context=A.AuthorityVerificationContextV1(
                environment=self._env, purpose=A.NEW_ADMISSION, registry_root=registry_root,
                trusted_minimum_registry_version=head["registryVersion"], expected_recovery_epoch=epoch,
                policy_version=self._signer.policy_version),
            registry_provider=lambda: head, evidence_use_ledger=uses,
            refusal=lambda code, status=409: HostRefused(code))
        return CorrectionPartsV1(authority, challenge_context, tuple(registration.credentials),
                                 SignerIssuerV1(self._transport), uses,
                                 CorrectionJournalV1(self._paths.correction_journal))

    def compose(self) -> ComposedV1:
        paths = self._paths
        _need(paths.cognitive_db.is_file(), "COGNITIVE_DB_UNAVAILABLE")
        registration = self._registration()
        registry_root, head, epoch = self._authority()
        settings = self._config()
        actor = CA.LocalOwnerAuthority(paths.cognitive_db, paths.actor_secret.read_bytes())
        privacy_store = PG.PrivacyGovernanceStore(paths.privacy_db, paths.privacy_secret.read_bytes(), actor)
        binding = FMC.PrivacyBindingV1(paths.privacy_db, privacy_store, paths.cognitive_db,
                                       authoritative=paths.authoritative_privacy_db, stale=paths.stale_privacy_db,
                                       freshness=self._freshness, environment=PRIVACY_ENVIRONMENT[self._env])
        capabilities = frozenset(t.capability for t in TUPLES) & settings.active_capabilities
        policy = CA.MemoryPolicyStore(paths.cognitive_db, actor, active_capabilities=capabilities)
        consent = CA.ConsentStore(paths.cognitive_db, actor, policy_store=policy)
        rollback = CA.RollbackAuthority(paths.cognitive_db, actor, consent)
        learning = learning_v2.LearningV2Store(
            paths.cognitive_db, privacy_hold_resolver=binding.resolver,
            containment_ready=lambda: settings.canonical_ltm_config_valid, actor_authority=actor,
            policy_store=policy, consent_store=consent)
        tuples = memory_v2.CanonicalTupleRegistry(TUPLES)
        links = AD.L04AdmissionLinkStoreV1(paths.cognitive_db)
        uses = SignerEvidenceUseLedgerV1(self._transport)
        owner_context, challenge_context = self._owner_contexts(registration, epoch)

        def authority_context(purpose: str) -> A.AuthorityVerificationContextV1:
            return A.AuthorityVerificationContextV1(
                environment=self._env, purpose=purpose, registry_root=registry_root,
                trusted_minimum_registry_version=head["registryVersion"], expected_recovery_epoch=epoch,
                policy_version=self._signer.policy_version)

        def store(**overrides: Any) -> canonical_store.CanonicalMemoryStoreV2:
            values = dict(
                enabled_provider=lambda: settings.canonical_ltm_enabled,
                capability_provider=settings.capability_active,
                family_registry=memory_v2.ProposalFamilyRegistry(
                    (learning_v2.V2_PROPOSAL_FAMILY, learning_v2.V1_PROPOSAL_FAMILY,
                     learning_v2.RELATIONSHIP_ORIGIN_PROPOSAL_FAMILY)),
                memory_registry=tuples,
                containment_ready=lambda identity: identity in {t.identity for t in TUPLES},
                actor_authority=actor, policy_store=policy, consent_store=consent, rollback_authority=rollback,
                privacy_hold_resolver=binding.resolver)
            values.update(overrides)
            return canonical_store.CanonicalMemoryStoreV2(paths.cognitive_db, learning, **values)

        def adapter() -> AD.L04V2AdmissionAdapter:
            return AD.L04V2AdmissionAdapter(
                AD.v2_admission_store(store()), owner_context=owner_context,
                authority_context=authority_context(A.NEW_ADMISSION), registry_provider=lambda: head,
                link_store=links, evidence_use_ledger=uses)

        def reader() -> AR.AcceptedMemoryReadFacadeV2:
            facade = memory_v2.CanonicalMemoryReadFacade(
                store(), registry=tuples, consent_store=consent, privacy_hold_resolver=binding.resolver,
                actor_resolver=lambda candidate: candidate == actor.ACTOR)
            return AR.AcceptedMemoryReadFacadeV2(
                facade, store(), owner_context=owner_context,
                authority_context=authority_context(A.HISTORICAL_VERIFICATION), registry_provider=lambda: head,
                challenge_record_provider=links.challenge_record, link_store=links, evidence_use_ledger=uses)

        conversation = FMC.FirstMemoryConversationV1(
            privacy=binding, l04=FMC.L04ComponentsV1(actor, policy, consent, learning), adapter=adapter,
            reader=reader, issuer=SignerIssuerV1(self._transport), tuple_policy=GOVERNED_TUPLE,
            challenge_context=challenge_context, now_fn=self._now, origin_policy=ORIGIN_TUPLE)
        enabled = frozenset(kind for kind, capability in KIND_CAPABILITY.items()
                            if settings.canonical_ltm_enabled and settings.capability_active(capability))
        identity_of = {FMC.CODENAME.name: GOVERNED_TUPLE.identity, FMC.RELATIONSHIP_ORIGIN.name: ORIGIN_TUPLE.identity}

        def hermes_floor(kind: str) -> bool:
            identity = identity_of[kind]
            return PG.HERMES_DEV_CONVERSATION in privacy_store.required_owners(identity[0], identity[1])

        return ComposedV1(conversation, bool(enabled), tuple(registration.credentials), enabled, hermes_floor)


# ---------------------------------------------------------------------------------------------- the turn ---

def remember(host: FirstMemoryDevHostV1, session: str, text: str,
             owner_assertion: Callable[[Mapping[str, Any]], Mapping[str, Any]]) -> dict[str, Any]:
    """One "remember ..." turn (a closed kind): offer -> the owner's assertion over the printed challenge ->
    governed admission. Creation stays refused while the canonical config does not enable that kind."""
    composed = host.compose()
    _need(composed.creation_enabled, "MEMORY_CREATION_NOT_AUTHORIZED")
    conversation = composed.conversation
    offer = conversation.offer(session, text)
    if offer.status != FMC.OFFERED:
        return {"status": offer.status}
    _need(offer.kind in composed.enabled_kinds, "MEMORY_CREATION_NOT_AUTHORIZED")
    answer = owner_assertion({"status": offer.status, "offerId": offer.offer_id, "codename": offer.codename,
                              "kind": offer.kind, "value": offer.value,
                              "webauthnChallenge": offer.webauthn_challenge.hex()})
    _need(isinstance(answer, Mapping) and set(answer) == {"assertion", "credentialRecordId"}, "OWNER_ANSWER_INVALID")
    credential = next((c for c in composed.registered_credentials
                       if c["recordId"] == answer["credentialRecordId"]), None)
    _need(credential is not None, "OWNER_CREDENTIAL_NOT_REGISTERED")
    result = conversation.consent(offer.offer_id, session, dict(answer["assertion"]), credential)
    return {"status": result.status, "reason": result.reason, "proposalRefId": result.proposal_ref_id}


def recall(host: FirstMemoryDevHostV1, session: str, text: str) -> dict[str, Any]:
    """One recall turn on a fresh composition: canonical storage only. The exact context request returns the
    read-only canonical memory context for a new (Hermes) conversation instead."""
    composed = host.compose()
    conversation = composed.conversation
    if text == HMC.CONTEXT_REQUEST:
        return HMC.context_payload(conversation, session, hermes_erasable=composed.hermes_floor)
    result = conversation.recall(session, text)
    return {"status": result.status, "codename": result.codename, "reason": result.reason, "kind": result.kind,
            "value": result.value}


# ------------------------------------------------------------------------------------ career corrections ---
# ADR-0017 D-12..D-15 on the existing chain: the owner's WebAuthn proof over the V2 challenge for exactly one stored
# proposal -> the K-ROOT signer's evidence (ISSUE) -> full verification here -> RESERVE on the signer ledger -> the
# Core API commit (which also checks the owner's proof, then applies atomically against the proposal's base revision)
# -> CONFIRM, or ABANDON when nothing was committed. The signer stays the only approval authority: the commit
# credential is root-only on disk and reaches only this host, from the root bridge, on fd 4. The journal is written
# before the RESERVE and cleared only once the signer use is final. An interrupted turn is resolved by the next one
# through the Core API's fence: under the commit's own write lock the evidence is either already committed (CONFIRM)
# or fenced so that no commit still in flight can land (ABANDON).

CORRECTION_FORM = "career-correction"
CORRECTION_PROPOSAL = re.compile(r"wcp\.[0-9a-f]{24}\Z")                       # app._CC_PROPOSAL_ID
CORRECTION_CLIENT_FIELDS = frozenset({"schemaVersion", "coreApiUrl", "credential"})
CORRECTION_CLIENT_TAG = "first-memory-host"
CORRECTION_CLIENT_FD = 4                                                        # cli.CORRECTION_CLIENT_FD
CORRECTION_CLIENT_MAX = 4096
_LOOPBACK_URL = re.compile(r"http://(127\.0\.0\.1|localhost|\[::1\]):[0-9]{1,5}\Z")
JOURNAL_FIELDS = frozenset({"schemaVersion", "proposalId", "evidenceId", "evidenceDigest", "challengeId",
                            "actionDigest"})
FINAL_USES = frozenset({"CONSUMED", "ABANDONED", "QUARANTINED_BY_RECOVERY"})


class CoreApiClientV1:
    """The host's one Core API connection: loopback only, the `owner-correction-commit` credential, three routes."""

    def __init__(self, url: str, credential: str, *, timeout: float = 30.0):
        self._url, self._credential, self._timeout = url, credential, timeout
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _call(self, method: str, path: str, body: Mapping[str, Any] | None = None) -> tuple[int, Any]:
        data = None if body is None else json.dumps(dict(body), sort_keys=True).encode("utf-8")
        request = urllib.request.Request(self._url + path, data=data, method=method, headers={
            "x-lilith-os-client": self._credential, "x-lilith-os-client-tag": CORRECTION_CLIENT_TAG,
            "content-type": "application/json", "accept": "application/json"})
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                status, raw = response.status, response.read(1 << 20)
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read(1 << 20)
        try:
            return status, json.loads(raw or b"null")
        except ValueError:
            return status, None

    def proposal(self, proposal_id: str) -> tuple[int, Any]:
        return self._call("GET", "/os/world/corrections/proposals/" + proposal_id)

    def commit(self, proposal_id: str, approval: Mapping[str, Any]) -> tuple[int, Any]:
        return self._call("POST", "/os/world/corrections/apply", {"proposal_id": proposal_id, "approval": approval})

    def fence(self, proposal_id: str, evidence_id: str) -> tuple[int, Any]:
        return self._call("POST", "/os/world/corrections/fence", {"proposal_id": proposal_id,
                                                                   "evidence_id": evidence_id})


def correction_client_from_fd(fd: int = CORRECTION_CLIENT_FD) -> CoreApiClientV1:
    """The connection the root bridge hands this host on fd 4 (the root-only file's bytes); the fd is closed here."""
    try:
        with os.fdopen(fd, "rb", closefd=True) as stream:
            raw = stream.read(CORRECTION_CLIENT_MAX + 1)
    except OSError:
        raise HostRefused("CORRECTION_CLIENT_UNAVAILABLE")
    return parse_correction_client(raw)


def parse_correction_client(raw: bytes) -> CoreApiClientV1:
    """A loopback URL and a credential of at least 32 characters, nothing else."""
    try:
        document = json.loads(raw) if len(raw) <= CORRECTION_CLIENT_MAX else None
    except ValueError:
        document = None
    _need(isinstance(document, dict)
          and set(document) == CORRECTION_CLIENT_FIELDS and document["schemaVersion"] == 1
          and isinstance(document["coreApiUrl"], str) and bool(_LOOPBACK_URL.match(document["coreApiUrl"]))
          and isinstance(document["credential"], str) and len(document["credential"]) >= 32,
          "CORRECTION_CLIENT_INVALID")
    return CoreApiClientV1(document["coreApiUrl"], document["credential"])


class CorrectionJournalV1:
    """At most one pending signer use, written durably BEFORE the RESERVE and cleared only once that use is final."""

    def __init__(self, path: Path):
        self._path = Path(path)

    def read(self) -> dict[str, Any] | None:
        try:
            raw = self._path.read_bytes()
        except FileNotFoundError:
            return None
        try:
            value = json.loads(raw)
        except ValueError:
            raise HostRefused("CORRECTION_JOURNAL_INVALID")
        _need(isinstance(value, dict) and set(value) == JOURNAL_FIELDS and value["schemaVersion"] == 1
              and all(isinstance(value[k], str) for k in JOURNAL_FIELDS - {"schemaVersion"})
              and bool(CORRECTION_PROPOSAL.match(value["proposalId"])), "CORRECTION_JOURNAL_INVALID")
        return value

    def write(self, record: Mapping[str, Any]) -> None:
        _need(self.read() is None, "CORRECTION_JOURNAL_PENDING")
        temporary = self._path.with_name(self._path.name + ".tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, json.dumps(dict(record), sort_keys=True).encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, self._path)
        self._sync_directory()

    def clear(self) -> None:
        try:
            os.unlink(self._path)
        except FileNotFoundError:
            return
        self._sync_directory()

    def _sync_directory(self) -> None:
        fd = os.open(self._path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


@dataclass(frozen=True)
class CorrectionPartsV1:
    authority: CCA.CareerCorrectionAuthorityV1
    challenge_context: Mapping[str, Any]
    registered_credentials: tuple[Mapping[str, Any], ...]
    issuer: SignerIssuerV1
    uses: SignerEvidenceUseLedgerV1
    journal: CorrectionJournalV1


def recover_correction(parts: CorrectionPartsV1, client: CoreApiClientV1) -> dict[str, Any] | None:
    """Resolve the journalled signer use, if any, through the Core API's fence (the commit's own write lock):
    committed with this evidence -> CONFIRM; otherwise fenced, so it can never commit -> ABANDON. None when nothing is
    pending; UNRESOLVED (journal kept) when the Core API or the signer cannot answer yet."""
    record = parts.journal.read()
    if record is None:
        return None
    pid, evidence_id = record["proposalId"], record["evidenceId"]
    use = parts.uses.lookup(evidence_id)
    if use is not None and use.get("state") in FINAL_USES:
        parts.journal.clear()
        return {"status": "RECOVERED", "proposalId": pid, "signerUse": use["state"]}
    try:
        status, fenced = client.fence(pid, evidence_id)
    except OSError:
        status, fenced = 0, None
    if status != 200 or not isinstance(fenced, Mapping) or fenced.get("evidence_id") != evidence_id \
            or fenced.get("state") not in ("APPLIED", "FENCED"):
        return {"status": "UNRESOLVED", "proposalId": pid, "reason": "CORE_API_UNAVAILABLE"}
    if fenced["state"] == "APPLIED":
        applied = fenced
        result = parts.uses.confirm(evidence_id=evidence_id, proposal_ref_id=pid,
                                    admission_id=applied["correction_id"], revision_id="wcr.%d" % applied["revision"])
        if result.status != "CONSUMED":
            return {"status": "UNRESOLVED", "proposalId": pid, "reason": "SIGNER_CONFIRM_PENDING"}
        parts.journal.clear()
        return {"status": "RECOVERED", "proposalId": pid, "signerUse": "CONSUMED",
                "correctionId": applied["correction_id"]}
    result = parts.uses.abandon(evidence_id=evidence_id, proposal_ref_id=pid)
    state = "ABANDONED"
    if result.status != "ABANDONED":
        if str(result.reason).startswith("SIGNER_UNREACHABLE"):
            return {"status": "UNRESOLVED", "proposalId": pid, "reason": "SIGNER_UNREACHABLE"}
        use = parts.uses.lookup(evidence_id)              # refused: never reserved, or already final
        if use is not None and use.get("state") not in FINAL_USES:
            return {"status": "UNRESOLVED", "proposalId": pid, "reason": "SIGNER_ABANDON_REFUSED"}
        state = "NOT_RESERVED" if use is None else use["state"]
    parts.journal.clear()
    return {"status": "RECOVERED", "proposalId": pid, "signerUse": state}


def career_correction(host: FirstMemoryDevHostV1, proposal_id: str, client: CoreApiClientV1,
                      owner_assertion: Callable[[Mapping[str, Any]], Mapping[str, Any]]) -> dict[str, Any]:
    """One owner approval of one PENDING proposal. Nothing new starts while an earlier signer use is unresolved."""
    _need(bool(CORRECTION_PROPOSAL.match(proposal_id)), "PROPOSAL_ID_INVALID")
    parts = host.correction()
    recovered = recover_correction(parts, client)
    if recovered is not None and recovered["status"] == "UNRESOLVED":
        return recovered
    status, proposal = client.proposal(proposal_id)
    _need(status == 200 and isinstance(proposal, Mapping), "PROPOSAL_UNAVAILABLE")
    _need(proposal.get("proposal_id") == proposal_id, "PROPOSAL_INTEGRITY")
    _need(proposal.get("status") == "PENDING", "PROPOSAL_NOT_PENDING")
    _need(proposal.get("stale") is False, "PROPOSAL_STALE")
    wire = proposal.get("action_wire")
    try:
        action = CC.from_wire(wire)
    except (C.ContractError, TypeError, ValueError, KeyError):
        raise HostRefused("PROPOSAL_INTEGRITY")
    _need(action.actor_ref_id == proposal_id and action.action_digest == proposal.get("action_digest"),
          "PROPOSAL_INTEGRITY")
    challenge = CCA.challenge_for(wire, parts.challenge_context, now=host.now())
    challenge_json = challenge.canonical_bytes()
    parts.issuer.prepare(challenge_json)
    answer = owner_assertion({"status": "OFFERED", "form": CORRECTION_FORM, "proposalId": proposal_id,
                              "action": proposal.get("action"), "reason": proposal.get("reason"),
                              "preview": proposal.get("preview"), "actionDigest": action.action_digest,
                              "expiresAt": challenge["expiresAt"],
                              "webauthnChallenge": challenge.webauthn_challenge().hex()})
    _need(isinstance(answer, Mapping) and set(answer) == {"assertion", "credentialRecordId"}
          and isinstance(answer["assertion"], Mapping), "OWNER_ANSWER_INVALID")
    credential = next((c for c in parts.registered_credentials
                       if c["recordId"] == answer["credentialRecordId"]), None)
    _need(credential is not None, "OWNER_CREDENTIAL_NOT_REGISTERED")
    issued = parts.issuer.issue(challenge["challengeId"], action, answer["assertion"], credential)
    approval = {"evidence": dict(issued.evidence), "challenge": challenge_json.decode("utf-8"),
                "challengeRecord": dict(issued.challenge_record), "assertion": dict(answer["assertion"]),
                "ownerCredential": dict(credential)}
    verified = parts.authority.verify(wire, approval)          # the full K-ROOT check, before any effect
    parts.journal.write({"schemaVersion": 1, "proposalId": proposal_id, "evidenceId": verified["evidenceId"],
                         "evidenceDigest": verified["evidenceDigest"], "challengeId": verified["challengeId"],
                         "actionDigest": verified["actionDigest"]})
    done = {"proposalId": proposal_id, "recovered": recovered["status"] if recovered else None}
    try:
        parts.authority.reserve(verified, proposal_id)
    except HostRefused as exc:
        settled = recover_correction(parts, client)
        return {**done, "status": "REFUSED", "reason": exc.code, "release": settled and settled["status"]}
    try:
        status, body = client.commit(proposal_id, approval)
    except OSError:                                             # unknown outcome: the next turn resolves it
        return {**done, "status": "INTERRUPTED", "reason": "CORE_API_UNREACHABLE"}
    if status == 200 and isinstance(body, Mapping) and body.get("proposal_id") == proposal_id:
        confirmed = parts.authority.confirm(verified, proposal_id, body["correction_id"], body["revision"])
        if confirmed:
            parts.journal.clear()
        return {**done, "status": "APPLIED", "correctionId": body["correction_id"], "revision": body["revision"],
                "action": body.get("action"), "signerUse": "CONSUMED" if confirmed else "CONFIRM_PENDING"}
    settled = recover_correction(parts, client)                # an answered refusal: nothing committed -> ABANDON
    detail = body.get("detail") if isinstance(body, Mapping) else None
    return {**done, "status": "REFUSED", "reason": detail if isinstance(detail, str) else "CORE_API_%d" % status,
            "release": settled and settled["status"]}


def main(argv: list[str]) -> int:
    def emit(value: Mapping[str, Any]) -> None:
        sys.stdout.write(json.dumps(dict(value), sort_keys=True, separators=(",", ":")) + "\n")
        sys.stdout.flush()

    try:
        if len(argv) != 2 or argv[0] not in ("remember", "recall", CORRECTION_FORM):
            raise HostRefused("USAGE")
        refused = unprivileged_reason()
        _need(refused is None, str(refused))
        bridge = socket.socket(fileno=BRIDGE_FD)
        _need(bridge.family == socket.AF_UNIX, "BRIDGE_UNAVAILABLE")
        environment = HI.read_deployment()[0]          # absent: dev, exactly as before
        paths = PROD_PATHS if environment == "prod" else DEV_PATHS
        host = FirstMemoryDevHostV1(transport=BridgeTransportV1(bridge), environment=environment, paths=paths)

        def owner_assertion(offer: Mapping[str, Any]) -> Mapping[str, Any]:
            emit(offer)
            return json.loads(sys.stdin.readline())

        if argv[0] == CORRECTION_FORM:
            emit(career_correction(host, argv[1], correction_client_from_fd(), owner_assertion))
            return 0
        text = sys.stdin.readline().rstrip("\n")
        if argv[0] == "recall":
            emit(recall(host, argv[1], text))
            return 0
        emit(remember(host, argv[1], text, owner_assertion))
        return 0
    except (HostRefused, FMC.FirstMemoryRefused) as exc:
        print(f"first-memory-dev-host: REFUSED {exc.code}", file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"first-memory-dev-host: REFUSED {type(exc).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
