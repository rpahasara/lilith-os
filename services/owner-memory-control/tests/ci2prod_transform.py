"""TEST-ONLY: the exact transform that moves the accepted OWNER_PROD P3 stage tool and operator to the production host.

`ci2prod_release_stages.py` and `ci2prod_operator.py` are the P3 tools (`owner_prod_release_stages.py`,
`owner_prod_operator.py`, both byte-unchanged) with their own module docstring, the three P3 module names moved to the
CI2 contract and the CI2-PROD tools, every other `P3` / `p3` name moved to `CI2P` / `ci2p`, and exactly the block
replacements below. The test proves the CI2-PROD bodies equal this transform of the P3 bodies, so reviewing CI2-PROD
means reviewing this table (the P3 F-phase ladder, stop steps, markers, goes and acceptances are otherwise unchanged).

The blocks are the owner's production transition requirements (GO 2026-12-11) and nothing else:
- the releases: the CI2 contract (`ci2_signer_upgrade`, OLD 88a1168 -> NEW 0e37418, 2 changed members, the attested
  build be58a697 reused unchanged) under its own production mode name;
- the production host: the installer V1's host checks bound to the production hostname and machine id for the call,
  the machine id pinned only as its systemd application-specific derivation (never the raw id, which systemd treats
  as confidential) (a release manifest keeps the identity its attested build names), the OWNER_PROD profile (`deployment.json` and the
  three unit drop-ins) pinned byte-exact in every status and in the route guard, the running signer and witness
  incarnations pinned as the ones this transition ends, the production foreign units, and the three production facts
  the DEV-built installer V1 reads differently, each allowed only exactly (the needrestart drop-in absent, the
  `deployment.json` name beside the installer's, OLD's pinned bytecode);
- the route: the owner's pinned SSH login (local route file named by SHA-256 in every go), with the reviewed
  `sudo -n` commands unchanged, guarded by hostname, the derived machine id and the `deployment.json` bytes;
- fail-closed preflight facts: the venv prerequisite of the stage, a readable authority ledger, the profile;
- ledger preservation: per-record digests of one consistent in-memory snapshot of the authority ledger; every record
  of the preflight baseline must still be present, byte-equal except the columns the ledger's own update triggers let
  move, after every step;
- a failed unit (no process, sockets down) counts as stopped for the selector, never as running;
- rollback: two new stage forms (`ci2p-unselect`, `ci2p-unstage`, which also clears the residue of an interrupted
  stage or select) and six operator rollback steps, each once under its own owner go from an exact pre-phase, back
  to OLD with replacement incarnations, and a read-only rollback verification against the preflight baseline.
"""

from __future__ import annotations

BODY_MARKER = "\nfrom __future__ import annotations\n"
RENAMES = (("owner_prod_signer_upgrade", "ci2_signer_upgrade"),
           ("owner_prod_release_stages", "ci2prod_release_stages"),
           ("owner_prod_operator", "ci2prod_operator"), ("P3", "CI2P"), ("p3", "ci2p"))

# ---------------------------------------------------------------------------------------------- stage tool ---

_PROD_CONSTANTS = r'''# The incarnations this transition ends: the OWNER_PROD signer and witness running on the production host since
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
'''

_ROLLBACK_PHASES = r'''    F7: (("NEW",), "NEW", "NEW", "NEW"),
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
'''

_PROD_FUNCTIONS = r'''def stage_ci2p_unselect(system: I.System, old: str, new: str, *, status: Status = I.status) -> dict[str, Any]:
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
'''

