#!/usr/bin/env python3
"""Exact source and runtime file-set contract for `lilith-authority-dev` (B1b-3d L1).

This is packaging policy, not an installer. It reads the repository tree
only, writes nothing, and contacts nothing. It fails closed on:

- any source file under `services/authority-dev/` that is not listed here;
- any symlink;
- a change to a governed shared contract module (pinned SHA-256);
- a private-key, TEST-seed, TEST-signer, or key-generation marker in any
  runtime payload file.

The runtime payload is what a later owner-installed release tree under
`/opt/lilith-authority-dev/releases/<sha>` may contain. Tests, this file, the
README, and every TEST fixture are never runtime payload.

B1b-3e PR-1S (docs/architecture/slice-15b2b-b1b3e-pr1s-runtime-wiring.md):
the ONE reviewed release PR-1A installs (RR-33) carries the signer runtime
(with the durable ledger and C-4 wiring), the shared host observers
(`lilith_authority_host`), the root ceremony tooling
(`lilith_authority_root`), and the recovery-witness payload from
`services/recovery-witness/` (its own file set and manifest identity), plus
the pinned shared contracts they import. `runtime_manifest` reports one
digest per runtime owner (authority, witness, root tooling).

    source-controlled artifact != installed service
    source release prepared    != installed release
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

SERVICE = "services/authority-dev"
RUNTIME_PACKAGE = SERVICE + "/lilith_authority_dev"
RUNTIME_MODULES = frozenset({
    "__init__.py", "profile.py", "credential.py", "evidence_minter.py", "protocol.py", "core.py", "server.py",
    "ledger.py", "recovery.py", "state.py", "witness_client.py",
    # RR-39: the governed DEV_SYNTHETIC issuance path (unwired in the DEV runtime).
    "issuance.py",
})
HOST_PACKAGE = SERVICE + "/lilith_authority_host"
HOST_MODULES = frozenset({"__init__.py", "paths.py", "inputs.py", "store_observer.py"})
ROOT_PACKAGE = SERVICE + "/lilith_authority_root"
ROOT_MODULES = frozenset({"__init__.py", "hold_store.py", "observers.py", "verifier.py", "genesis.py",
                          "ledger_tool.py", "clients.py", "cli.py"})
DEPLOY_ASSETS = frozenset({
    "lilith-authority-dev.service", "lilith-authority-dev.socket", "lilith-authority-dev.tmpfiles.conf",
})
TEST_FILES = frozenset({"test_authority_dev_foundation.py", "test_custody_preparation.py",
                        "test_successor_custody.py", "test_pr1s_runtime_wiring.py", "test_pr1s_installer_upgrade.py",
                        "test_pr1s_root_tooling.py", "test_recovery_witness_suite.py", "pr1s_fixtures.py",
                        "test_pr1a_build_attestation.py",
                        # Track B B4: the installed-layout fixture helper and the archive layout v2 tests.
                        "installed_layout.py", "test_trackb_layout_v2.py",
                        # RR-39: governed issuance and the First Memory offline proof.
                        "test_rr39_issuance.py", "test_rr39_layout_v3.py",
                        # First Memory: the DEV vertical slice end to end.
                        "test_first_memory_dev_vertical.py", "test_first_memory_bridge.py",
                        # Relationship origin: the same vertical with the origin family.
                        "test_relationship_origin_dev_vertical.py",
                        # The read-only Hermes canonical-memory route (`first-memory-context`).
                        "test_hermes_context_route.py",
                        # The canonical-memory context service (owner decision D-2) over that route.
                        "test_canonical_context_service.py",
                        # OWNER_PROD: the production profile beside DEV_SYNTHETIC (P2).
                        "test_owner_prod_profile.py",
                        # OWNER_PROD: the production ceremony forms (P3).
                        "test_owner_prod_ceremony.py",
                        # Cognitive Integrity CI-2: the career-correction purpose through the DEV vertical.
                        "test_career_correction_signer.py",
                        # Cognitive Integrity: the integrated synthetic acceptance (one email, end to end).
                        "test_cognitive_integrity_acceptance.py", "test_career_correction_host.py"})
# Owner ceremony tooling (B1b-3d L2, B1b-3e PR-1S). Never runtime payload; the
# keygen is shipped separately as the release member `cli/lilith-authority-keygen-dev`.
CEREMONY_FILES = frozenset({"lilith_authority_keygen_dev.py", "install_authority_dev.py",
                            "build_authority_dev_release.py", "lilith_authority_owner_dev.py",
                            # B1b-3e PR-1A build gate: owner-workstation attestation and the fixed host observer.
                            "attest_authority_dev_build.py", "observe_authority_dev_host.py",
                            # Track B B4: the versioned installer successor (archive layout v2; V1 byte-identical).
                            "install_authority_dev_v2.py",
                            # RR-39: the archive layout v3 successor (V1 and V2 byte-identical).
                            "install_authority_dev_v3.py"})
# The fixed root CLI wrappers (release members `cli/<name>`).
CLI_FILES = frozenset({"lilith-authority-ledger-dev", "lilith-authority-hold-dev", "lilith-authority-verify-dev",
                       "lilith-authority-recovery-dev", "lilith-recovery-witness-owner-dev"})
SOURCE_FILES = frozenset(
    {f"{RUNTIME_PACKAGE}/{name}" for name in RUNTIME_MODULES}
    | {f"{HOST_PACKAGE}/{name}" for name in HOST_MODULES}
    | {f"{ROOT_PACKAGE}/{name}" for name in ROOT_MODULES}
    | {f"{SERVICE}/deploy/{name}" for name in DEPLOY_ASSETS}
    | {f"{SERVICE}/tests/{name}" for name in TEST_FILES}
    | {f"{SERVICE}/ceremony/{name}" for name in CEREMONY_FILES}
    | {f"{SERVICE}/bin/{name}" for name in CLI_FILES}
    | {f"{SERVICE}/README.md", f"{SERVICE}/release_file_set.py"}
)
KEYGEN_SOURCE = f"{SERVICE}/ceremony/lilith_authority_keygen_dev.py"
CLI_SOURCES = {"cli/lilith-authority-keygen-dev": KEYGEN_SOURCE,
               **{f"cli/{name}": f"{SERVICE}/bin/{name}" for name in CLI_FILES}}


def _witness_file_set():
    """The recovery-witness tree's own contract (services/recovery-witness)."""
    path = Path(__file__).resolve().parents[1] / "recovery-witness" / "witness_release_file_set.py"
    spec = importlib.util.spec_from_file_location("lilith_recovery_witness_release_file_set", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


WITNESS = _witness_file_set()

# Accepted contracts the runtime imports. Pinned: any change to them needs a
# deliberate re-review of the signer boundary and an update here.
SHARED_HASHES = {
    "services/core-api/lilith_memory/__init__.py":
        "2bbebd95846f1073a0b4e2ec3a2aa24378c56be4ecbb5470e5c1f1d359037e21",
    "services/core-api/lilith_memory/canonical_contracts.py":
        "f93d26d8a7e01d78d25f1f1d9540577cf2a55dfd4d52c4b64c87bef93ad887e0",
    "services/core-api/lilith_memory/owner_proof.py":
        "3a3eb7147d1e276ac261457a2340e045a0c43f6bc63eeb1a78bfc9864f80ac08",
    "services/owner-memory-control/lilith_owner_memory/__init__.py":
        "d1f1bf65a24315005ca4b597971dec6efa0212d4ab5836832e2a5a80fb9e62b4",
    "services/owner-memory-control/lilith_owner_memory/contracts.py":
        "ff5075f1131f84348bdbc5d3fbd3410e53c7da39e265476a0b57ace6ff8ef5c7",
    "services/owner-memory-control/lilith_owner_memory/authority_contracts.py":
        "2f7dde524e4944182a7adb351ab865336162549673f3944c8cb9a75add42bd02",
    # B1b-3e PR-1S: the accepted pure contracts the signer, witness, and root
    # tooling import. Unchanged accepted modules keep their merged bytes.
    "services/owner-memory-control/lilith_owner_memory/authority_verifier.py": "093b77d6192c46ec07aaad5d8bd2321f3fdcdd56ebf716df40dff18286e94052",
    "services/owner-memory-control/lilith_owner_memory/recovery_contracts.py": "6bfd45d3943ed046dbce64039f1b889b93363e8b9d2e6c8e28cec5d422612e51",
    "services/owner-memory-control/lilith_owner_memory/rotation_contracts.py": "181acda2fd4c68aca7051669a04da43b07d72984e724e906481dfda7280fe70d",
    "services/owner-memory-control/lilith_owner_memory/witness_readiness.py": "129d4479a7c86a6ef33acfb27da4f5cd6c6a6947b89184863a50117091fe3cbd",
    "services/owner-memory-control/lilith_owner_memory/successor_custody.py": "8b1da78c000f16ec843683329b59d25b99b1d10dce6527e1815b84952c6cb6e9",
    "services/owner-memory-control/lilith_owner_memory/successor_readiness.py": "842176d06954607aed39d8988764fc253fa8bd4c41ca49fcd5e2a4532c5ecc16",
    "services/owner-memory-control/lilith_owner_memory/authority_ledger_journal.py": "f0d554c53948723c80f5cfbfd638d60855e92ddb562137370d12f9c7eeec49ce",
    "services/owner-memory-control/lilith_owner_memory/pr1_bootstrap.py": "ed21bbf9f97623633f8e8c8f52869ebe75f937f4fecd788f29e0eeb858ad8e48",
    "services/owner-memory-control/lilith_owner_memory/pr1_acceptance.py": "d3df4cfca975b31cbe526805d6573e7d4760ef376ad02f3cb8e0ac7cece4049b",
    # RR-39: the B2a owner-proof verifier the issuance path imports (an addition; it now also admits exactly the
    # fixed DEV_SYNTHETIC owner identity pinned in owner_proof.py). No existing entry is re-pinned.
    "services/owner-memory-control/lilith_owner_memory/verifier.py": "6f214b8ff5d3b87f2ba2f0159df3dce03e4cbc092b38249265ac5f50908e2cbd",
    # Track B (B4): the pure Privacy anchor/checkpoint contract the witness K-PAN module imports. An addition only;
    # no existing entry is re-pinned. The signer never imports it.
    "services/core-api/lilith_memory/privacy_anchor_contracts.py": "58e954af7988115740fee8097d8d3248f47861a7b4046fc63bf9b0f3903fd768",
}

RUNTIME_SOURCE_MAP = {
    **{f"{RUNTIME_PACKAGE}/{name}": f"lilith_authority_dev/{name}" for name in RUNTIME_MODULES},
    **{f"{HOST_PACKAGE}/{name}": f"lilith_authority_host/{name}" for name in HOST_MODULES},
    **{f"{ROOT_PACKAGE}/{name}": f"lilith_authority_root/{name}" for name in ROOT_MODULES},
    **{path: path.split("/", 2)[2] for path in SHARED_HASHES},
    **{f"{SERVICE}/deploy/{name}": f"assets/{name}" for name in DEPLOY_ASSETS},
    **WITNESS.RUNTIME_SOURCE_MAP,
}

# Byte markers that must never appear in a runtime payload file.
FORBIDDEN_RUNTIME_MARKERS = (
    b"-----" + b"BEGIN",  # split so this file never matches a secret scan itself
    b"PRIVATE" + b" KEY-----",
    b"OPENSSH" + b" PRIVATE",
    b"TEST_ONLY ",
    b"from_private_bytes",
    b"Ed25519PrivateKey.generate",
    b".generate()",
    b"lilith_authority_signer",
    b"synthetic_authority",
    b"synthetic_broker",
    b"SEEDS",
)

MAX_FILE = 1024 * 1024


class FileSetError(RuntimeError):
    pass


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read(root: Path, relative: str) -> bytes:
    path = root
    for part in relative.split("/"):
        if part in ("", ".", ".."):
            raise FileSetError("INVALID_PATH")
        path = path / part
        if path.is_symlink():
            raise FileSetError("SYMLINK_IN_SOURCE")
    if not path.is_file() or path.stat().st_size > MAX_FILE:
        raise FileSetError("SOURCE_FILE_MISSING_OR_OVERSIZED")
    return path.read_bytes()


def source_files(root: Path) -> frozenset[str]:
    """The exact tracked-shape file set under services/authority-dev."""
    base = Path(root) / SERVICE
    found = set()
    for path in base.rglob("*"):
        if "__pycache__" in path.parts:
            continue
        if path.is_symlink():
            raise FileSetError("SYMLINK_IN_SOURCE")
        if path.is_file():
            found.add(path.relative_to(root).as_posix())
    return frozenset(found)


def check_source_tree(root: Path) -> None:
    if source_files(root) != SOURCE_FILES:
        raise FileSetError("AUTHORITY_DEV_FILE_SET_MISMATCH")
    try:
        WITNESS.check_source_tree(root)
    except WITNESS.FileSetError as exc:
        raise FileSetError(str(exc)) from exc


def input_files() -> frozenset[str]:
    """Every repository file the release payload is built from (sources + shared)."""
    return SOURCE_FILES | frozenset(SHARED_HASHES) | WITNESS.SOURCE_FILES


def runtime_payloads(root: Path) -> dict[str, bytes]:
    root = Path(root).resolve()
    check_source_tree(root)
    payloads = {target: _read(root, source) for source, target in RUNTIME_SOURCE_MAP.items()}
    for source, expected in SHARED_HASHES.items():
        if _digest(payloads[RUNTIME_SOURCE_MAP[source]]) != expected:
            raise FileSetError("GOVERNED_SHARED_MODULE_CHANGED")
    for data in payloads.values():
        for marker in FORBIDDEN_RUNTIME_MARKERS:
            if marker in data:
                raise FileSetError("FORBIDDEN_RUNTIME_MARKER")
    return payloads


AUTHORITY_RUNTIME_PREFIXES = ("lilith_authority_dev/", "lilith_memory/", "lilith_owner_memory/",
                              "assets/lilith-authority-dev.")
WITNESS_RUNTIME_PREFIXES = ("lilith_recovery_witness/", "assets/lilith-recovery-witness")
ROOT_TOOLING_PREFIXES = ("lilith_authority_root/", "cli/")


def files_digest(files: dict[str, str], prefixes: tuple[str, ...]) -> str:
    """SHA-256 of JCS `{path: sha256}` over members with `prefixes` (flat ASCII
    map: sorted keys, compact). Equal to `pr1_acceptance.runtime_files_digest`,
    which the root verifier recomputes from the installed manifest."""
    selected = {path: sha for path, sha in sorted(files.items()) if path.startswith(prefixes)}
    return _digest(json.dumps(selected, sort_keys=True, separators=(",", ":")).encode("ascii"))


def cli_payloads(root: Path) -> dict[str, bytes]:
    root = Path(root).resolve()
    check_source_tree(root)
    payloads = {member: _read(root, source) for member, source in CLI_SOURCES.items()}
    for member, data in payloads.items():
        if member != "cli/lilith-authority-keygen-dev" and any(m in data for m in FORBIDDEN_RUNTIME_MARKERS):
            raise FileSetError("FORBIDDEN_RUNTIME_MARKER")
    return payloads


def runtime_manifest(root: Path) -> dict:
    """The reviewed SOURCE release identity (never an installed-release claim)."""
    payloads = runtime_payloads(root)
    files = {name: _digest(data) for name, data in sorted(payloads.items())}
    members = {**files, **{name: _digest(data) for name, data in cli_payloads(root).items()}}
    return {
        "role": "lilith-authority-dev-synthetic-release-source-v2",
        "status": "SOURCE_PREPARED_NOT_INSTALLED",
        "files": files,
        "runtimeDigests": {
            "authority": files_digest(members, AUTHORITY_RUNTIME_PREFIXES),
            "witness": files_digest(members, WITNESS_RUNTIME_PREFIXES),
            "rootTooling": files_digest(members, ROOT_TOOLING_PREFIXES),
        },
        "witnessManifestSha256": WITNESS.runtime_manifest(root)["runtimeSha256"],
    }


if __name__ == "__main__":
    json.dump(runtime_manifest(Path(__file__).resolve().parents[2]), sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
