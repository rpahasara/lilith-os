#!/usr/bin/env python3
"""CI2-PROD: the release stages and F-phase status of the CI2 signer transition on the production host (OWNER_PROD).

Record: docs/architecture/cognitive-integrity-ci2-prod-transition.md. SOURCE ONLY: no form below is authorized by the
repository; every mutating form needs its own owner go (`ci2prod_operator`).

It is the accepted OWNER_PROD P3 stage tool (`owner_prod_release_stages.py`, unchanged) moved to the CI2 contract
(`ci2_signer_upgrade`: OLD 88a1168 -> NEW 0e37418, the attested build reused) on the production host;
`tests/ci2prod_transform.py` is the complete difference. Host reads, the signer rule, the installer allowance, the V1
installer, the K-PAN / witness-unit / anchor STOPs, the stop phases and the order are P3's, except:

1. every form runs bound to the production host (`prod_host`: hostname and the machine id whose systemd
   application-specific derivation is the pin; the raw id is never pinned) and every status requires the
   OWNER_PROD profile byte-exact (`deployment.json` and the unit drop-ins), else `FS_PROD_PROFILE_NOT_EXACT`;
2. the ending incarnations are the running production signer and witness (pinned); the foreign units are the
   production ones; three production facts are allowed only exactly (no needrestart drop-in, `deployment.json` in the
   authority config, OLD's pinned bytecode);
3. each status carries per-record digests of one consistent in-memory snapshot of the authority ledger, the venv prerequisite and the
   interrupted-mutation residue; a failed unit with no process counts as stopped;
4. rollback: `ci2p-unselect` and `ci2p-unstage` return the selector and the layout to OLD; the units return to OLD
   through the reviewed unit commands (`ci2prod_operator`), as replacement incarnations (the R-phases).

    F0_OLD_EXACT        {OLD}       current -> OLD   signer OLD   witness OLD   (the pinned incarnations)
    F1_NEW_STAGED       {OLD, NEW}  current -> OLD   signer OLD   witness OLD
    F2_SIGNER_STOPPED   {OLD, NEW}  current -> OLD   -            witness OLD
    F3_WITNESS_STOPPED  {OLD, NEW}  current -> OLD   -            -
    F4_NEW_SELECTED     {OLD, NEW}  current -> NEW   -            -
    F5_WITNESS_RUNNING  {OLD, NEW}  current -> NEW   -            witness NEW
    F6_SIGNER_RUNNING   {OLD, NEW}  current -> NEW   signer NEW   witness NEW
    F7_OLD_RETIRED      {NEW}       current -> NEW   signer NEW   witness NEW
    rollback:  R2 {OLD, NEW} witness OLD*;  R1 both OLD*;  R1W signer OLD*;  R0 / R0W {OLD} (* = a replacement)

Forms (root on the production host):

    ci2p-status <OLD> <NEW>                                            read-only; layout, units, profile, ledger, phase
    ci2p-stage <OLD> <NEW> <manifest-sha256> <archive> <attestation>   F0 -> F1
    ci2p-select <OLD> <NEW>                                            F3 -> F4
    ci2p-retire-old <OLD> <NEW> <signer-invocation> <witness-invocation>  F6 -> F7
    ci2p-unselect <OLD> <NEW>                                          rollback F4 -> F3
    ci2p-unstage <OLD> <NEW>                                           rollback F1 -> F0, R1 -> R0, R1W -> R0W

Each mutating form refuses unless its exact pre-phase holds, never overwrites a release, and never retries, repairs,
starts or stops a unit, reloads systemd, generates, reads or moves a credential, or touches custody, HELD, the ledger,
the witness state, the anchor chain or the profile. Credentials are judged by metadata only (lstat).

    status != classification != permission;  a running replacement != an accepted replacement (owner statement)
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

import e19_release_stages as S19  # noqa: E402  (reused host reads; the accepted E-19 tool, unchanged)
import e22_release_stages as S22  # noqa: E402  (reused signer rule and installer allowance; unchanged)
import e23_privacy_anchor_upgrade as E23  # noqa: E402  (the E-23 contract: K-PAN and anchor names)
import e23_release_stages as S23  # noqa: E402  (reused host reads; the accepted E-23 tool, unchanged)
import ci2_signer_upgrade as CI2P  # noqa: E402  (this transition's contract)
import install_authority_dev as I  # noqa: E402  (the accepted installer V1, byte-unchanged)

MODE = "UPGRADE_CI2_CAREER_CORRECTION_OWNER_PROD"           # the CI2 contract's releases, on the production host
OLD_RELEASE = CI2P.OLD_RELEASE
INSTALLED_STAGE = S19.INSTALLED_STAGE
SIGNER_SERVICE, SIGNER_SOCKET = I.AUTHORITY_UNITS
WITNESS_SERVICE, OWNER_SOCKET, WITNESS_SIGNER_SOCKET = I.WITNESS_UNITS
# The incarnations this transition ends: the OWNER_PROD signer and witness running on the production host since
# 2026-12-10T07:35:54Z (read-only observation 2026-12-11, NRestarts 0). A restart before the window (an unattended
# upgrade restarting services) changes them: the preflight STOPs and these pins move only by a reviewed change.
ENDING_SIGNER_INCARNATION = ("3e0cbb975a59415e87c8590bb967c990", "694")
ENDING_WITNESS_INCARNATION = ("62e4fc6f5638443c9e8b97cb2e60a36e", "693")
# The production host: its hostname and its machine id as the systemd application-specific id for HOST_APP_ID
# (`systemd-id128 machine-id --app-specific=HOST_APP_ID`: HMAC-SHA256 keyed by the machine id, made a v4 UUID). The
# raw machine id is confidential (machine-id(5)) and is never pinned or printed here; it is read on the host, derived,
# and only an exact match binds the installer V1's host checks to it for the call.
HOST_APP_ID = "c2dcc6919c7c4eac80d7417a3c1b7407"
PROD_HOST = ("vmi3753642", "f1d0941d066c4f19be82b3b03de8ad30")
# The OWNER_PROD profile, byte-exact: `deployment.json` ({"environment":"prod","profile":"OWNER_PROD",...}) and the
# unit drop-ins that put both units in it (LILITH_ENV=prod; the signer after the witness). Never written here.
DEPLOYMENT = I.AUTHORITY_CONFIG + "/deployment.json"
SIGNER_DROPINS = I.UNIT_DIR + "/lilith-authority-dev.service.d"
WITNESS_DROPINS = I.UNIT_DIR + "/lilith-recovery-witness.service.d"
PROFILE_PINS = {
    DEPLOYMENT: "8dbb048c59b3c705ac2796d8888fa0dc3bfe6b16526786d06213c2faff0edf3d",
    SIGNER_DROPINS + "/50-owner-prod.conf": "31e98523d447e39ab5b24937e72db6db7db1e8feeaae8239ef5bfe5be9252e48",
    SIGNER_DROPINS + "/60-after-witness.conf": "7fcfd4959090937388d55f4dc7233b4aa0d033dbbf4c4adc9904d5a61fbd0629",
    WITNESS_DROPINS + "/50-owner-prod.conf": "31e98523d447e39ab5b24937e72db6db7db1e8feeaae8239ef5bfe5be9252e48",
}
PROFILE_DIRS = {SIGNER_DROPINS: ["50-owner-prod.conf", "60-after-witness.conf"], WITNESS_DROPINS: ["50-owner-prod.conf"]}
AUTHORITY_CONFIG_NAMES = ["deployment.json", "owner", "registry", "trust"]
# OLD's bytecode, written by root on 2026-11-14 before the units' last start (the DEV window removed its own copy;
# here it is left in place, so a rollback returns to exactly the tree that runs now): allowed only at these bytes.
OLD_BYTECODE = {
    "lilith_authority_dev/__pycache__/__init__.cpython-312.pyc":
        "df64b563fa0a20f1c6462e6d969b6156d3ff4236e7ac5bc97b4f5296b980ada5",
    "lilith_authority_dev/__pycache__/ledger.cpython-312.pyc":
        "dd1bcf97e4063c20f283491fca32175abd2288047617e4235114fb11e17ef529",
    "lilith_authority_dev/__pycache__/profile.cpython-312.pyc":
        "fa090cf544dfae8ebde541c95c3b745b5c3132264e5fc9f9853a86bf75bb4e7b",
    "lilith_memory/__pycache__/__init__.cpython-312.pyc":
        "ff2e6d824ae6fa1d4eb217834de2f90bcca67e705a4739c22db56f295c879581",
    "lilith_memory/__pycache__/canonical_contracts.cpython-312.pyc":
        "1cdb9b324b3f6ce270da7bb2bc29245558f78379faf4809f718a31123f53c7ab",
    "lilith_memory/__pycache__/owner_proof.cpython-312.pyc":
        "cfb670ac8902c3339e70a97ab34ff1839b0b553f6de220ca186883e9d1e12a9b",
    "lilith_owner_memory/__pycache__/__init__.cpython-312.pyc":
        "a6fd75c1b7b5cdc47826a1604f1a54c496b06dc2a094a25f65e46e92650d5eba",
    "lilith_owner_memory/__pycache__/authority_contracts.cpython-312.pyc":
        "8f742776918be6a24795bb8f2fa438d4b2064acb2e081ccf48d317b89b8eca7b",
    "lilith_owner_memory/__pycache__/authority_ledger_journal.cpython-312.pyc":
        "dd980bfb01699110de41b408309764867e7acde95fe1b7d1c29e9dfe2210c2e7",
    "lilith_owner_memory/__pycache__/authority_verifier.cpython-312.pyc":
        "c9191bc17dde9c3dad095eb2907e8264c3ca352303c1808198cca67983c50f41",
    "lilith_owner_memory/__pycache__/contracts.cpython-312.pyc":
        "f934391e3b3783095be497feed9a7e30b0289826924abde7b232f1606c675ece",
    "lilith_owner_memory/__pycache__/recovery_contracts.cpython-312.pyc":
        "b11ac592ef770597002cdde0194665b0ca8ab52923ff80196f2c4c15ffebc51b",
    "lilith_owner_memory/__pycache__/rotation_contracts.cpython-312.pyc":
        "c4dbcdf3d37fb3778a5d021731cbfc9072dc5ba24d34113ff424c36cd2bc48b0",
}
# Ledger tables whose rows move forward in place, with the columns each table's update trigger lets move
# (`lilith_authority_dev/ledger.py`, unchanged): "until_terminal" only while the baseline state is not terminal,
# "once" only from NULL (and while not terminal), "always" at any time. Every other column (identifiers, epochs,
# signed evidence digests, recovery epochs, proposal references) and every other table's record stays byte-equal.
LEDGER_STATEFUL = {
    "authority_challenge_v2": {
        "terminal": ("CONSUMED", "EXPIRED", "CANCELLED", "FAILED", "VOIDED_BY_RECOVERY"),
        "until_terminal": ("state",), "once": ("evidence_id",), "always": ()},
    "authority_evidence_use_v1": {
        "terminal": ("CONSUMED", "ABANDONED", "QUARANTINED_BY_RECOVERY"),
        "until_terminal": ("state", "admission_id", "revision_id"), "once": (), "always": ("reconciliation_outcome",)},
}
_TABLE = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")
KWIT_BLOB, KPAN_BLOB, CREDENTIAL_DIR = S23.KWIT_BLOB, S23.KPAN_BLOB, S23.CREDENTIAL_DIR
ANCHOR_DIR, ANCHOR_NAMES = S23.ANCHOR_DIR, S23.ANCHOR_NAMES
WITNESS_RUNTIME_CREDENTIALS, SIGNER_RUNTIME_CREDENTIALS = S23.WITNESS_RUNTIME_CREDENTIALS, S23.SIGNER_RUNTIME_CREDENTIALS
WITNESS_CREDENTIALS = S23.WITNESS_CREDENTIALS_NEW               # K-WIT + K-PAN, as the installed witness unit loads
# The production units whose incarnations the transition leaves unchanged (S23's are the DEV host's).
FOREIGN_UNITS = ("lilith-core-api.service", "hermes-gateway.service", "lilith-first-memory-context.socket")

OLD_ONLY, STAGED, SELECTED, RETIRED, INCONSISTENT = (
    "CI2P_OLD_ONLY", "CI2P_NEW_STAGED", "CI2P_NEW_SELECTED", "CI2P_OLD_RETIRED", "CI2P_INCONSISTENT")
TWO_RELEASE_STATES = (STAGED, SELECTED)
F0, F1, F2, F3, F4, F5, F6, F7 = (
    "F0_OLD_EXACT", "F1_NEW_STAGED", "F2_SIGNER_STOPPED", "F3_WITNESS_STOPPED", "F4_NEW_SELECTED",
    "F5_WITNESS_RUNNING", "F6_SIGNER_RUNNING", "F7_OLD_RETIRED")
PHASES = (F0, F1, F2, F3, F4, F5, F6, F7)
# phase -> (installed releases, selector, signer running from, witness running from); None = stopped.
PHASE_STATE = {
    F0: (("OLD",), "OLD", "OLD", "OLD"),
    F1: (("OLD", "NEW"), "OLD", "OLD", "OLD"),
    F2: (("OLD", "NEW"), "OLD", None, "OLD"),
    F3: (("OLD", "NEW"), "OLD", None, None),
    F4: (("OLD", "NEW"), "NEW", None, None),
    F5: (("OLD", "NEW"), "NEW", None, "NEW"),
    F6: (("OLD", "NEW"), "NEW", "NEW", "NEW"),
    F7: (("NEW",), "NEW", "NEW", "NEW"),
}
# "OLD" above is the ending incarnation running from OLD. Rollback returns the units to OLD as replacement
# incarnations ("OLD_R"): these shapes are named for what they are, so a restart outside a rollback is never an F-phase.
R2, R1, R1W, R0, R0W = (
    "R2_NEW_STAGED_WITNESS_ON_OLD", "R1_NEW_STAGED_BOTH_ON_OLD", "R1W_NEW_STAGED_SIGNER_ON_OLD",
    "R0_OLD_ONLY_BOTH_RESTARTED", "R0W_OLD_ONLY_SIGNER_RESTARTED")
ROLLBACK_PHASES = (R2, R1, R1W, R0, R0W)
ROLLBACK_STATE = {
    R2: (("OLD", "NEW"), "OLD", None, "OLD_R"),
    R1: (("OLD", "NEW"), "OLD", "OLD_R", "OLD_R"),
    R1W: (("OLD", "NEW"), "OLD", "OLD_R", "OLD"),
    R0: (("OLD",), "OLD", "OLD_R", "OLD_R"),
    R0W: (("OLD",), "OLD", "OLD_R", "OLD"),
}
# ci2p-unstage: pre-phase -> post-phase (F0 only with the residue of an interrupted stage to clear).
UNSTAGE = {F0: F0, F1: F0, R1: R0, R1W: R0W}
STOP_UNKNOWN = "FS_UNKNOWN"
STOP_ACROSS_SELECT = "FS_UNIT_RUNNING_FROM_OLD_AFTER_SELECT"
STOP_RETIRED_TREE = "FS_UNIT_ON_RETIRED_RELEASE"
STOP_TRANSITIONAL = "FS_UNIT_TRANSITIONAL"
STOP_RESTARTED = "FS_ENDING_INCARNATION_CHANGED"
STOP_INCONSISTENT = "FS_LAYOUT_INCONSISTENT"
STOP_UNITS = "FS_WITNESS_UNITS_NOT_INSTALLED_EXACT"       # not the E-23 NEW bytes, reload pending, or anchor dir wrong
STOP_KPAN = "FS_KPAN_CREDENTIAL_NOT_EXACT"
STOP_PROFILE = "FS_PROD_PROFILE_NOT_EXACT"
_HEX32 = re.compile(r"[0-9a-f]{32}\Z")
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")

Status = Callable[..., dict]


def _need(condition: bool, reason: str) -> None:
    if not condition:
        raise I.InstallError(reason)


def _releases(old: str, new: str) -> None:
    _need(old == OLD_RELEASE, "CI2P_OLD_RELEASE_NOT_THE_INSTALLED_RELEASE")
    _need(isinstance(new, str) and I.SHA40.fullmatch(new) is not None and new != old, "CI2P_NEW_RELEASE_INVALID")
    _need(new == CI2P.NEW_RELEASE, "CI2P_NEW_RELEASE_NOT_THE_PINNED_RELEASE")


@contextlib.contextmanager
def layout_v3() -> Iterator[None]:
    """Archive layout v3 (`install_authority_dev_v3._layout_v3`): V1 with the E-23 and the FM-1 added members, bound
    for the call. Not imported: V2 / V3 put their own directory on sys.path, which under the BOOT bundle would be the
    remote working directory (a test proves the bindings agree)."""
    saved = I.EXPECTED_PATHS
    I.EXPECTED_PATHS = saved | frozenset(E23.PAYLOAD_ADDED) | frozenset(CI2P.LAYOUT_ADDED)
    try:
        yield
    finally:
        I.EXPECTED_PATHS = saved


# ------------------------------------------------------------------ host reads ---

def anchor_facts(system: I.System) -> dict[str, Any]:
    """The Privacy anchor directory: its names (a subset of the anchor service's) and the SHA-256 of each chain file
    (public signed anchors). The operator requires these unchanged from the preflight; this tool never writes them."""
    names = S23._names(system, ANCHOR_DIR)
    chain = S23._names(system, f"{ANCHOR_DIR}/chain") if names and "chain" in names else []
    digests = None if chain is None else {
        name: hashlib.sha256(system.path(f"{ANCHOR_DIR}/chain/{name}").read_bytes()).hexdigest() for name in chain}
    return {"names": names, "chain": digests, "exact": names is not None and set(names) <= ANCHOR_NAMES
            and digests is not None}


def delta_failures(old_files: dict[str, str] | None, new_files: dict[str, str] | None) -> list[str]:
    """NEW = OLD moved by exactly the contract delta (`new_payload_pins`): 2 changed, none added or removed."""
    if old_files is None or new_files is None:
        return ["CI2P_DELTA_UNOBSERVABLE"]
    try:
        expected = CI2P.new_payload_pins(old_files)
    except CI2P.Refused as exc:
        return ["CI2P_DELTA_OLD:" + str(exc)]
    if expected != new_files:
        return ["CI2P_DELTA_NOT_EXACT:" + ",".join(sorted(p for p in set(expected) | set(new_files)
                                                         if expected.get(p) != new_files.get(p))[:6])]
    return []


def _allowed_installer_failures(state: str, signer: str, kpan: str, credentials: list[str] | None) -> set[str]:
    allowed = {"RELEASE_SET"} if state in TWO_RELEASE_STATES else set()
    if signer == "RUNNING":
        allowed |= S22.SIGNER_RUNNING_INSTALLER_FAILURES
    if kpan == "PRESENT_EXACT" and credentials == S23.CREDENTIAL_NAMES_WITH_KPAN:
        allowed.add("LISTING:" + CREDENTIAL_DIR)                  # the installer predates K-PAN: exactly this one name
    return allowed


def ci2p_status(system: I.System, old: str, new: str, *, status: Status = I.status) -> dict[str, Any]:
    """Read-only. The closed release-layout state, both units, the witness host files, the K-PAN / K-WIT credential
    metadata, the anchor directory, the foreign units, the processes using OLD, and the F-phase."""
    _releases(old, new)
    failures: list[str] = []
    entries = I._release_entries(system)
    shas = [entry for entry in entries if not entry.startswith(".")]
    if len(shas) != len(entries):
        failures.append("STAGING_RESIDUE:" + ",".join(entry for entry in entries if entry.startswith(".")))
    if os.path.lexists(system.path(S19.SELECTOR_TMP)):
        failures.append("SELECTOR_RESIDUE")
    current = system.path(I.CURRENT)
    target = os.readlink(current) if current.is_symlink() else None
    both = tuple(sorted((old, new)))
    state = {((old,), f"releases/{old}"): OLD_ONLY, (both, f"releases/{old}"): STAGED,
             (both, f"releases/{new}"): SELECTED, ((new,), f"releases/{new}"): RETIRED}.get(
        (tuple(sorted(shas)), target), INCONSISTENT)
    trees = {sha: [found for found in I.release_tree_failures(system, sha)               # own manifest; OLD's
                   if sha != old or found not in old_bytecode(system, old)]              # pinned bytecode only
             for sha in shas if I.SHA40.fullmatch(sha)}
    failures += [f"TREE:{sha}:" + ",".join(found[:6]) for sha, found in sorted(trees.items()) if found]
    if state in TWO_RELEASE_STATES:
        failures += delta_failures(S19.manifest_files(system, old), S19.manifest_files(system, new))
    new_manifest = I._file_sha(system, f"{I.RELEASES}/{new}/{I.MANIFEST}") if new in shas else None
    if new in shas and new_manifest != CI2P.NEW_MANIFEST_SHA256:
        failures.append("CI2P_NEW_MANIFEST_NOT_THE_PIN")
    units = S19.unit_facts(system)
    reload_pending = S23._unit_show(system, WITNESS_SERVICE, ("NeedDaemonReload",))["NeedDaemonReload"]
    signer = settled(units, "signer", S22.signer_state(units))
    witness = settled(units, "witness", S19.witness_state(units))
    host_units = S23.witness_units_state(system, reload_pending)            # "NEW" = the installed E-23 NEW bytes
    kpan, credentials = S23.kpan_state(system), S23._names(system, CREDENTIAL_DIR)
    installer = None
    if state != INCONSISTENT:
        selected = target.split("/", 1)[1]
        report = status(system, INSTALLED_STAGE, selected)
        allowed = _allowed_installer_failures(state, signer, kpan, credentials) | prod_allowances(system)
        installer = {"stage": INSTALLED_STAGE, "releaseSha": selected, "result": report["result"],
                     "failures": list(report["failures"])}
        failures += ["INSTALLER:" + failure for failure in report["failures"] if failure not in allowed]
    report = {"schemaVersion": 1, "mode": MODE, "oldRelease": old, "newRelease": new, "state": state,
              "releaseEntries": entries, "currentTarget": target, "newManifestSha256": new_manifest,
              "installerStatus": installer, "signer": signer, "witness": witness, "units": units,
              "signerCwd": S19.process_cwd(system, units[SIGNER_SERVICE]["MainPID"]) if signer == "RUNNING" else None,
              "witnessCwd": S19.process_cwd(system, units[WITNESS_SERVICE]["MainPID"]) if witness == "RUNNING" else None,
              "witnessUnits": host_units, "witnessReloadPending": reload_pending,
              "kPan": kpan, "kPanMeta": S23.path_meta(system, KPAN_BLOB), "kWitMeta": S23.path_meta(system, KWIT_BLOB),
              "credentialNames": credentials, "anchor": anchor_facts(system),
              "witnessCredentials": S23._names(system, WITNESS_RUNTIME_CREDENTIALS) if witness == "RUNNING" else None,
              "signerCredentials": S23._names(system, SIGNER_RUNTIME_CREDENTIALS) if signer == "RUNNING" else None,
              "oldReleaseUsers": S23.release_users(system, old) if old in shas else [],
              "foreignUnits": foreign_units(system), "profile": profile_facts(system),
              "ledger": ledger_facts(system), "venvAvailable": venv_available(),
              "failures": failures, "result": "PASS" if state != INCONSISTENT and not failures else "FAIL"}
    report["phase"] = phase(report)
    report["residue"] = [failure for failure in failures if residue(failure, new)]
    report["rollbackPhase"] = rollback_phase(report)
    return report


def _unit(report: Mapping[str, Any], kind: str) -> tuple[str, str | None, str | None]:
    """(state, release the unit runs from, `ending` | `replacement` | None) for `signer` or `witness`."""
    state = report[kind]
    if state != "RUNNING":
        return state, None, None
    cwd = report[f"{kind}Cwd"] or ""
    release = next((r for r in (report["oldRelease"], report["newRelease"]) if cwd == f"{I.RELEASES}/{r}"), None)
    service = report["units"][SIGNER_SERVICE if kind == "signer" else WITNESS_SERVICE]
    ending = ENDING_SIGNER_INCARNATION if kind == "signer" else ENDING_WITNESS_INCARNATION
    if (service["InvocationID"], service["MainPID"]) == ending and service["NRestarts"] == "0":
        identity = "ending"
    elif service["InvocationID"] != ending[0] and service["NRestarts"] == "0":
        identity = "replacement"
    else:
        identity = None
    return state, release, identity


def phase(report: Mapping[str, Any]) -> str:
    """The F-phase of one status report (`PHASE_STATE`), or a STOP. Never a permission."""
    if not report["profile"]["exact"]:                         # the OWNER_PROD profile, before anything else
        return STOP_PROFILE
    if report["state"] == INCONSISTENT:
        return STOP_INCONSISTENT
    if report["kPan"] != "PRESENT_EXACT":                      # the installed witness unit loads K-PAN in every phase
        return STOP_KPAN
    if report["witnessUnits"] != "NEW" or not report["anchor"]["exact"]:
        return STOP_UNITS
    if report["failures"]:
        return STOP_INCONSISTENT
    units = {kind: _unit(report, kind) for kind in ("signer", "witness")}
    if any(state == "TRANSITIONAL" for state, _r, _i in units.values()):
        return STOP_TRANSITIONAL
    old = report["oldRelease"]
    for state, release, identity in units.values():
        if state != "RUNNING":
            continue
        if release is None:
            return STOP_RETIRED_TREE
        if report["state"] in (SELECTED, RETIRED) and release == old:
            return STOP_ACROSS_SELECT
        if identity is None or (release != old and identity == "ending"):
            return STOP_RESTARTED
    shape = {kind: (None if state in ("STOPPED", "FAILED") else
                    (("OLD" if identity == "ending" else "OLD_R") if release == old else "NEW"))
             for kind, (state, release, identity) in units.items()}
    selector = "OLD" if report["state"] in (OLD_ONLY, STAGED) else "NEW"
    releases = ("OLD",) if report["state"] == OLD_ONLY else ("NEW",) if report["state"] == RETIRED else ("OLD", "NEW")
    return next((name for name, want in {**PHASE_STATE, **ROLLBACK_STATE}.items()
                 if (releases, selector, shape["signer"], shape["witness"]) == want), STOP_UNKNOWN)


def _require(report: Mapping[str, Any], expected_phase: str) -> None:
    _need(report["result"] == "PASS" and report["phase"] == expected_phase,
          f"CI2P_PRE_PHASE:{report['phase']}:" + ",".join(report["failures"]))


def _post(system: I.System, old: str, new: str, expected_phase: str, mutation: str, status: Status) -> dict[str, Any]:
    report = ci2p_status(system, old, new, status=status)
    report["mutation"] = mutation
    if report["phase"] != expected_phase:
        report["result"] = "FAIL"
        report["failures"].append("CI2P_POST_PHASE:" + report["phase"])
    return report


# ------------------------------------------------------------------- mutations ---

def stage_ci2p_stage(system: I.System, old: str, new: str, manifest_sha256: str, archive: Path, attestation: Path,
                    *, status: Status = I.status) -> dict[str, Any]:
    """STAGE (F0 -> F1): `releases/<NEW>` beside OLD from the verified, attested archive whose manifest is the pinned
    one and whose payload is OLD moved by exactly the contract delta. The body is the E-23 stage."""
    I.require_dev_root(system)
    _need(isinstance(manifest_sha256, str) and _HEX64.fullmatch(manifest_sha256) is not None
          and manifest_sha256 == CI2P.NEW_MANIFEST_SHA256, "CI2P_MANIFEST_PIN_INVALID")
    _require(ci2p_status(system, old, new, status=status), F0)
    _need(venv_available(), "CI2P_VENV_UNAVAILABLE")              # checked before anything is written
    with layout_v3():
        manifest, payloads = I.verify_archive(archive, attestation, new)
    _need(I.digest(I.canonical(manifest)) == manifest_sha256, "CI2P_MANIFEST_NOT_THE_PINNED_MANIFEST")
    delta = delta_failures(S19.manifest_files(system, old), {item["path"]: item["sha256"] for item in manifest["files"]})
    _need(not delta, "CI2P_PAYLOAD_DELTA:" + ",".join(delta))
    staging = system.path(f"{I.RELEASES}/.{new}.staging")
    _need(not os.path.lexists(staging), "RELEASE_STAGING_COLLISION")
    staging.mkdir(mode=0o700)
    for relative, data in sorted({**payloads, I.MANIFEST: I.canonical(manifest)}.items()):
        target = staging.joinpath(*relative.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
        I._write_new(system, target, data, 0o755 if relative in I.CLI_TARGETS else 0o644)
    system.fixed("/usr/bin/python3", "-m", "venv", str(staging / "venv"))
    system.fixed(str(staging / "venv/bin/python"), "-m", "pip", "install", "--no-index", "--no-input",
                 "--disable-pip-version-check", "--require-hashes", "--find-links", str(staging / "wheels"),
                 "-r", str(staging / "requirements.lock"))
    I._normalize_tree(system, staging)
    system.fixed("/usr/sbin/runuser", "-u", I.SERVICE_USER, "--", str(staging / "venv/bin/python"), "-I", "-B", "-c",
                 "import sys; sys.path.insert(0, sys.argv[1]); import lilith_authority_dev.server, "
                 "lilith_authority_dev.issuance, lilith_recovery_witness.server, "
                 "lilith_recovery_witness.privacy_anchor, lilith_authority_root.cli",
                 str(staging), cwd=staging)
    staging.rename(system.path(f"{I.RELEASES}/{new}"))
    I._fsync_directory(system, I.RELEASES)
    return _post(system, old, new, F1, "STAGED", status)


def stage_ci2p_select(system: I.System, old: str, new: str, *, status: Status = I.status) -> dict[str, Any]:
    """SELECT (F3 -> F4): `current -> releases/<NEW>` by symlink(tmp) + rename, ONLY while the signer AND the witness
    (service and sockets) are stopped, so neither ending incarnation runs (or restarts) across the selector change."""
    I.require_dev_root(system)
    _require(ci2p_status(system, old, new, status=status), F3)
    tmp = system.path(S19.SELECTOR_TMP)
    os.symlink(f"releases/{new}", tmp)
    if system.chown:
        os.lchown(tmp, 0, 0)
    os.rename(tmp, system.path(I.CURRENT))
    I._fsync_directory(system, I.OPT)
    return _post(system, old, new, F4, "SELECTED", status)


def stage_ci2p_retire_old(system: I.System, old: str, new: str, signer_invocation: str, witness_invocation: str, *,
                         status: Status = I.status) -> dict[str, Any]:
    """RETIRE (F6 -> F7): remove `releases/<OLD>` only while BOTH replacement incarnations the owner accepted (named in
    the go) run from `releases/<NEW>`, NRestarts 0, and no process at all still uses OLD."""
    I.require_dev_root(system)
    for invocation, ending in ((signer_invocation, ENDING_SIGNER_INCARNATION),
                               (witness_invocation, ENDING_WITNESS_INCARNATION)):
        _need(isinstance(invocation, str) and _HEX32.fullmatch(invocation) is not None and invocation != ending[0],
              "CI2P_REPLACEMENT_INVOCATION_INVALID")
    before = ci2p_status(system, old, new, status=status)
    _require(before, F6)
    _need(before["units"][SIGNER_SERVICE]["InvocationID"] == signer_invocation
          and before["units"][WITNESS_SERVICE]["InvocationID"] == witness_invocation,
          "CI2P_ACCEPTED_REPLACEMENTS_NOT_RUNNING")
    users = S23.release_users(system, old)
    _need(not users, "CI2P_OLD_RELEASE_IN_USE:" + ",".join(users))
    doomed = system.path(f"{I.RELEASES}/{old}")
    _need(not doomed.is_symlink() and doomed.is_dir(), "RETIRE_TARGET_UNSAFE")
    shutil.rmtree(doomed)
    I._fsync_directory(system, I.RELEASES)
    return _post(system, old, new, F7, "RETIRED", status)


def stage_ci2p_unselect(system: I.System, old: str, new: str, *, status: Status = I.status) -> dict[str, Any]:
    """ROLLBACK UNSELECT (F4 -> F3): `current -> releases/<OLD>` by symlink(tmp) + rename, ONLY while the signer and
    the witness are stopped (or failed: no process), the inverse of `ci2p-select`; a selector temporary left by an
    interrupted select is removed first (it is never the selector)."""
    I.require_dev_root(system)
    before = ci2p_status(system, old, new, status=status)
    _need(before["rollbackPhase"] == F4 and before["residue"] in ([], ["SELECTOR_RESIDUE"]),
          f"CI2P_ROLLBACK_PRE_PHASE:{before['rollbackPhase']}:" + ",".join(before["failures"]))
    _remove_residue(system, new, staging=False)
    tmp = system.path(S19.SELECTOR_TMP)
    os.symlink(f"releases/{old}", tmp)
    if system.chown:
        os.lchown(tmp, 0, 0)
    os.rename(tmp, system.path(I.CURRENT))
    I._fsync_directory(system, I.OPT)
    return _post(system, old, new, F3, "UNSELECTED", status)


def stage_ci2p_unstage(system: I.System, old: str, new: str, *, status: Status = I.status) -> dict[str, Any]:
    """ROLLBACK UNSTAGE (F1 -> F0, R1 -> R0, R1W -> R0W; F0 -> F0 with residue): remove `releases/<NEW>` and any
    staging directory or selector temporary an interrupted step left, ONLY while current points to OLD and no process
    uses NEW. OLD, the units, credentials, the ledger and every other path are untouched."""
    I.require_dev_root(system)
    before = ci2p_status(system, old, new, status=status)
    pre = before["rollbackPhase"]
    _need(pre in UNSTAGE and (pre != F0 or bool(before["residue"])),
          f"CI2P_ROLLBACK_PRE_PHASE:{pre}:" + ",".join(before["failures"]))
    _need(before["currentTarget"] == f"releases/{old}", "CI2P_SELECTOR_NOT_OLD")
    users = S23.release_users(system, new)
    _need(not users, "CI2P_NEW_RELEASE_IN_USE:" + ",".join(users))
    _remove_residue(system, new, staging=True)
    doomed = system.path(f"{I.RELEASES}/{new}")
    if os.path.lexists(doomed):
        _need(not doomed.is_symlink() and doomed.is_dir(), "UNSTAGE_TARGET_UNSAFE")
        shutil.rmtree(doomed)
    I._fsync_directory(system, I.RELEASES)
    return _post(system, old, new, UNSTAGE[pre], "UNSTAGED", status)


def _remove_residue(system: I.System, new: str, *, staging: bool) -> None:
    tmp = system.path(S19.SELECTOR_TMP)
    if os.path.lexists(tmp):
        _need(tmp.is_symlink(), "SELECTOR_RESIDUE_UNSAFE")
        tmp.unlink()
    directory = system.path(f"{I.RELEASES}/.{new}.staging")
    if staging and os.path.lexists(directory):
        _need(not directory.is_symlink() and directory.is_dir(), "STAGING_RESIDUE_UNSAFE")
        shutil.rmtree(directory)


# ------------------------------------------------------------------ production ---

def residue(failure: str, new: str) -> bool:
    """The residue an interrupted STAGE or SELECT can leave: NEW's staging directory or the selector temporary."""
    return failure in ("SELECTOR_RESIDUE", f"STAGING_RESIDUE:.{new}.staging")


def rollback_phase(report: Mapping[str, Any]) -> str:
    """The phase with only interrupted-mutation residue set aside: what the rollback forms judge. Every other
    failure keeps its STOP."""
    rest = [failure for failure in report["failures"] if not residue(failure, report["newRelease"])]
    return report["phase"] if rest == report["failures"] else phase({**report, "failures": rest})


def settled(units: Mapping[str, Mapping[str, str | None]], kind: str, state: str) -> str:
    """FAILED for a service that failed with no main process while every socket of it is down: no process runs from
    any release, so it counts as stopped for the selector. Anything else in between stays TRANSITIONAL."""
    if state != "TRANSITIONAL":
        return state
    service = units[SIGNER_SERVICE if kind == "signer" else WITNESS_SERVICE]
    sockets = (SIGNER_SOCKET,) if kind == "signer" else (OWNER_SOCKET, WITNESS_SIGNER_SOCKET)
    if service["ActiveState"] == "failed" and service["MainPID"] in (None, "", "0") \
            and all(units[socket]["ActiveState"] in ("inactive", "failed") for socket in sockets):
        return "FAILED"
    return state


def profile_facts(system: I.System) -> dict[str, Any]:
    """The OWNER_PROD profile, read-only: the pinned files' SHA-256 and the drop-in and authority config listings."""
    files = {path: I._file_sha(system, path) for path in PROFILE_PINS}
    dirs = {path: S23._names(system, path) for path in PROFILE_DIRS}
    config = S23._names(system, I.AUTHORITY_CONFIG)
    return {"files": files, "dirs": dirs, "authorityConfig": config,
            "exact": files == PROFILE_PINS and dirs == PROFILE_DIRS and config == AUTHORITY_CONFIG_NAMES}


def prod_allowances(system: I.System) -> set[str]:
    """Installer V1 failures that only restate a pinned production fact: its needrestart drop-in was never installed
    on this host (absent, not changed), and `deployment.json` beside the installer's names (profile exact)."""
    allowed = set()
    if not os.path.lexists(system.path(I.NEEDRESTART)):
        allowed.add("NEEDRESTART_CONTROL_CHANGED")
    if profile_facts(system)["exact"]:
        allowed.add("LISTING:" + I.AUTHORITY_CONFIG)
    return allowed


def old_bytecode(system: I.System, old: str) -> set[str]:
    """The tree findings for OLD's pinned bytecode, each only while its bytes are the pin."""
    return {"TREE_EXTRA_FILE:" + relative for relative, pin in OLD_BYTECODE.items()
            if I._file_sha(system, f"{I.RELEASES}/{old}/{relative}") == pin}


def foreign_units(system: I.System) -> dict[str, dict[str, str | None]]:
    return {unit: S23._unit_show(system, unit, S19.UNIT_PROPERTIES) for unit in FOREIGN_UNITS}


def venv_available() -> bool:
    """The stage's `python3 -m venv` prerequisite (python3.12-venv): checked, never installed, here."""
    return importlib.util.find_spec("ensurepip") is not None and importlib.util.find_spec("venv") is not None


def ledger_facts(system: I.System) -> dict[str, dict[str, Any]] | None:
    """Every authority ledger record, keyed by primary key, from one consistent snapshot, or None (fail-closed).
    Read-only on the ledger, which is never opened for writing and never copied to disk:
    - At rest (the database alone, no WAL: the signer holds no connection), the database bytes are read twice with
      their inode, size and modification time; the snapshot is used only when both reads are identical and no WAL
      or SHM appeared, and it is read from memory. A concurrent write or checkpoint changes the bytes: None.
    - With a live WAL (both -wal and -shm present), the approved P5 mechanism: a `mode=ro` connection and SQLite's
      online backup API into memory, one read transaction, so SQLite itself guarantees the snapshot is one commit.
      The reader takes part in the shared-memory locking like any reader; no file is added or removed (else None).
    - Any other shape (only one of -wal / -shm, a symlink): None."""
    source = system.path(I.AUTHORITY_LEDGER)
    wal, shm = Path(f"{source}-wal"), Path(f"{source}-shm")
    if source.is_symlink() or not source.is_file() or wal.is_symlink() or shm.is_symlink():
        return None
    listing = sorted(os.listdir(source.parent))
    memory = sqlite3.connect(":memory:")
    try:
        if not os.path.lexists(wal) and not os.path.lexists(shm):
            first, data = _rest(source)
            again, check = _rest(source)
            if first != again or data != check or os.path.lexists(wal) or os.path.lexists(shm):
                return None
            image = bytearray(data)
            if image[18:20] == b"\x02\x02":                      # WAL mode: the in-memory image reads as rollback mode
                image[18:20] = b"\x01\x01"
            memory.deserialize(bytes(image))
        elif wal.is_file() and shm.is_file():
            live = sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True, timeout=5.0)
            try:
                live.backup(memory)
            finally:
                live.close()
        else:
            return None
        if sorted(os.listdir(source.parent)) != listing:
            return None
        return _records(memory)
    except (sqlite3.Error, OSError, I.InstallError):
        return None
    finally:
        memory.close()


