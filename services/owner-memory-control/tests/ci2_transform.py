"""TEST-ONLY: the exact transform that moves the accepted OWNER_PROD P3 stage tool and operator to the CI2 contract.

`ci2_release_stages.py` and `ci2_operator.py` are the P3 tools (`owner_prod_release_stages.py`,
`owner_prod_operator.py`, both byte-unchanged) with their own module docstring, the three P3 module names moved to the
CI2 modules, every other `P3` / `p3` name moved to CI2, and exactly the block replacements below. The test proves the
CI2 bodies equal this transform of the P3 bodies, so reviewing CI2 means reviewing this table.

The blocks are the owner decisions of 2026-12-08 and nothing else:
- option (a): the transition starts from the stopped state (OLD only, signer and witness stopped since the
  2026-12-03 container restart). The two stop steps become read-only checks; F2 / F3 do not exist; SELECT runs from F1;
  the replacement signer's credentials are judged against the one its unit loads, as there is no running baseline;
- the DEV route: the pinned VPS SSH login, then `systemd-run` into the `lilith-dev` container, where every command runs
  as root (no sudo). The installer V1 is bound to the container's identity for the call, and the two installer facts
  the container makes moot (no sudo binary, no needrestart) are read as such, never skipped when the binary exists;
- the contract delta: 2 members, the witness payload unchanged;
- recovery R1 (2026-12-08, after window A): a host security upgrade restarted the container at F4, so `rebaseline`
  carries the reached records into a new record directory and records one new baseline in which only the foreign unit
  incarnations may differ.
"""

from __future__ import annotations

BODY_MARKER = "\nfrom __future__ import annotations\n"
RENAMES = (("owner_prod_signer_upgrade", "ci2_signer_upgrade"), ("owner_prod_release_stages", "ci2_release_stages"),
           ("owner_prod_operator", "ci2_operator"), ("P3", "CI2"), ("p3", "ci2"))