STAGES_BLOCKS = (
    ("import hashlib\nimport json\n", "import hashlib\nimport hmac\nimport importlib.util\nimport json\n"),
    ("import shutil\nimport sys\n", "import shutil\nimport sqlite3\nimport sys\n"),
    ("MODE = CI2P.MODE\n",
     "MODE = \"UPGRADE_CI2_CAREER_CORRECTION_OWNER_PROD\"           # the CI2 contract's releases, on the production host\n"),
    ("# The incarnations this transition ends: the FM-2 owner-accepted replacements (record\n"
     "# personal-memory-fm2-dev-activation §7).\n"
     "ENDING_SIGNER_INCARNATION = (\"c32457250aff4155bce1f54f1648945f\", \"309023\")\n"
     "ENDING_WITNESS_INCARNATION = (\"1089ad88e0eb4c55b167a48cdb898aa1\", \"308690\")\n", _PROD_CONSTANTS),
    ("FOREIGN_UNITS = S23.FOREIGN_UNITS\n",
     "# The production units whose incarnations the transition leaves unchanged (S23's are the DEV host's).\n"
     "FOREIGN_UNITS = (\"lilith-core-api.service\", \"hermes-gateway.service\", \"lilith-first-memory-context.socket\")\n"),
    ("    F7: ((\"NEW\",), \"NEW\", \"NEW\", \"NEW\"),\n}\n", _ROLLBACK_PHASES),
    ("STOP_KPAN = \"FS_KPAN_CREDENTIAL_NOT_EXACT\"\n",
     "STOP_KPAN = \"FS_KPAN_CREDENTIAL_NOT_EXACT\"\nSTOP_PROFILE = \"FS_PROD_PROFILE_NOT_EXACT\"\n"),
    ("    \"\"\"NEW = OLD moved by exactly the contract delta (`new_payload_pins`): 18 changed, none added or removed.\"\"\"\n",
     "    \"\"\"NEW = OLD moved by exactly the contract delta (`new_payload_pins`): 2 changed, none added or removed.\"\"\"\n"),
    ("    trees = {sha: I.release_tree_failures(system, sha) for sha in shas if I.SHA40.fullmatch(sha)}   # own manifest\n",
     "    trees = {sha: [found for found in I.release_tree_failures(system, sha)               # own manifest; OLD's\n"
     "                   if sha != old or found not in old_bytecode(system, old)]              # pinned bytecode only\n"
     "             for sha in shas if I.SHA40.fullmatch(sha)}\n"),
    ("    signer, witness = S22.signer_state(units), S19.witness_state(units)\n",
     "    signer = settled(units, \"signer\", S22.signer_state(units))\n"
     "    witness = settled(units, \"witness\", S19.witness_state(units))\n"),
    ("        allowed = _allowed_installer_failures(state, signer, kpan, credentials)\n",
     "        allowed = _allowed_installer_failures(state, signer, kpan, credentials) | prod_allowances(system)\n"),
    ("              \"foreignUnits\": S23.foreign_units(system),\n",
     "              \"foreignUnits\": foreign_units(system), \"profile\": profile_facts(system),\n"
     "              \"ledger\": ledger_facts(system), \"venvAvailable\": venv_available(),\n"),
    ("    report[\"phase\"] = phase(report)\n    return report\n",
     "    report[\"phase\"] = phase(report)\n"
     "    report[\"residue\"] = [failure for failure in failures if residue(failure, new)]\n"
     "    report[\"rollbackPhase\"] = rollback_phase(report)\n"
     "    return report\n"),
    ("    if report[\"state\"] == INCONSISTENT:\n        return STOP_INCONSISTENT\n",
     "    if not report[\"profile\"][\"exact\"]:                         # the OWNER_PROD profile, before anything else\n"
     "        return STOP_PROFILE\n"
     "    if report[\"state\"] == INCONSISTENT:\n        return STOP_INCONSISTENT\n"),
    ("        if identity is None or (release == old) != (identity == \"ending\"):\n",
     "        if identity is None or (release != old and identity == \"ending\"):\n"),
    ("    shape = {kind: (None if state == \"STOPPED\" else (\"OLD\" if release == old else \"NEW\"))\n"
     "             for kind, (state, release, _i) in units.items()}\n",
     "    shape = {kind: (None if state in (\"STOPPED\", \"FAILED\") else\n"
     "                    ((\"OLD\" if identity == \"ending\" else \"OLD_R\") if release == old else \"NEW\"))\n"
     "             for kind, (state, release, identity) in units.items()}\n"),
    ("    return next((name for name, want in PHASE_STATE.items()\n",
     "    return next((name for name, want in {**PHASE_STATE, **ROLLBACK_STATE}.items()\n"),
    ("    _require(ci2p_status(system, old, new, status=status), F0)\n    with layout_v3():\n",
     "    _require(ci2p_status(system, old, new, status=status), F0)\n"
     "    _need(venv_available(), \"CI2P_VENV_UNAVAILABLE\")              # checked before anything is written\n"
     "    with layout_v3():\n"),
    ("def main(argv: list[str], system: I.System | None = None) -> int:\n    system = system or I.System()\n    try:\n",
     _PROD_FUNCTIONS),
    ("            report = stage_ci2p_retire_old(system, rest[0], rest[1], rest[2], rest[3])\n",
     "            report = stage_ci2p_retire_old(system, rest[0], rest[1], rest[2], rest[3])\n"
     "        elif form == \"ci2p-unselect\" and len(rest) == 2:\n"
     "            report = stage_ci2p_unselect(system, rest[0], rest[1])\n"
     "        elif form == \"ci2p-unstage\" and len(rest) == 2:\n"
     "            report = stage_ci2p_unstage(system, rest[0], rest[1])\n"),
)