def _rest(source: Path) -> tuple[tuple[int, int, int], bytes]:
    with open(source, "rb") as handle:
        before = os.fstat(handle.fileno())
        data = handle.read()
        after = os.fstat(handle.fileno())
    _need((before.st_ino, before.st_size, before.st_mtime_ns) == (after.st_ino, after.st_size, after.st_mtime_ns)
          and len(data) == after.st_size, "CI2P_LEDGER_CHANGED_WHILE_READ")
    return (after.st_ino, after.st_size, after.st_mtime_ns), data


def _records(connection: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Per record: the SHA-256 of the whole row; for the stateful tables also each column's SHA-256 and the state."""
    _need(connection.execute("PRAGMA quick_check").fetchone()[0] == "ok", "CI2P_LEDGER_SNAPSHOT_NOT_OK")
    tables = [row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
    _need(all(_TABLE.fullmatch(table) for table in tables), "CI2P_LEDGER_TABLE_NAME")
    facts: dict[str, dict[str, Any]] = {}
    for table in tables:
        cursor = connection.execute(f'SELECT * FROM "{table}"')
        columns = [column[0] for column in cursor.description]
        rows = {}
        for row in cursor:
            whole = hashlib.sha256(repr(row).encode("utf-8")).hexdigest()
            if table in LEDGER_STATEFUL:
                values = dict(zip(columns, row))
                rows[repr(row[0])] = {"row": whole, "state": values.get("state"),
                                      "fields": {column: None if value is None else
                                                 hashlib.sha256(repr(value).encode("utf-8")).hexdigest()
                                                 for column, value in values.items()}}
            else:
                rows[repr(row[0])] = whole
        facts[table] = rows
    return facts


def _stateful_kept(table: str, then: Mapping[str, Any], now: Any) -> bool:
    """The ledger's own update triggers, restated: a stateful record may change only the columns its table lets
    move, and only while it is not terminal; every other column, signed digests included, stays byte-equal."""
    if not isinstance(now, Mapping) or set(now.get("fields", {})) != set(then["fields"]):
        return False
    rule = LEDGER_STATEFUL[table]
    terminal = then["state"] in rule["terminal"]
    for column, digest in then["fields"].items():
        later = now["fields"][column]
        if column in rule["always"]:
            continue
        if column in rule["once"] and digest is None and not terminal:
            continue
        if column in rule["until_terminal"] and not terminal:
            continue
        if later != digest:
            return False
    return True


def ledger_preserved(baseline: Mapping[str, Any] | None, current: Mapping[str, Any] | None) -> list[str]:
    """`[]` only when every record of `baseline` is still in `current`: byte-equal, or for a stateful record changed
    only as its table's triggers allow (`_stateful_kept`). New records are legitimate and never judged."""
    if not baseline or not current:
        return ["LEDGER_UNREADABLE"]
    lost = []
    for table, rows in sorted(baseline.items()):
        now = current.get(table)
        if now is None:
            lost.append("TABLE:" + table)
            continue
        for key, then in sorted(rows.items()):
            if key not in now:
                lost.append(f"{table}:{key}")
            elif table in LEDGER_STATEFUL and isinstance(then, Mapping):
                if not _stateful_kept(table, then, now[key]):
                    lost.append(f"{table}:{key}")
            elif now[key] != then:
                lost.append(f"{table}:{key}")
    return ["LEDGER_RECORD_NOT_PRESERVED:" + ",".join(lost[:6])] if lost else []


def host_id(machine_id: str) -> str:
    """systemd's application-specific machine id (sd_id128_get_machine_app_specific) for HOST_APP_ID."""
    digest = bytearray(hmac.new(bytes.fromhex(machine_id), bytes.fromhex(HOST_APP_ID), hashlib.sha256).digest()[:16])
    digest[6], digest[8] = (digest[6] & 0x0F) | 0x40, (digest[8] & 0x3F) | 0x80
    return digest.hex()


def _bound_machine_id(system: I.System) -> str:
    """This host's machine id when its derivation is the production pin; otherwise a value no machine id equals, so
    the installer V1's own host check refuses (NOT_DEV_HOST)."""
    try:
        machine_id = system.path("/etc/machine-id").read_text(encoding="ascii").strip()
        if re.fullmatch(r"[0-9a-f]{32}", machine_id) and hmac.compare_digest(host_id(machine_id), PROD_HOST[1]):
            return machine_id
    except (OSError, ValueError):
        pass
    return "NOT-THE-PRODUCTION-HOST"


@contextlib.contextmanager
def prod_host(system: I.System) -> Iterator[None]:
    """The installer V1 bound to the production host for the call: its host checks take the production hostname
    and this host's machine id only when that id derives to the production pin. A release manifest keeps the
    identity its attested build names (as built), so the archive check compares the archive with exactly that
    manifest."""
    saved, manifest_for = (I.DEV_HOSTNAME, I.DEV_MACHINE_ID), I.manifest_for

    def as_built(sha, payloads):
        return {**manifest_for(sha, payloads), "expectedHost": saved[0], "expectedMachineId": saved[1]}

    I.DEV_HOSTNAME, I.DEV_MACHINE_ID = PROD_HOST[0], _bound_machine_id(system)
    I.manifest_for = as_built
    try:
        yield
    finally:
        (I.DEV_HOSTNAME, I.DEV_MACHINE_ID), I.manifest_for = saved, manifest_for


def main(argv: list[str], system: I.System | None = None) -> int:
    system = system or I.System()
    with prod_host(system):
        return _forms(argv, system)


def _forms(argv: list[str], system: I.System) -> int:
    try:
        form, rest = (argv[0], argv[1:]) if argv else ("", [])
        if form == "ci2p-status" and len(rest) == 2:
            I.require_dev_root(system)
            report = ci2p_status(system, rest[0], rest[1])
        elif form == "ci2p-stage" and len(rest) == 5:
            report = stage_ci2p_stage(system, rest[0], rest[1], rest[2], Path(rest[3]), Path(rest[4]))
        elif form == "ci2p-select" and len(rest) == 2:
            report = stage_ci2p_select(system, rest[0], rest[1])
        elif form == "ci2p-retire-old" and len(rest) == 4:
            report = stage_ci2p_retire_old(system, rest[0], rest[1], rest[2], rest[3])
        elif form == "ci2p-unselect" and len(rest) == 2:
            report = stage_ci2p_unselect(system, rest[0], rest[1])
        elif form == "ci2p-unstage" and len(rest) == 2:
            report = stage_ci2p_unstage(system, rest[0], rest[1])
        else:
            raise I.InstallError("USAGE")
    except I.InstallError as exc:
        print(f"ci2prod_release_stages: REFUSED {exc.reason}", file=sys.stderr)
        return 2
    sys.stdout.write(json.dumps(report, sort_keys=True, indent=2) + "\n")
    return 0 if report["result"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