# (old block after RENAMES, new block): each old block occurs exactly once.
STAGES_BLOCKS = (
    ("import shutil\nimport sys\n",
     "import shutil\nimport sys\nimport types\n"),
    ("# The incarnations this transition ends: the FM-2 owner-accepted replacements (record\n"
     "# personal-memory-fm2-dev-activation §7).\n"
     "ENDING_SIGNER_INCARNATION = (\"c32457250aff4155bce1f54f1648945f\", \"309023\")\n"
     "ENDING_WITNESS_INCARNATION = (\"1089ad88e0eb4c55b167a48cdb898aa1\", \"308690\")\n",
     "# No incarnation ends here (owner decision 2026-12-08, option (a)): the DEV container restart of 2026-12-03 stopped\n"
     "# the P3 signer and witness, and neither unit has run in this boot, so `systemctl show` reports no invocation. A\n"
     "# unit that has run since the boot is not the approved baseline.\n"
     "ENDING_SIGNER_INCARNATION = (\"\", \"0\")\n"
     "ENDING_WITNESS_INCARNATION = (\"\", \"0\")\n"
     "# The DEV container the transition runs in (owner decision 2026-12-08): its hostname and machine id replace the\n"
     "# retired lilith-dev-01 VM's in the installer V1 for the call, and only they are accepted.\n"
     "DEV_CONTAINER = (\"lilith-dev\", \"f37c52d936fd4290a47642469275d4ef\")\n"
     "SUDO = \"/usr/bin/sudo\"\n"
     "NEEDRESTART = (\"/usr/sbin/needrestart\", \"/etc/needrestart\")\n"),
    ("F0, F1, F2, F3, F4, F5, F6, F7 = (\n"
     "    \"F0_OLD_EXACT\", \"F1_NEW_STAGED\", \"F2_SIGNER_STOPPED\", \"F3_WITNESS_STOPPED\", \"F4_NEW_SELECTED\",\n"
     "    \"F5_WITNESS_RUNNING\", \"F6_SIGNER_RUNNING\", \"F7_OLD_RETIRED\")\n"
     "PHASES = (F0, F1, F2, F3, F4, F5, F6, F7)\n"
     "# phase -> (installed releases, selector, signer running from, witness running from); None = stopped.\n"
     "PHASE_STATE = {\n"
     "    F0: ((\"OLD\",), \"OLD\", \"OLD\", \"OLD\"),\n"
     "    F1: ((\"OLD\", \"NEW\"), \"OLD\", \"OLD\", \"OLD\"),\n"
     "    F2: ((\"OLD\", \"NEW\"), \"OLD\", None, \"OLD\"),\n"
     "    F3: ((\"OLD\", \"NEW\"), \"OLD\", None, None),\n",
     "# Option (a): both units are already stopped at F0, so P3's stop phases F2 / F3 do not exist and the select runs\n"
     "# from F1; the later phases keep their P3 names.\n"
     "F0, F1, F4, F5, F6, F7 = (\n"
     "    \"F0_OLD_STOPPED\", \"F1_NEW_STAGED\", \"F4_NEW_SELECTED\", \"F5_WITNESS_RUNNING\", \"F6_SIGNER_RUNNING\",\n"
     "    \"F7_OLD_RETIRED\")\n"
     "PHASES = (F0, F1, F4, F5, F6, F7)\n"
     "# phase -> (installed releases, selector, signer running from, witness running from); None = stopped.\n"
     "PHASE_STATE = {\n"
     "    F0: ((\"OLD\",), \"OLD\", None, None),\n"
     "    F1: ((\"OLD\", \"NEW\"), \"OLD\", None, None),\n"),
    ("`new_payload_pins`): 18 changed, none added or removed.",
     "`new_payload_pins`): 2 changed, none added or removed."),
    ("        allowed = _allowed_installer_failures(state, signer, kpan, credentials)\n",
     "        allowed = _allowed_installer_failures(state, signer, kpan, credentials) | container_allowances(system)\n"),
    ("    \"\"\"SELECT (F3 -> F4): `current -> releases/<NEW>` by symlink(tmp) + rename, ONLY while the signer AND the witness\n"
     "    (service and sockets) are stopped, so neither ending incarnation runs (or restarts) across the selector change.\"\"\"\n"
     "    I.require_dev_root(system)\n"
     "    _require(ci2_status(system, old, new, status=status), F3)\n",
     "    \"\"\"SELECT (F1 -> F4): `current -> releases/<NEW>` by symlink(tmp) + rename, ONLY while the signer AND the witness\n"
     "    (service and sockets) are stopped, so neither unit runs (or restarts) across the selector change.\"\"\"\n"
     "    I.require_dev_root(system)\n"
     "    _require(ci2_status(system, old, new, status=status), F1)\n"),
    ("def main(argv: list[str], system: I.System | None = None) -> int:\n"
     "    system = system or I.System()\n",
     "def container_allowances(system: I.System) -> set[str]:\n"
     "    \"\"\"Installer V1 failures that only restate a fact of the DEV container: with no needrestart installed, its\n"
     "    drop-in has nothing to control. Any needrestart path present keeps the failure.\"\"\"\n"
     "    return set() if any(os.path.lexists(system.path(p)) for p in NEEDRESTART) else {\"NEEDRESTART_CONTROL_CHANGED\"}\n"
     "\n"
     "\n"
     "@contextlib.contextmanager\n"
     "def dev_container(system: I.System) -> Iterator[None]:\n"
     "    \"\"\"The installer V1 bound to the DEV container for the call: its host checks take the container's identity,\n"
     "    and, with no sudo binary at all, the service account's sudo check is answered as the denial it requires (no\n"
     "    binary, no privilege); a present sudo is asked as before. A release manifest keeps the identity its attested\n"
     "    build names (the DEV deployment as built): the archive check compares the archive with exactly that manifest.\"\"\"\n"
     "    saved, run, manifest_for = (I.DEV_HOSTNAME, I.DEV_MACHINE_ID), system.run, I.manifest_for\n"
     "\n"
     "    def as_built(sha, payloads):\n"
     "        return {**manifest_for(sha, payloads), \"expectedHost\": saved[0], \"expectedMachineId\": saved[1]}\n"
     "\n"
     "    def guarded(argv, **kwargs):\n"
     "        if list(argv[:2]) == [SUDO, \"-n\"] and not os.path.lexists(system.path(SUDO)):\n"
     "            return types.SimpleNamespace(args=list(argv), returncode=1, stderr=\"\",\n"
     "                                         stdout=f\"User {argv[-1]} is not allowed to run sudo on {I.DEV_HOSTNAME}.\\n\")\n"
     "        return run(argv, **kwargs)\n"
     "\n"
     "    I.DEV_HOSTNAME, I.DEV_MACHINE_ID = DEV_CONTAINER\n"
     "    system.run, I.manifest_for = guarded, as_built\n"
     "    try:\n"
     "        yield\n"
     "    finally:\n"
     "        (I.DEV_HOSTNAME, I.DEV_MACHINE_ID), system.run, I.manifest_for = saved, run, manifest_for\n"
     "\n"
     "\n"
     "def main(argv: list[str], system: I.System | None = None) -> int:\n"
     "    system = system or I.System()\n"
     "    with dev_container(system):\n"
     "        return _forms(argv, system)\n"
     "\n"
     "\n"
     "def _forms(argv: list[str], system: I.System) -> int:\n"),
)

