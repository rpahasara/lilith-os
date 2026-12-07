#!/usr/bin/env python3
"""CI2: the DEV release contract `UPGRADE_CI2_CAREER_CORRECTION_DEV_SYNTHETIC` (pure; SOURCE ONLY; PREPARED).

Record: docs/architecture/cognitive-integrity-ci2-dev-transition.md. Nothing here is authorized to run on a host.

OLD is the installed OWNER_PROD P3 release (88a1168, archive 53ae457b). NEW is the attested build of the Cognitive
Integrity signer source's merge into main (rpahasara/lilith-os#477, merge 0e37418): built A = B on Windows and WSL,
attestation REPRODUCED, exactly as P3 pinned its NEW after #312. Its payload differs from OLD in exactly these 2
members and the release manifest: the career-correction purpose (`lilith_authority_dev/protocol.py`) and the First
Memory bridge form that hands the root-only commit credential to the career-correction host
(`lilith_authority_root/cli.py`). None is added or removed; units, tmpfiles, CLIs, lock, wheels and every recovery
witness member are byte-identical, so archive layout v3 and `install_authority_dev_v3` apply unchanged.

No witness member changes, but the witness unit follows the shared `current` selector, so the transition starts the
witness from NEW before the signer, the P3 order. The DEV host keeps DEV_SYNTHETIC: it has no `deployment.json`.

    contract != authorization;  a staged release != a selected release != an accepted incarnation
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path
from typing import Mapping, Optional

HERE = Path(__file__).resolve().parent
if not str(globals().get("__file__", "")).startswith("<mb6-bundle:") and str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import owner_prod_signer_upgrade as P3  # noqa: E402

MODE = "UPGRADE_CI2_CAREER_CORRECTION_DEV_SYNTHETIC"

# ------------------------------------------------------------------ releases ---
OLD_RELEASE = P3.NEW_RELEASE                                     # 88a1168 (P3 F7)
OLD_MANIFEST_SHA256 = P3.NEW_MANIFEST_SHA256
OLD_ARCHIVE_SHA256 = P3.NEW_RELEASE_ATTESTATION["archiveSha256"]
# The independently attested build of the #477 merge (A = B on Windows and WSL, attestation REPRODUCED).
NEW_RELEASE: Optional[str] = "0e37418856de56e75b95c4b701565a700c438fb7"
NEW_MANIFEST_SHA256: Optional[str] = "bb36e4da5fc6cb8dce0d524932fac4f5e0f99efbdf3b1030f774e7b5273ab669"
# Build provenance (a record only; the archive is verified by its builder stamp and NEW_MANIFEST_SHA256).
NEW_RELEASE_ATTESTATION = {
    "archiveSha256": "2646eda8f6994e330320b5ea3c62f9881bc3811c1147c6fe0206ef1c0cc681a2",
    "archiveByteSize": 5392770,
    "builderStampSha256": "e4f0cff104b23794957481a7d27a4b55fd2462a97c4ececbb33ce7dab04632c0",
    "attestationDigest": "be58a69794d351ed8debe76492989df59b6b97accde33277b2d5c11c12fca61d",
    "buildRecipeSha256": "da88093a5345bed908a11a3ecfa1dc15cb801324857d2349a96ec7dc458574db",
    "authorityReleaseDigest": "8e3e6d41e0f7e41d24fe0b51d7a2990adb859b2441fd9ebf320f541fbb0cb1fe",
    "recoveryWitnessReleaseDigest": "ccc9c5bfed6e2fcba0b584d364deb578232d4429bfbb8657eb4049ac3ec6c790",
    "identitySha256": "f8a3ec689f43e6e3182a2fb8f92361cc3e0b389d5caf3e119e92d33456dc411a",
    "evidenceManifestSha256": "6992636cc3bf92e62a73091b039f796cf47ca7ad786d654e1e57b319b4d9c17a",
}

# ------------------------------------------------------------------ the delta ---
PAYLOAD_DELTA = {
    "lilith_authority_dev/protocol.py": (
        "8a082a125e0d9d2a2b3f79e6629f68463799f6530ba93e9e83461b7d210ff829",
        "f4adc0b5822a1d84637c29fc664659ad4a69745cf2eed523b06dff9e25e48ada"),
    "lilith_authority_root/cli.py": (
        "33db13e60562af6ff59651bf83f916d5335968ca33dfe81015e073b63d9af94c",
        "afb551d8b0f1b0f8dd0abb6dfedcafb4e60043e32a2d710252a07e66d0eb11f7"),
}
PAYLOAD_ADDED: dict[str, str] = {}
LAYOUT_ADDED = dict(P3.LAYOUT_ADDED)                           # layout v3 unchanged
WITNESS_MEMBERS = frozenset(m for m in PAYLOAD_DELTA if m.startswith("lilith_recovery_witness/"))


class Refused(Exception):
    def __init__(self, reason: str, detail: str | None = None):
        super().__init__(reason if detail is None else f"{reason}:{detail}")
        self.reason = reason


def _need(condition: bool, reason: str, detail: str | None = None) -> None:
    if not condition:
        raise Refused(reason, detail)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def new_payload_pins(installed: Mapping[str, str]) -> dict[str, str]:
    """The expected NEW payload map from the COMPLETE installed payload map: exactly `PAYLOAD_DELTA` moves."""
    pins = dict(installed)
    for member, (before, after) in PAYLOAD_DELTA.items():
        _need(pins.get(member) == before, "INSTALLED_MEMBER_PIN_UNEXPECTED", member)
        pins[member] = after
    for member, after in PAYLOAD_ADDED.items():
        _need(member not in pins, "ADDED_MEMBER_ALREADY_INSTALLED", member)
        pins[member] = after
    return pins


def check_payload(payloads: Mapping[str, bytes], installed: Mapping[str, str]) -> None:
    """A candidate NEW payload (member -> bytes) is admissible only if it is the installed payload moved by the delta."""
    expected = new_payload_pins(installed)
    extra = sorted(set(payloads) - set(expected))
    _need(not extra, "PAYLOAD_MEMBER_UNEXPECTED", ",".join(extra))
    for member, pin in sorted(expected.items()):
        _need(member in payloads, "PAYLOAD_MEMBER_MISSING", member)
        _need(_sha(payloads[member]) == pin, "PAYLOAD_DELTA_NOT_EXACT", member)


def ready_to_transition() -> bool:
    """True only once NEW is pinned from the attested merge build: no stage or operator may run before that."""
    return isinstance(NEW_RELEASE, str) and isinstance(NEW_MANIFEST_SHA256, str)