# ------------------------------------------------------------------------------------------------ operator ---

_ROUTE_CONSTANTS = r'''TRANSFER_DIR = "/root/lilith-ci2prod-transfer"
# The production route (owner GO 2026-12-11): the owner's SSH login to the production host with its host key pinned;
# the reviewed commands keep their `sudo -n`. The login, host, identity file and pins live in a local route file
# (`LILITH_CI2PROD_ROUTE`, JSON), never in this repository; every go names its SHA-256.
ROUTE_ENV = "LILITH_CI2PROD_ROUTE"
ROUTE_KEYS = ("client", "clientSha256", "identity", "knownHosts", "hostKeySha256", "user", "host")
SSH_OPTIONS = ("BatchMode=yes", "IdentitiesOnly=yes", "StrictHostKeyChecking=yes", "HostKeyAlgorithms=ssh-ed25519",
               "ForwardAgent=no", "ForwardX11=no", "ClearAllForwardings=yes", "LogLevel=ERROR")
'''

_ROLLBACK_CONSTANTS = r'''ORDER = [step for step, _p, _q, _m in STEPS.values()]
R2, R1, R1W, R0, R0W = S.ROLLBACK_PHASES
# Rollback steps: form -> (step, {pre-phase: post-phase}, marker). Each runs at most once, under its own owner go,
# from the exact pre-phase a fresh read-only gate observes (judged with interrupted-mutation residue set aside), and
# returns the units to OLD; no step writes the ledger, custody, credentials or the anchor chain.
ROLLBACK = {
    "rollback-stop-signer": ("RB_SIGNER_STOP", {F6: F5}, "ci2p-rb-signer-stop"),
    "rollback-stop-witness": ("RB_WITNESS_STOP", {F5: F4}, "ci2p-rb-witness-stop"),
    "rollback-unselect": ("RB_UNSELECT", {F4: F3}, "ci2p-rb-unselect"),
    "rollback-start-witness": ("RB_WITNESS_START", {F3: R2}, "ci2p-rb-witness-start"),
    "rollback-start-signer": ("RB_SIGNER_START", {R2: R1, F2: R1W}, "ci2p-rb-signer-start"),
    "rollback-unstage": ("RB_UNSTAGE", dict(S.UNSTAGE), "ci2p-rb-unstage"),
}
RB_BY_STEP = {step: (form, moves, marker) for form, (step, moves, marker) in ROLLBACK.items()}
RB_RESTORED = (F0, R0, R0W)
NOT_JUDGED = ("STATUS_NOT_RECEIVED", "STATUS_MALFORMED", "STATUS_REJUDGED_DIFFERENTLY")
'''

_ROLLBACK_GO = r'''               "This authorizes the retirement only: not owner registration, First Memory, a career correction or "
               "Cognitive Integrity activation."),
}
RB_GO_LINES = {
    "RB_SIGNER_STOP": ("I authorize CI2P-GO-ROLLBACK-SIGNER-STOP now: `" + SIGNER_STOP_COMMAND + "`, exactly one "
                       "invocation: the signer running from releases/{new} stops (service and socket), {pre} -> {post}.",),
    "RB_WITNESS_STOP": ("I authorize CI2P-GO-ROLLBACK-WITNESS-STOP now: `" + WITNESS_STOP_COMMAND + "`, exactly one "
                        "invocation: the witness running from releases/{new} stops (service and both sockets), "
                        "{pre} -> {post}.",),
    "RB_UNSELECT": ("I authorize CI2P-GO-ROLLBACK-UNSELECT now: point current back to releases/{old} while the signer "
                    "and the witness are stopped, exactly one invocation of ci2prod_release_stages ci2p-unselect, "
                    "{pre} -> {post}.",),
    "RB_WITNESS_START": ("I authorize CI2P-GO-ROLLBACK-WITNESS-START now: `" + WITNESS_START_COMMAND + "`, exactly one "
                         "invocation: the witness from releases/{old}; one K-WIT and one K-PAN load of the custodied "
                         "blobs (K-WIT inode {kwit_ino}, K-PAN inode {kpan_ino}), no automatic retry, {pre} -> {post}.",),
    "RB_SIGNER_START": ("I authorize CI2P-GO-ROLLBACK-SIGNER-START now: `" + SIGNER_START_COMMAND + "`, exactly one "
                        "invocation of the service start path, never the socket: the signer from releases/{old}; at "
                        "most one K-ACT load, no automatic retry, {pre} -> {post}.",),
    "RB_UNSTAGE": ("I authorize CI2P-GO-ROLLBACK-UNSTAGE now: remove releases/{new} and any staging or selector residue "
                   "of an interrupted step, exactly one invocation of ci2prod_release_stages ci2p-unstage, while "
                   "current points to releases/{old} and no process uses releases/{new}, {pre} -> {post}.",),
}
RB_COMMON = ("This authorizes this rollback step only: no forward step, retirement, credential change or repair; the "
             "authority ledger, custody, credentials and the Privacy anchor chain are never written.",)
'''

