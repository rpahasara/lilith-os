"""The owner career-correction approval as a frozen action (Cognitive Integrity CI-2, ADR-0017 D-14).

The Core API (`app.py`, section CAREER CORRECTIONS) stores a correction proposal and derives the frozen action the owner
approves with the existing K-ROOT signer, as a plain mapping (app.py is deployed on its own). This module is the same
action as a typed contract, for the owner-evidence verifier, which reuses the unchanged First Memory owner-authority
verification (in the owner memory control service). The signer states the same constants in its own payload
(its protocol module, never imported here); tests pin all three definitions equal.

The approval is a SUPERSEDE of one fixed tuple with its own purpose:
  * payloadDigest binds the exact target list, the expected state of every target, the base revision and the expiry;
  * expectedActiveRevisionId (`wcr.<n>`) binds the correction revision the owner reviewed, so approvals apply in order;
  * actorRefId is the proposal id, so one approval names one proposal.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from typing import Any, Mapping

from . import canonical_contracts as C

CAREER_CORRECTION_PURPOSE = "OWNER_CAREER_CORRECTION"
CAREER_CORRECTION_IDENTITY = ("OWNER_CAREER_CORRECTION", "lilith.core.career", "correction.batch")
CAREER_CORRECTION_VALUE_SCHEMA = "CareerCorrectionBatchV1"
_WIRE = ("schemaVersion", "actorRefId", "operation", "memoryClass", "subjectNamespace", "subjectKey", "valueSchema",
         "payloadDigest", "expectedActiveRevisionId", "restoreRevisionId", "purpose")


@dataclass(frozen=True)
class CareerCorrectionActionV1(C.FrozenMemoryActionV1):
    """The unchanged `FrozenMemoryActionV1` fields and digest encoding, valid only as a SUPERSEDE of the one
    correction tuple with its value schema and purpose (every other field checked by the unchanged base validator)."""

    def validate(self) -> None:
        if self.purpose != CAREER_CORRECTION_PURPOSE:
            raise C.ContractError("purpose is unsupported")
        fields = {f.name: getattr(self, f.name) for f in dataclasses.fields(self)}
        C.FrozenMemoryActionV1(**{**fields, "purpose": C.LONG_TERM_PERSONAL_PROJECT_RECALL}).validate()
        if (self.operation, tuple(self.identity), self.value_schema) != (
                C.SUPERSEDE, CAREER_CORRECTION_IDENTITY, CAREER_CORRECTION_VALUE_SCHEMA):
            raise C.ContractError("career correction is SUPERSEDE of its one tuple only")


def from_wire(wire: Mapping[str, Any]) -> CareerCorrectionActionV1:
    """The typed action from the Core API's wire mapping; refuses anything but the exact field set."""
    if not isinstance(wire, Mapping) or set(wire) != set(_WIRE):
        raise C.ContractError("career correction action fields are invalid")
    action = CareerCorrectionActionV1(*(wire[k] for k in _WIRE))
    action.validate()
    return action