# Recovery R1: the one new operator form (read-only DEV), inserted before the steps section.
REBASELINE = r'''    def rebaseline(self, repo: Path, old: Path, workdir: Path) -> dict:
        """Read-only DEV, recovery R1 (owner decision 2026-12-08): a host security upgrade restarted the lilith-dev
        container after window A, so the replacement witness started from `old` is gone and `old`'s single-use
        WITNESS_START is consumed. A new, empty record directory takes `old`'s reached STAGE and SELECT, both
        stopped-state checks, the preflight and the observations up to the SELECT post status, byte-exact; then ONE new
        baseline from a fresh F4 status: the signer and witness stopped and not run since the boot, K-WIT, K-PAN, the
        anchor and the signer credentials exactly the preflight's, every foreign unit in its preflight state. Only the
        foreign unit incarnations may differ; they are recorded beside the ones they replace. Later steps and
        verifications in the new directory judge against this baseline; `old` is left as it is."""
        self.pins(repo)
        self._new_release()
        old, workdir = Path(old), Path(workdir)
        _need(old.resolve() != workdir.resolve(), "WORKDIR_IS_THE_OLD_WORKDIR")
        _need(not workdir.exists() or not any(workdir.iterdir()), "WORKDIR_NOT_EMPTY")
        _need(self._step_record(old, "STAGE") is not None, "EARLIER_STEP_NOT_REACHED:STAGE")
        select = self._step_record(old, "SELECT")
        _need(select is not None, "EARLIER_STEP_NOT_REACHED:SELECT")
        for kind in CHECKS:
            check = self._check(old, kind)
            _need(check is not None and check[0].get("result") == f"CI2_{kind}_STOPPED_CONFIRMED",
                  f"{kind}_STOPPED_CHECK_REQUIRED")
        _need(not (old / M6.ATTEMPT_DIR / "ci2-signer-start.json").exists() and self._acceptance(old, "WITNESS") is None,
              "OLD_WORKDIR_PAST_THE_WITNESS")
        baseline, baseline_sha = self._preflight(old)
        last = select.get("postRecheck") or select["post"]
        carried = [f"{M6.ATTEMPT_DIR}/ci2-stage.json", f"{M6.ATTEMPT_DIR}/ci2-select.json"]
        for name in (STEP_DIR, CHECK_DIR, PRE_DIR, OBS_DIR):
            for run in sorted((old / name).iterdir()):
                if (name == STEP_DIR and not run.name.endswith(("-STAGE", "-SELECT"))) \
                        or (name == OBS_DIR and run.name > last):
                    continue
                carried += [p.relative_to(old).as_posix() for p in sorted(run.rglob("*")) if p.is_file()]
        for rel in carried:
            target = workdir / rel
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            target.write_bytes((old / rel).read_bytes())
        status_dir, phase, report = self._status(repo, workdir, "REBASELINE")
        report = report or {}
        reasons = [] if phase == F4 else ["STATUS:" + phase]
        if unit_identity(report, SIGNER_SERVICE) != S.ENDING_SIGNER_INCARNATION \
                or unit_identity(report, WITNESS_SERVICE) != S.ENDING_WITNESS_INCARNATION:
            reasons.append("UNITS_RAN_SINCE_BOOT")
        if report.get("kPan") != "PRESENT_EXACT":
            reasons.append("KPAN_CREDENTIAL_NOT_EXACT")
        for key in ("kWitMeta", "kPanMeta", "anchor", "signerCredentials"):
            if report.get(key) != baseline.get(key):
                reasons.append("NOT_THE_PREFLIGHT:" + key)
        before, now = baseline.get("foreignUnits") or {}, report.get("foreignUnits") or {}
        if sorted(before) != sorted(now):
            reasons.append("FOREIGN_UNITS_NOT_THE_PREFLIGHT_SET")
        for unit in sorted(set(before) & set(now)):
            if any(now[unit].get(key) != before[unit].get(key) for key in ("ActiveState", "SubState")):
                reasons.append("FOREIGN_UNIT_STATE_CHANGED:" + unit)
        out = self._new_numbered(workdir / PRE_DIR, "F4_REBASELINE")
        record = {"status": status_dir.name, "reasons": reasons, "kWitMeta": report.get("kWitMeta"),
                  "kPanMeta": report.get("kPanMeta"), "anchor": report.get("anchor"),
                  "signerCredentials": report.get("signerCredentials"), "foreignUnits": now,
                  "statusSha256": sha256_hex((status_dir / "status.out").read_bytes()),
                  "rebaselineOf": {"workdir": old.name, "preflightSha256": baseline_sha, "foreignUnits": before,
                                   "carried": {rel: sha256_hex((workdir / rel).read_bytes()) for rel in carried}},
                  "result": "CI2_PREFLIGHT_" + ("EXACT" if not reasons else "STOP")}
        data = self._record(out / PREFLIGHT_FILE, record)
        return dict(record, preflightSha256=sha256_hex(data),
                    result="CI2_REBASELINE_" + ("EXACT" if not reasons else "STOP"),
                    next="nothing is authorized; the witness start needs its own CI2-GO-WITNESS-START" if not reasons
                    else "STOP: owner adjudication; no stop, restart or repair")

'''