_ROUTE_METHODS = r'''    # ------------------------------------------------------------------- route ---

    def route(self) -> dict:
        """The local route file, checked before any launch: the ssh client at its SHA-256, the identity file, and a
        known-hosts file holding exactly one ed25519 key, for the route's host, whose fingerprint is the pinned one.
        Any doubt is a STOP; there is no fallback route."""
        path = os.environ.get(ROUTE_ENV, "")
        _need(bool(path), "ROUTE_UNSET")
        try:
            raw = Path(path).read_bytes()
            route = json.loads(raw.decode("utf-8"))
            client = Path(route["client"]).read_bytes()
            known = Path(route["knownHosts"]).read_bytes().decode("ascii").splitlines()
            fields = known[0].split() if len(known) == 1 else []
            blob = base64.b64decode(fields[2], validate=True) if len(fields) == 3 else b""
        except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError) as exc:
            raise Stop("ROUTE_UNAVAILABLE") from exc
        _need(isinstance(route, dict) and sorted(route) == sorted(ROUTE_KEYS)
              and all(isinstance(route[key], str) and route[key] for key in ROUTE_KEYS), "ROUTE_INVALID")
        _need(sha256_hex(client) == route["clientSha256"], "ROUTE_CLIENT_PIN_MISMATCH")
        _need(Path(route["identity"]).is_file(), "ROUTE_IDENTITY_MISSING")
        _need(fields[:2] == [route["host"], "ssh-ed25519"], "ROUTE_KNOWN_HOSTS_NOT_ONE_KEY")
        fingerprint = "SHA256:" + base64.b64encode(bytes.fromhex(sha256_hex(blob))).decode("ascii").rstrip("=")
        _need(fingerprint == route["hostKeySha256"], "ROUTE_HOST_KEY_PIN_MISMATCH")
        return dict(route, sha256=sha256_hex(raw))

    def route_argv(self, command: str) -> list[str]:
        """One invocation on the production host: the pinned ssh login, whose `sudo -n` runs each reviewed command,
        guarded by the host's name, its derived machine id and the OWNER_PROD `deployment.json` bytes (exit 97
        otherwise). The raw machine id is never read into the command or its output."""
        route = self.route()
        name, machine = S.PROD_HOST
        guarded = (f'test "$(hostname)" = {name} && test "$(systemd-id128 machine-id --app-specific={S.HOST_APP_ID})"'
                   f' = {machine} && test '
                   f'"$(sha256sum < {S.DEPLOYMENT} | cut -c1-64)" = {S.PROFILE_PINS[S.DEPLOYMENT]} || exit 97; '
                   f'{command}')
        remote = "/bin/bash -c " + shlex.quote(guarded)
        known = route["knownHosts"]
        options = [item for option in (*SSH_OPTIONS, "UserKnownHostsFile=" + known, "GlobalKnownHostsFile=" + known)
                   for item in ("-o", option)]
        argv = [route["client"], "-T", "-i", route["identity"], *options, f"{route['user']}@{route['host']}", remote]
        _need(len(subprocess.list2cmdline(argv)) < M9.COMMAND_LINE_LIMIT, "COMMAND_LINE_TOO_LONG")
        return argv

    def ssh(self, command: str) -> "subprocess.CompletedProcess[bytes]":
        """A plain command over the route (stdin closed)."""
        return self.run(self.route_argv(command))

    def plink_argv(self, command: str) -> list[str]:
        """The stdin route (`plink_stdin`, unchanged) is the same pinned route: this host has no plink route."""
        return self.route_argv(command)

    # ------------------------------------------------------------ pinned bytes ---
'''

_ROLLBACK_METHODS = r'''    # --------------------------------------------------------------- rollback ---

    def _rollback_started(self, workdir: Path) -> bool:
        return any((Path(workdir) / M6.ATTEMPT_DIR / f"{marker}.json").exists() for _s, _m, marker in ROLLBACK.values())

    def _latest_rollback_status(self, workdir: Path, step: str) -> tuple[dict, str, str]:
        """The latest recorded status, re-judged from its retained bytes; its rollback phase must be one this step
        moves from."""
        directory = Path(workdir) / OBS_DIR
        runs = sorted(directory.iterdir()) if directory.is_dir() else []
        _need(bool(runs), "NO_STATUS")
        raw = (runs[-1] / "status.out").read_bytes()
        verdict = _json(runs[-1] / "VERDICT.json", "VERDICT_INVALID")
        _need(verdict.get("statusSha256") == sha256_hex(raw), "VERDICT_NOT_THE_STATUS")
        judged, report = self.judge_status(raw, verdict.get("code"), self._new_release()[0])
        _need(judged not in NOT_JUDGED and report is not None, "STATUS_NOT_JUDGED:" + judged)
        pre = report["rollbackPhase"]
        _need(pre in RB_BY_STEP[step][1] and (step != "RB_UNSTAGE" or pre != F0 or bool(report["residue"])),
              f"LATEST_STATUS_NOT_A_{step}_PRE_PHASE:{pre}")                      # F0 unstages residue only
        return report, verdict["statusSha256"], pre

    def _rollback_values(self, workdir: Path, step: str, pins: dict, new: str, manifest: str) -> dict:
        preflight, preflight_sha = self._preflight(workdir)
        report, observation, pre = self._latest_rollback_status(workdir, step)
        values = {"old": OLD, "new": new, "manifest": manifest, "archive": CI2P.NEW_RELEASE_ATTESTATION["archiveSha256"],
                  "control": pins["control"], "operator": pins["operatorSha256"], "route": self.route()["sha256"],
                  "preflight": preflight_sha, "phase": pre, "observation": observation, "pre": pre,
                  "post": RB_BY_STEP[step][1][pre]}
        if step == "RB_WITNESS_START":
            _need(report.get("kPanMeta") == preflight["kPanMeta"] and report.get("kWitMeta") == preflight["kWitMeta"],
                  "WITNESS_CREDENTIALS_NOT_THE_PREFLIGHT_CREDENTIALS")
            values.update(kwit_ino=report["kWitMeta"]["ino"], kpan_ino=report["kPanMeta"]["ino"])
        return values

    @staticmethod
    def _rollback_text(step: str, values: dict) -> bytes:
        lines = RB_GO_LINES[step] + RB_COMMON + GO_COMMON
        return ("\n".join(line.format(**values) for line in lines) + "\n").encode("ascii")

    def _rollback_command(self, repo: Path, step: str, new: str) -> tuple[str, bytes | None]:
        plain = {"RB_SIGNER_STOP": SIGNER_STOP_COMMAND, "RB_WITNESS_STOP": WITNESS_STOP_COMMAND,
                 "RB_WITNESS_START": WITNESS_START_COMMAND, "RB_SIGNER_START": SIGNER_START_COMMAND}
        if step in plain:
            return plain[step], None
        form = {"RB_UNSELECT": "ci2p-unselect", "RB_UNSTAGE": "ci2p-unstage"}[step]
        return self.bundled(repo, STAGES_BUNDLE, f"{form} {OLD} {new}")

    def _rollback(self, repo: Path, workdir: Path, step: str, go_file: Path) -> dict:
        """One owner rollback go, one fresh read-only gate at its pre-phase, one marker, ONE remote invocation, one
        read-only post status. Never retried; a STOP is re-observed read-only and adjudicated by the owner."""
        pins = self.pins(repo)
        new, manifest = self._new_release()
        _, moves, marker = RB_BY_STEP[step]
        _need(not (Path(workdir) / M6.ATTEMPT_DIR / f"{marker}.json").exists(), "ATTEMPT_ALREADY_CONSUMED:" + marker)
        raw = Path(go_file).read_bytes()
        values = self._rollback_values(workdir, step, pins, new, manifest)
        _need(raw == self._rollback_text(step, values), "GO_NOT_CANONICAL")
        gate, phase, report = self._status(repo, workdir, f"{step}_PRE")                 # read-only, before the marker
        _need(phase not in NOT_JUDGED and report is not None and report["rollbackPhase"] == values["pre"],
              f"GATE_NOT_{values['pre']}:" + str(phase if report is None else report["rollbackPhase"]))
        if step == "RB_WITNESS_START":
            _need((report["kWitMeta"]["ino"], report["kPanMeta"]["ino"]) == (values["kwit_ino"], values["kpan_ino"]),
                  "WITNESS_CREDENTIALS_NOT_THE_GO_CREDENTIALS")
        command, stdin = self._rollback_command(repo, step, new)
        out = self._new_numbered(Path(workdir) / STEP_DIR, step)
        self._one_attempt(workdir, marker, raw)                                           # the go is consumed HERE
        code = self._save(out, marker, self._invoke_once(command, stdin))
        post_dir, phase, post = self._status(repo, workdir, f"{step}_POST")
        recheck = None
        if code == 0 and _json(post_dir / "VERDICT.json", "VERDICT_INVALID").get("code") == CLIENT_EXIT_CRASH:
            recheck_dir, phase, post = self._status(repo, workdir, f"{step}_POST_RECHECK")   # one; read-only
            recheck = recheck_dir.name
        reached_phase = None if post is None or phase in NOT_JUDGED else post["rollbackPhase"]
        reached = code == 0 and reached_phase == values["post"]
        record = {"step": step, "marker": marker, "goSha256": sha256_hex(raw), "gate": gate.name, "code": code,
                  "post": post_dir.name, "postRecheck": recheck, "postPhase": reached_phase, "pre": values["pre"],
                  "expected": values["post"],
                  "result": f"CI2P_{step}_" + ("REACHED_" + values["post"] if reached else "STOP")}
        self._record(out / STEP_FILE, record)
        return dict(record, next="nothing further is authorized by this; the next rollback step needs its own owner go"
                    if reached else "STOP: no retry, no automatic stop or start; read-only re-observation and owner "
                                    "adjudication")

    def verify_rollback(self, repo: Path, workdir: Path) -> dict:
        """Read-only: OLD only with the units back on OLD, against the preflight baseline (credentials, anchor,
        profile, foreign units and every ledger record of the baseline)."""
        self.pins(repo)
        self._new_release()
        baseline, _ = self._preflight(workdir)
        _need(self._rollback_started(workdir), "ROLLBACK_NOT_STARTED")
        status_dir, phase, report = self._status(repo, workdir, "VERIFY_ROLLBACK")
        reasons = judge_rollback(report or {}, baseline)
        out = self._new_numbered(Path(workdir) / VERIFY_DIR, "ROLLBACK")
        record = {"kind": "ROLLBACK", "status": status_dir.name, "phase": phase, "reasons": reasons,
                  "signer": unit_identity(report or {}, SIGNER_SERVICE),
                  "witness": unit_identity(report or {}, WITNESS_SERVICE),
                  "statusSha256": sha256_hex((status_dir / "status.out").read_bytes()),
                  "result": "CI2P_ROLLBACK_" + ("VERIFIED" if not reasons else "STOP")}
        data = self._record(out / VERIFY_FILE, record)
        return dict(record, verifySha256=sha256_hex(data),
                    next="nothing is authorized; the restored incarnations become a baseline only by a reviewed re-pin"
                    if not reasons else "STOP: owner adjudication; no stop, restart or repair")

    # ------------------------------------------------------------- verification ---
'''