OPERATOR_BLOCKS = (
    ("import re\nimport sys\n",
     "import os\nimport re\nimport shlex\nimport subprocess\nimport sys\n"),
    ("    FM2_CONTRACT: \"fe2e5fb80f1a5706fca0e591f515b8af11fd191fe240ef58aa05adce2075b584\",\n"
     "    CONTRACT: \"f79a2cb86550203c8b180a922881937bd82645ddab8362fff1ed013a7f8a682b\",\n"
     "    STAGES: \"955751eb119c8ed4af7fc5f1347e3f5ae181f369a2a976d87b18a475942cc6e8\",\n",
     "    FM2_CONTRACT: \"fe2e5fb80f1a5706fca0e591f515b8af11fd191fe240ef58aa05adce2075b584\",\n"
     "    P3_CONTRACT: \"f79a2cb86550203c8b180a922881937bd82645ddab8362fff1ed013a7f8a682b\",\n"
     "    CONTRACT: \"{contract}\",\n"
     "    STAGES: \"{stages}\",\n"),
    ("import fm2_signer_upgrade as FM2  # noqa: E402  (the installed release's contract: OLD)\n",
     "import fm2_signer_upgrade as FM2  # noqa: E402  (the FM-2 contract, through P3)\n"
     "import owner_prod_signer_upgrade as P3  # noqa: E402  (the installed release's contract: OLD)\n"),
    ("CONTRACT = T + \"ci2_signer_upgrade.py\"\n",
     "P3_CONTRACT = T + \"owner_prod_signer_upgrade.py\"\n"
     "CONTRACT = T + \"ci2_signer_upgrade.py\"\n"),
    ("# host reads, signer rule, K-PAN and anchor facts), the FM-1 and FM-2 contracts it builds on and the CI2 contract,\n"
     "# under the system interpreter.\n"
     "STAGES_BUNDLE = (*E23OP.STAGES_BUNDLE, FM1_CONTRACT, FM2_CONTRACT, CONTRACT, STAGES)\n",
     "# host reads, signer rule, K-PAN and anchor facts), the FM-1, FM-2 and P3 contracts it builds on and the CI2\n"
     "# contract, under the system interpreter.\n"
     "STAGES_BUNDLE = (*E23OP.STAGES_BUNDLE, FM1_CONTRACT, FM2_CONTRACT, P3_CONTRACT, CONTRACT, STAGES)\n"),
    ("SIGNER_STOP_COMMAND = E22OP.SIGNER_STOP_COMMAND\n"
     "WITNESS_STOP_COMMAND = E22OP.WITNESS_STOP_COMMAND\n"
     "WITNESS_START_COMMAND = E22OP.WITNESS_START_COMMAND\n"
     "SIGNER_START_COMMAND = E22OP.SIGNER_START_COMMAND\n"
     "TRANSFER_DIR = f\"/home/{M9.OSLOGIN_USER}/lilith-ci2-transfer\"\n",
     "# The route runs every command as root inside the DEV container, which has no sudo: the reviewed start commands\n"
     "# without their `sudo -n` prefix. No stop command: both units are already stopped (option (a)).\n"
     "WITNESS_START_COMMAND = E22OP.WITNESS_START_COMMAND.removeprefix(\"sudo -n \")\n"
     "SIGNER_START_COMMAND = E22OP.SIGNER_START_COMMAND.removeprefix(\"sudo -n \")\n"
     "TRANSFER_DIR = \"/root/lilith-ci2-transfer\"\n"
     "CHECK_DIR, CHECK_FILE = \"checks\", \"CHECK.json\"\n"
     "CHECKS = {\"SIGNER\": SIGNER_SERVICE, \"WITNESS\": WITNESS_SERVICE}\n"
     "# The stopped baseline has no signer credential directory to compare with: the replacement signer must hold\n"
     "# exactly the one credential its installed unit loads (K-ACT, `LoadCredentialEncrypted=owner-actor-signing-key`).\n"
     "SIGNER_CREDENTIALS = [\"owner-actor-signing-key\"]\n"
     "# The DEV route (owner decision 2026-12-08): the owner's SSH login to the VPS with its host key pinned, then\n"
     "# `systemd-run` into the DEV container. The login, host, identity file and pins live in a local route file\n"
     "# (`LILITH_CI2_ROUTE`, JSON), never in this repository; every go names its SHA-256.\n"
     "ROUTE_ENV = \"LILITH_CI2_ROUTE\"\n"
     "ROUTE_KEYS = (\"client\", \"clientSha256\", \"identity\", \"knownHosts\", \"hostKeySha256\", \"user\", \"host\")\n"
     "SSH_OPTIONS = (\"BatchMode=yes\", \"IdentitiesOnly=yes\", \"StrictHostKeyChecking=yes\", \"HostKeyAlgorithms=ssh-ed25519\",\n"
     "               \"ForwardAgent=no\", \"ForwardX11=no\", \"ClearAllForwardings=yes\", \"LogLevel=ERROR\")\n"),
    ("F0, F1, F2, F3, F4, F5, F6, F7 = S.PHASES\n",
     "F0, F1, F4, F5, F6, F7 = S.PHASES\n"),
    ("    \"stop-signer\": (\"SIGNER_STOP\", F1, F2, \"ci2-signer-stop\"),\n"
     "    \"stop-witness\": (\"WITNESS_STOP\", F2, F3, \"ci2-witness-stop\"),\n"
     "    \"select\": (\"SELECT\", F3, F4, \"ci2-select\"),\n",
     "    \"select\": (\"SELECT\", F1, F4, \"ci2-select\"),\n"),
    ("(CI2, DEV_SYNTHETIC, lilith-dev-01 only)",
     "(CI2, DEV_SYNTHETIC, the lilith-dev container only)"),
    ("             \"Control commit: {control}. Operator: \" + OPERATOR + \" SHA-256 {operator}.\",\n",
     "             \"Control commit: {control}. Operator: \" + OPERATOR + \" SHA-256 {operator}. Route file SHA-256 {route}.\",\n"),
    ("beside releases/{old} on lilith-dev-01, exactly one ",
     "beside releases/{old} in the lilith-dev container, exactly one "),
    ("    \"SIGNER_STOP\": (\"I authorize CI2-GO-SIGNER-STOP now: `\" + SIGNER_STOP_COMMAND + \"`, exactly one invocation.\",\n"
     "                    \"It ends the signer incarnation \" + \" / \".join(S.ENDING_SIGNER_INCARNATION) + \"; the service and \"\n"
     "                    \"its socket stop in one transaction.\",\n"
     "                    \"This authorizes the signer stop only.\"),\n"
     "    \"WITNESS_STOP\": (\"I authorize CI2-GO-WITNESS-STOP now: `\" + WITNESS_STOP_COMMAND + \"`, exactly one invocation.\",\n"
     "                     \"It ends the witness incarnation \" + \" / \".join(S.ENDING_WITNESS_INCARNATION) + \"; the service \"\n"
     "                     \"and both sockets stop in one transaction, so it cannot restart across the selector change.\",\n"
     "                     \"This authorizes the witness stop only.\"),\n",
     ""),
    ("               \"This authorizes the selector change only: not a unit start, a credential load or retirement.\"),\n",
     "               \"Stopped-state checks: signer {schk}; witness {wchk}.\",\n"
     "               \"This authorizes the selector change only: not a unit start, a credential load or retirement.\"),\n"),
    ("the witness from releases/{new} (its 2 changed members); exactly one K-WIT",
     "the witness from releases/{new} (its payload unchanged); exactly one K-WIT"),
    ("running the CI2 witness payload from \"",
     "running the unchanged witness payload from \""),
    ("    new_release: str | None = CI2.NEW_RELEASE\n"
     "    new_manifest: str | None = CI2.NEW_MANIFEST_SHA256\n",
     "    new_release: str | None = CI2.NEW_RELEASE\n"
     "    new_manifest: str | None = CI2.NEW_MANIFEST_SHA256\n"
     "\n"
     "    # ------------------------------------------------------------------- route ---\n"
     "\n"
     "    def route(self) -> dict:\n"
     "        \"\"\"The local route file, checked before any launch: the ssh client at its SHA-256, the identity file, and a\n"
     "        known-hosts file holding exactly one ed25519 key, for the route's host, whose fingerprint is the pinned one.\n"
     "        Any doubt is a STOP; there is no fallback route.\"\"\"\n"
     "        path = os.environ.get(ROUTE_ENV, \"\")\n"
     "        _need(bool(path), \"ROUTE_UNSET\")\n"
     "        try:\n"
     "            raw = Path(path).read_bytes()\n"
     "            route = json.loads(raw.decode(\"utf-8\"))\n"
     "            client = Path(route[\"client\"]).read_bytes()\n"
     "            known = Path(route[\"knownHosts\"]).read_bytes().decode(\"ascii\").splitlines()\n"
     "            fields = known[0].split() if len(known) == 1 else []\n"
     "            blob = base64.b64decode(fields[2], validate=True) if len(fields) == 3 else b\"\"\n"
     "        except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError) as exc:\n"
     "            raise Stop(\"ROUTE_UNAVAILABLE\") from exc\n"
     "        _need(isinstance(route, dict) and sorted(route) == sorted(ROUTE_KEYS)\n"
     "              and all(isinstance(route[key], str) and route[key] for key in ROUTE_KEYS), \"ROUTE_INVALID\")\n"
     "        _need(sha256_hex(client) == route[\"clientSha256\"], \"ROUTE_CLIENT_PIN_MISMATCH\")\n"
     "        _need(Path(route[\"identity\"]).is_file(), \"ROUTE_IDENTITY_MISSING\")\n"
     "        _need(fields[:2] == [route[\"host\"], \"ssh-ed25519\"], \"ROUTE_KNOWN_HOSTS_NOT_ONE_KEY\")\n"
     "        fingerprint = \"SHA256:\" + base64.b64encode(bytes.fromhex(sha256_hex(blob))).decode(\"ascii\").rstrip(\"=\")\n"
     "        _need(fingerprint == route[\"hostKeySha256\"], \"ROUTE_HOST_KEY_PIN_MISMATCH\")\n"
     "        return dict(route, sha256=sha256_hex(raw))\n"
     "\n"
     "    def route_argv(self, command: str) -> list[str]:\n"
     "        \"\"\"One invocation inside the DEV container: the pinned ssh login, then `systemd-run --pipe --wait` (root in\n"
     "        the container; stdin, stdout, stderr and the exit status carried), guarded by the container's hostname and\n"
     "        machine id.\"\"\"\n"
     "        route = self.route()\n"
     "        name, machine = S.DEV_CONTAINER\n"
     "        guarded = f'test \"$(hostname)\" = {name} && test \"$(cat /etc/machine-id)\" = {machine} || exit 97; {command}'\n"
     "        remote = f\"sudo -n /usr/bin/systemd-run -M {name} --pipe --quiet --wait /bin/bash -c \" + shlex.quote(guarded)\n"
     "        known = route[\"knownHosts\"]\n"
     "        options = [item for option in (*SSH_OPTIONS, \"UserKnownHostsFile=\" + known, \"GlobalKnownHostsFile=\" + known)\n"
     "                   for item in (\"-o\", option)]\n"
     "        argv = [route[\"client\"], \"-T\", \"-i\", route[\"identity\"], *options, f\"{route['user']}@{route['host']}\", remote]\n"
     "        _need(len(subprocess.list2cmdline(argv)) < M9.COMMAND_LINE_LIMIT, \"COMMAND_LINE_TOO_LONG\")\n"
     "        return argv\n"
     "\n"
     "    def ssh(self, command: str) -> \"subprocess.CompletedProcess[bytes]\":\n"
     "        \"\"\"A plain command over the route (stdin closed).\"\"\"\n"
     "        return self.run(self.route_argv(command))\n"
     "\n"
     "    def plink_argv(self, command: str) -> list[str]:\n"
     "        \"\"\"The stdin route (`plink_stdin`, unchanged) is the same pinned route: this host has no plink route.\"\"\"\n"
     "        return self.route_argv(command)\n"),
    ("| base64 -d | sudo -n {interpreter} -I -B -c",
     "| base64 -d | {interpreter} -I -B -c"),
    ("        \"\"\"F0: OLD only, the FM-2 accepted signer and witness, K-WIT and K-PAN present, the installed witness units,\n",
     "        \"\"\"F0: OLD only, the signer and witness stopped and not run since the boot (option (a)), K-WIT and K-PAN\n"
     "        present, the installed witness units,\n"),
    ("            reasons.append(\"NOT_THE_FM2_ACCEPTED_INCARNATIONS\")\n",
     "            reasons.append(\"UNITS_RAN_SINCE_BOOT\")\n"),
    ("    def _preflight(self, workdir: Path) -> tuple[dict, str]:\n",
     "    def check(self, repo: Path, workdir: Path, kind: str) -> dict:\n"
     "        \"\"\"Read-only, in place of P3's stop step (option (a)): after STAGE, the unit (service and its sockets) is\n"
     "        stopped and has not run in this boot. Recorded once; the SELECT go names both records.\"\"\"\n"
     "        self.pins(repo)\n"
     "        self._new_release()\n"
     "        _need(kind in CHECKS, \"KIND_INVALID\")\n"
     "        _need(self._step_record(workdir, \"STAGE\") is not None, \"EARLIER_STEP_NOT_REACHED:STAGE\")\n"
     "        _need(self._check(workdir, kind) is None, f\"{kind}_ALREADY_CHECKED\")\n"
     "        status_dir, phase, report = self._status(repo, workdir, \"CHECK_\" + kind)\n"
     "        report = report or {}\n"
     "        reasons = [] if phase == F1 else [\"STATUS:\" + phase]\n"
     "        if report.get(kind.lower()) != \"STOPPED\":\n"
     "            reasons.append(f\"{kind}_NOT_STOPPED\")\n"
     "        if unit_identity(report, CHECKS[kind]) != (\"\", \"0\"):\n"
     "            reasons.append(f\"{kind}_RAN_SINCE_BOOT\")\n"
     "        out = self._new_numbered(Path(workdir) / CHECK_DIR, kind)\n"
     "        record = {\"kind\": kind, \"status\": status_dir.name, \"phase\": phase, \"reasons\": reasons,\n"
     "                  \"statusSha256\": sha256_hex((status_dir / \"status.out\").read_bytes()),\n"
     "                  \"result\": f\"CI2_{kind}_STOPPED_\" + (\"CONFIRMED\" if not reasons else \"STOP\")}\n"
     "        data = self._record(out / CHECK_FILE, record)\n"
     "        return dict(record, checkSha256=sha256_hex(data),\n"
     "                    next=\"nothing is authorized; the select needs both checks and its own go\" if not reasons\n"
     "                    else \"STOP: owner adjudication; no stop, restart or repair\")\n"
     "\n"
     "    def _check(self, workdir: Path, kind: str) -> tuple[dict, str] | None:\n"
     "        directory = Path(workdir) / CHECK_DIR\n"
     "        runs = sorted(p for p in directory.iterdir() if p.name.endswith(\"-\" + kind)) if directory.is_dir() else []\n"
     "        if not runs:\n"
     "            return None\n"
     "        _need(len(runs) == 1, \"CHECK_NOT_EXACTLY_ONE:\" + kind)\n"
     "        return _json(runs[0] / CHECK_FILE, \"CHECK_INVALID\"), sha256_hex((runs[0] / CHECK_FILE).read_bytes())\n"
     "\n"
     "    def _preflight(self, workdir: Path) -> tuple[dict, str]:\n"),
    ("                  \"preflight\": preflight_sha, \"phase\": pre, \"observation\": observation}\n",
     "                  \"preflight\": preflight_sha, \"phase\": pre, \"observation\": observation,\n"
     "                  \"route\": self.route()[\"sha256\"]}\n"
     "        if step == \"SELECT\":\n"
     "            for kind, key in ((\"SIGNER\", \"schk\"), (\"WITNESS\", \"wchk\")):\n"
     "                check = self._check(workdir, kind)\n"
     "                _need(check is not None and check[0].get(\"result\") == f\"CI2_{kind}_STOPPED_CONFIRMED\",\n"
     "                      f\"{kind}_STOPPED_CHECK_REQUIRED\")\n"
     "                values[key] = check[1]\n"),
    ("        out = self._new_numbered(Path(workdir) / STEP_DIR, step)\n",
     "        self.route_argv(command)                                                  # every route binding, before the marker\n"
     "        out = self._new_numbered(Path(workdir) / STEP_DIR, step)\n"),
    ("        plain = {\"SIGNER_STOP\": SIGNER_STOP_COMMAND, \"WITNESS_STOP\": WITNESS_STOP_COMMAND,\n"
     "                 \"WITNESS_START\": WITNESS_START_COMMAND, \"SIGNER_START\": SIGNER_START_COMMAND}\n",
     "        plain = {\"WITNESS_START\": WITNESS_START_COMMAND, \"SIGNER_START\": SIGNER_START_COMMAND}\n"),
    ("        for module, path in ((E23OP, E23OP.OPERATOR), (FM1, FM1_CONTRACT), (FM2, FM2_CONTRACT), (CI2, CONTRACT),\n"
     "                             (S, STAGES)):\n",
     "        for module, path in ((E23OP, E23OP.OPERATOR), (FM1, FM1_CONTRACT), (FM2, FM2_CONTRACT), (P3, P3_CONTRACT),\n"
     "                             (CI2, CONTRACT), (S, STAGES)):\n"),
    ("        (\"verify\", 3): lambda a: operator.verify(Path(a[0]), Path(a[1]), a[2]),\n",
     "        (\"verify\", 3): lambda a: operator.verify(Path(a[0]), Path(a[1]), a[2]),\n"
     "        (\"check\", 3): lambda a: operator.check(Path(a[0]), Path(a[1]), a[2]),\n"
     "        (\"rebaseline\", 3): lambda a: operator.rebaseline(Path(a[0]), Path(a[1]), Path(a[2])),\n"),
    ("        if report.get(\"signerCredentials\") != baseline.get(\"signerCredentials\"):\n"
     "            reasons.append(\"SIGNER_CREDENTIALS_CHANGED\")\n",
     "        if report.get(\"signerCredentials\") != SIGNER_CREDENTIALS:\n"
     "            reasons.append(\"SIGNER_CREDENTIALS_NOT_KACT\")\n"),
    ('    # ------------------------------------------------------------------ steps ---\n', REBASELINE + '    # ------------------------------------------------------------------ steps ---\n'),
)


def transform(body: str, blocks, **values: str) -> str:
    for old, new in RENAMES:
        body = body.replace(old, new)
    for old, new in blocks:
        assert body.count(old) == 1, old
        body = body.replace(old, new.format(**values) if values and "{contract}" in new else new)
    return body


def body(source: str) -> str:
    """Everything after the module docstring (each tool's own docstring is reviewed on its own)."""
    assert source.count(BODY_MARKER) == 1
    return source[source.index(BODY_MARKER):]