_JUDGE_ROLLBACK = r'''def judge_rollback(report: dict, baseline: dict) -> list[str]:
    """`[]` only for OLD alone, current -> OLD, no residue, both units back on OLD (or never stopped), every boundary
    of the preflight baseline unchanged and every ledger record of the baseline preserved."""
    reasons = []
    if report.get("phase") not in RB_RESTORED or report.get("result") != "PASS" or report.get("residue"):
        reasons.append("PHASE:" + str(report.get("phase")))
    if report.get("releaseEntries") != [OLD] or report.get("currentTarget") != f"releases/{OLD}":
        reasons.append("NOT_OLD_ONLY")
    if report.get("witness") != "RUNNING" or report.get("witnessCredentials") != S.WITNESS_CREDENTIALS:
        reasons.append("WITNESS_NOT_RUNNING_WITH_KWIT_AND_KPAN")
    if report.get("signer") != "RUNNING" or report.get("signerCredentials") != baseline.get("signerCredentials"):
        reasons.append("SIGNER_NOT_RUNNING_WITH_ITS_CREDENTIALS")
    for key, reason in (("kWitMeta", "KWIT_CREDENTIAL_CHANGED"), ("kPanMeta", "KPAN_CREDENTIAL_CHANGED"),
                        ("anchor", "ANCHOR_STATE_CHANGED"), ("foreignUnits", "FOREIGN_UNIT_INCARNATION_CHANGED")):
        if report.get(key) is None or report.get(key) != baseline.get(key):
            reasons.append(reason)
    if report.get("witnessUnits") != "NEW":
        reasons.append("WITNESS_UNITS_NOT_INSTALLED_EXACT")
    if not (report.get("profile") or {}).get("exact"):
        reasons.append("PROD_PROFILE_NOT_EXACT")
    return reasons + S.ledger_preserved(baseline.get("ledger"), report.get("ledger"))


@dataclass
class Operator(E22OP.Operator):
'''

OPERATOR_BLOCKS = (
    ("import json\nimport re\nimport sys\n", "import json\nimport os\nimport re\nimport shlex\nimport subprocess\nimport sys\n"),
    ("import fm2_signer_upgrade as FM2  # noqa: E402  (the installed release's contract: OLD)\n"
     "import ci2_signer_upgrade as CI2P  # noqa: E402  (this transition's contract)\n",
     "import fm2_signer_upgrade as FM2  # noqa: E402  (the FM-2 contract, through P3)\n"
     "import owner_prod_signer_upgrade as P3  # noqa: E402  (the P3 contract: OLD's release, through CI2)\n"
     "import ci2_signer_upgrade as CI2P  # noqa: E402  (this transition's releases and delta: the CI2 contract)\n"),
    ("FM2_CONTRACT = T + \"fm2_signer_upgrade.py\"\n",
     "FM2_CONTRACT = T + \"fm2_signer_upgrade.py\"\nP3_CONTRACT = T + \"owner_prod_signer_upgrade.py\"\n"),
    ("    CONTRACT: \"f79a2cb86550203c8b180a922881937bd82645ddab8362fff1ed013a7f8a682b\",\n"
     "    STAGES: \"955751eb119c8ed4af7fc5f1347e3f5ae181f369a2a976d87b18a475942cc6e8\",\n",
     "    P3_CONTRACT: \"f79a2cb86550203c8b180a922881937bd82645ddab8362fff1ed013a7f8a682b\",\n"
     "    CONTRACT: \"864600e178e25a139bb94e023a95fa1be4e4b5652f905d8704b2dbb03d499f94\",\n"
     "    STAGES: \"{stages}\",\n"),
    ("STAGES_BUNDLE = (*E23OP.STAGES_BUNDLE, FM1_CONTRACT, FM2_CONTRACT, CONTRACT, STAGES)\n",
     "STAGES_BUNDLE = (*E23OP.STAGES_BUNDLE, FM1_CONTRACT, FM2_CONTRACT, P3_CONTRACT, CONTRACT, STAGES)\n"),
    ("TRANSFER_DIR = f\"/home/{M9.OSLOGIN_USER}/lilith-ci2p-transfer\"\n", _ROUTE_CONSTANTS),
    ("ORDER = [step for step, _p, _q, _m in STEPS.values()]\n", _ROLLBACK_CONSTANTS),
    ("GO_COMMON = (\"Mode: \" + CI2P.MODE + \" (CI2P, DEV_SYNTHETIC, lilith-dev-01 only). OLD release {old}; NEW release {new}, \"\n"
     "             \"manifest SHA-256 {manifest}, archive SHA-256 {archive}.\",\n"
     "             \"Control commit: {control}. Operator: \" + OPERATOR + \" SHA-256 {operator}.\",\n",
     "GO_COMMON = (\"Mode: \" + S.MODE + \" (CI2-PROD, OWNER_PROD, the production host \" + S.PROD_HOST[0] + \" only). OLD \"\n"
     "             \"release {old}; NEW release {new}, manifest SHA-256 {manifest}, archive SHA-256 {archive}.\",\n"
     "             \"Control commit: {control}. Operator: \" + OPERATOR + \" SHA-256 {operator}. Route file SHA-256 {route}.\",\n"),
    ("beside releases/{old} on lilith-dev-01, exactly one ", "beside releases/{old} on the production host, exactly one "),
    ("the witness from releases/{new} (its 2 changed members); exactly one K-WIT",
     "the witness from releases/{new} (its payload unchanged); exactly one K-WIT"),
    ("                     \"registration, memory creation, authority or PROD.\"),\n",
     "                     \"registration, memory creation, a career correction or Cognitive Integrity activation.\"),\n"),
    ("               \"This authorizes the retirement only: not owner registration, First Memory, authority or PROD.\"),\n}\n",
     _ROLLBACK_GO),
    ("running the CI2P witness payload from ", "running the unchanged witness payload from "),
    ("               \"authority or PROD.\"),\n}\n",
     "               \"a career correction or Cognitive Integrity activation.\"),\n}\n"),
    ("    if report.get(\"foreignUnits\") != baseline.get(\"foreignUnits\"):\n"
     "        reasons.append(\"FOREIGN_UNIT_INCARNATION_CHANGED\")\n",
     "    if report.get(\"foreignUnits\") != baseline.get(\"foreignUnits\"):\n"
     "        reasons.append(\"FOREIGN_UNIT_INCARNATION_CHANGED\")\n"
     "    if not (report.get(\"profile\") or {}).get(\"exact\"):\n"
     "        reasons.append(\"PROD_PROFILE_NOT_EXACT\")\n"
     "    reasons += S.ledger_preserved(baseline.get(\"ledger\"), report.get(\"ledger\"))\n"),
    ("@dataclass\nclass Operator(E22OP.Operator):\n", _JUDGE_ROLLBACK),
    ("    # ------------------------------------------------------------ pinned bytes ---\n", _ROUTE_METHODS),
    ("(FM2, FM2_CONTRACT), (CI2P, CONTRACT),\n", "(FM2, FM2_CONTRACT), (P3, P3_CONTRACT),\n                             (CI2P, CONTRACT),\n"),
    ("report.get(\"mode\") != CI2P.MODE", "report.get(\"mode\") != S.MODE"),
    ("            local = S.phase(report)\n        except (KeyError, TypeError, AttributeError, ValueError):\n"
     "            return \"STATUS_MALFORMED\", report\n"
     "        if local != report.get(\"phase\") or",
     "            local = S.phase(report)\n            rollback = S.rollback_phase(report)\n"
     "        except (KeyError, TypeError, AttributeError, ValueError):\n"
     "            return \"STATUS_MALFORMED\", report\n"
     "        if local != report.get(\"phase\") or rollback != report.get(\"rollbackPhase\") or"),
    ("            reasons.append(\"NOT_THE_FM2_ACCEPTED_INCARNATIONS\")\n",
     "            reasons.append(\"NOT_THE_PINNED_PROD_INCARNATIONS\")\n"
     "        if report.get(\"venvAvailable\") is not True:\n"
     "            reasons.append(\"PYTHON_VENV_UNAVAILABLE\")\n"
     "        if not report.get(\"ledger\"):\n"
     "            reasons.append(\"LEDGER_UNREADABLE\")\n"),
    ("\"signerCredentials\": report.get(\"signerCredentials\"), \"foreignUnits\": report.get(\"foreignUnits\"),\n",
     "\"signerCredentials\": report.get(\"signerCredentials\"), \"foreignUnits\": report.get(\"foreignUnits\"),\n"
     "                  \"ledger\": report.get(\"ledger\"), \"profile\": report.get(\"profile\"),\n"),
    ("        _, pre, _, _ = BY_STEP[step]\n        for earlier in ORDER[:ORDER.index(step)]:\n",
     "        _need(not self._rollback_started(workdir), \"ROLLBACK_STARTED\")\n"
     "        _, pre, _, _ = BY_STEP[step]\n        for earlier in ORDER[:ORDER.index(step)]:\n"),
    ("                  \"control\": pins[\"control\"], \"operator\": pins[\"operatorSha256\"],\n                  \"preflight\"",
     "                  \"control\": pins[\"control\"], \"operator\": pins[\"operatorSha256\"], \"route\": self.route()[\"sha256\"],\n"
     "                  \"preflight\""),
    ("    # ------------------------------------------------------------- verification ---\n", _ROLLBACK_METHODS),
    ("        else:\n            _need(what in BY_STEP, \"RENDER_INVALID\")\n",
     "        elif what in RB_BY_STEP:\n"
     "            text = self._rollback_text(what, self._rollback_values(workdir, what, pins, new, manifest))\n"
     "        else:\n            _need(what in BY_STEP, \"RENDER_INVALID\")\n"),
    ("           for form, (step, _p, _q, _m) in STEPS.items()},\n    }\n",
     "           for form, (step, _p, _q, _m) in STEPS.items()},\n"
     "        **{(form, 3): (lambda step: lambda a: operator._rollback(Path(a[0]), Path(a[1]), step, Path(a[2])))(step)\n"
     "           for form, (step, _m, _k) in ROLLBACK.items()},\n"
     "        (\"verify-rollback\", 2): lambda a: operator.verify_rollback(Path(a[0]), Path(a[1])),\n    }\n"),
)


def transform(body: str, blocks, **values: str) -> str:
    for old, new in RENAMES:
        body = body.replace(old, new)
    for old, new in blocks:
        assert body.count(old) == 1, old
        for key, value in values.items():
            new = new.replace("{" + key + "}", value) if key == "stages" else new
        body = body.replace(old, new)
    return body


def body(source: str) -> str:
    """Everything after the module docstring (each tool's own docstring is reviewed on its own)."""
    assert source.count(BODY_MARKER) == 1
    return source[source.index(BODY_MARKER):]
