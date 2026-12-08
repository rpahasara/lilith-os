"""CI2 (F0, F1, F4 … F7): `ci2_release_stages` and `ci2_operator` on the E-23 fake-systemd DEV root, container shape.

Record: docs/architecture/cognitive-integrity-ci2-dev-transition.md. TEST-ONLY: the P3 transition tests moved to CI2.
The host is the E-23 synthetic root (`test_trackb_e23_release_stages.E23Host`) in the post-P3, post-reboot container
shape: 88a1168 installed, the unchanged E-23 witness units loaded, K-PAN present, the Privacy anchor v1 chain written,
the container's hostname and machine id, no sudo, no needrestart, and the signer and witness stopped and not run since
the boot. NEW is the 0e37418 merge's payload in archive layout v3. The operator's transport seams deliver every BOOT
bundle to the REAL stage tool and every reviewed unit command to the fake units. Nothing contacts DEV, runs systemctl,
opens a socket or touches a credential. `TransformTests` prove the CI2 tools are the P3 tools moved by exactly
`ci2_transform`; `RouteTests` pin the route checks.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
TOOLS = ROOT / "services/owner-memory-control/tools"
for _p in (TOOLS, HERE, ROOT / "services/authority-dev/ceremony", ROOT / "services/authority-dev"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import test_owner_prod_p3_transition as PT  # noqa: E402  (the 88a1168 payload builder)
import test_personal_memory_fm2_transition as FT  # noqa: E402  (fakes)
import test_trackb_e23_release_stages as H  # noqa: E402  (the E-23 fake-systemd host and fixtures)
from test_trackb_e23_release_stages import E23, I, T19  # noqa: E402

import ci2_operator as OP  # noqa: E402
import ci2_release_stages as S  # noqa: E402
import ci2_signer_upgrade as CI2  # noqa: E402
import ci2_transform as X  # noqa: E402
import fm2_signer_upgrade as FM2  # noqa: E402
import owner_prod_signer_upgrade as P3  # noqa: E402

OLD, NEW = CI2.OLD_RELEASE, CI2.NEW_RELEASE
NEW_SIGNER = ("5" * 32, "4242")
NEW_WITNESS = ("6" * 32, "4343")
CONTAINER, MACHINE = S.DEV_CONTAINER
ROUTE_SHA = "e" * 64
sha, done = FT.sha, FT.done


def build_new(root: Path, wheelhouse: Path) -> dict[str, bytes]:
    """The CI2 NEW payload (archive layout v3): the build with every runtime member at its 0e37418 bytes."""
    import build_authority_dev_release as B
    import release_file_set as RFS

    source_of = {target: source for source, target in RFS.RUNTIME_SOURCE_MAP.items()}
    return {member: H.IL.old_source_bytes(source_of[member], NEW) if member in source_of else data
            for member, data in B.build_payloads(root, wheelhouse).items()}


class CI2Host(H.E23Host):
    """The synthetic root at F0: 88a1168 selected with the (E-23 NEW, unchanged since) witness unit files loaded,
    K-WIT and K-PAN present, the anchor directory holding the v1 chain, the DEV container's identity, and the signer
    and witness stopped with no invocation since the boot. No `deployment.json`, no sudo, no needrestart."""

    def __init__(self, root: Path, old_payloads: dict[str, bytes]):  # noqa: D107
        with mock.patch.object(H, "OLD", OLD):                          # the E-23 host, installed at 88a1168
            super().__init__(root, old_payloads)
        self.keygen()
        anchor = self.p(S.ANCHOR_DIR)
        (anchor / "chain").mkdir(parents=True)
        os.chmod(anchor, 0o700)
        (anchor / "anchor.lock").write_bytes(b"")
        (anchor / "chain/00000001.json").write_bytes(FT.ANCHOR_V1)
        self.signer_stopped()
        self.stopped()
        (root / "etc/machine-id").write_text(MACHINE + "\n", encoding="ascii")

    def system(self, **overrides) -> I.System:
        return super().system(**{"hostname": lambda: CONTAINER, **overrides})

    def signer_running(self, identity, release, restarts="0") -> None:
        """The E-23 fake signer, holding the one credential the installed signer unit loads (K-ACT)."""
        super().signer_running(identity, release, restarts)
        credentials = self.p(S.SIGNER_RUNTIME_CREDENTIALS)
        (credentials / "authority-signing-key").rename(credentials / OP.SIGNER_CREDENTIALS[0])


class Base(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        house = stack.enter_context(T19.stand_in_wheels())
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.out = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.old_payloads = PT.build_new(ROOT, house)                    # the installed 88a1168 payload (layout v3)
        self.new_payloads = build_new(ROOT, house)                       # the 0e37418 payload (layout v3)
        self.host = CI2Host(self.root, self.old_payloads)
        self.system = self.host.system()
        with S.layout_v3():
            self.archive, self.stamp, self.manifest = T19.archive_for(self.out, NEW, self.new_payloads)
        # Stand-in wheels: the archive cannot carry the attested manifest; only the manifest pin is patched (the delta
        # pins and NEW are the contract's).
        stack.enter_context(mock.patch.object(CI2, "NEW_MANIFEST_SHA256", self.manifest))
        stack.enter_context(mock.patch.object(S.I, "verify_archive", self.verify_v3))

    def verify_v3(self, archive, attestation, expected):
        assert set(CI2.LAYOUT_ADDED) | set(E23.PAYLOAD_ADDED) <= I.EXPECTED_PATHS, "stage must bind layout v3"
        return VERIFY(archive, attestation, expected)

    def contained(self, call, *args, **kwargs):
        """One form, as `ci2_release_stages.main` runs it: inside `dev_container`."""
        with S.dev_container(self.system):
            return call(*args, **kwargs)

    def status(self):
        return self.contained(S.ci2_status, self.system, OLD, NEW, status=self.host.status)

    def stage(self, manifest=None, archive=None, stamp=None):
        return self.contained(S.stage_ci2_stage, self.system, OLD, NEW, manifest or self.manifest,
                              archive or self.archive, stamp or self.stamp, status=self.host.status)

    def select(self):
        return self.contained(S.stage_ci2_select, self.system, OLD, NEW, status=self.host.status)

    def retire(self, signer=NEW_SIGNER[0], witness=NEW_WITNESS[0]):
        return self.contained(S.stage_ci2_retire_old, self.system, OLD, NEW, signer, witness, status=self.host.status)

    def refused(self, prefix, call, *args, **kwargs):
        with self.assertRaises(I.InstallError) as caught:
            call(*args, **kwargs)
        self.assertTrue(caught.exception.reason.startswith(prefix), caught.exception.reason)

    def private_state(self) -> dict[str, str]:
        """Every byte the transition must never write: custody, ledger, witness state, anchor chain, credentials."""
        return self.host.snapshot()


VERIFY = I.verify_archive


@unittest.skipUnless(T19.POSIX, "release trees need POSIX modes and symlinks")
class StageTests(Base):
    def test_f0_is_the_post_reboot_container_host(self):
        report = self.status()
        self.assertEqual((report["state"], report["result"], report["phase"]), (S.OLD_ONLY, "PASS", S.F0),
                         report["failures"])
        self.assertEqual((report["signer"], report["witness"]), ("STOPPED", "STOPPED"))
        self.assertEqual({unit: (facts["InvocationID"], facts["MainPID"]) for unit, facts in report["units"].items()
                          if unit in (S.SIGNER_SERVICE, S.WITNESS_SERVICE)},
                         {S.SIGNER_SERVICE: S.ENDING_SIGNER_INCARNATION, S.WITNESS_SERVICE: S.ENDING_WITNESS_INCARNATION})
        self.assertEqual((report["kPan"], report["witnessUnits"], report["witnessCredentials"]),
                         ("PRESENT_EXACT", "NEW", None))
        self.assertEqual(report["anchor"]["chain"], {"00000001.json": sha(FT.ANCHOR_V1)})
        self.assertEqual(report["oldReleaseUsers"], [])
        self.assertFalse(self.host.p("/etc/lilith-authority-dev/deployment.json").exists())

    def test_the_full_f0_to_f7_rehearsal_never_stops_a_unit(self):
        before, anchor = self.private_state(), self.status()["anchor"]
        seen = [self.status()["phase"], self.stage()["phase"], self.select()["phase"]]
        self.host.running(NEW_WITNESS, NEW)                              # one start: K-WIT + K-PAN, the witness
        seen.append(self.status()["phase"])
        self.host.signer_running(NEW_SIGNER, NEW)                        # one start: K-ACT
        seen.append(self.status()["phase"])
        retired = self.retire()
        seen.append(retired["phase"])
        self.assertEqual(seen, list(S.PHASES))
        self.assertEqual((retired["state"], retired["result"], retired["oldReleaseUsers"]), (S.RETIRED, "PASS", []))
        self.assertFalse(self.host.p(f"{I.RELEASES}/{OLD}").exists())
        self.assertEqual(self.private_state(), before)                   # custody, ledger, witness state untouched
        self.assertEqual(retired["anchor"], anchor)                      # the Privacy anchor chain untouched
        self.assertEqual(retired["foreignUnits"], H.FOREIGN)
        mutating = [c for c in self.host.calls if Path(c[0]).name in ("systemctl", "systemd-tmpfiles")
                    and c[1] != "show"]
        self.assertEqual(mutating, [])
        installed = {p: sha(self.host.p(f"{I.RELEASES}/{NEW}/{p}").read_bytes()) for p in CI2.PAYLOAD_DELTA}
        self.assertEqual(installed, {p: after for p, (_b, after) in CI2.PAYLOAD_DELTA.items()})
        witness = {p: sha(self.host.p(f"{I.RELEASES}/{NEW}/{p}").read_bytes()) for p in self.old_payloads
                   if p.startswith("lilith_recovery_witness/")}
        self.assertEqual(witness, {p: sha(self.old_payloads[p]) for p in witness})   # the witness payload unchanged
        self.assertFalse(self.host.p("/etc/lilith-authority-dev/deployment.json").exists())   # never PROD

    def test_a_unit_that_ran_since_the_boot_is_not_the_baseline(self):
        for start in (lambda: self.host.running(("7" * 32, "77"), OLD),
                      lambda: self.host.signer_running(("8" * 32, "88"), OLD)):
            with self.subTest(start=start):
                start()
                self.assertEqual(self.status()["phase"], S.STOP_RESTARTED)
                self.refused("CI2_PRE_PHASE:" + S.STOP_RESTARTED, self.stage)
                self.host.stopped()
                self.host.signer_stopped()
                self.assertEqual(self.status()["phase"], S.F0)

    def test_select_needs_both_units_stopped_a_witness_on_old_never_crosses_the_selector(self):
        self.stage()
        self.host.running(("7" * 32, "77"), OLD)
        self.refused("CI2_PRE_PHASE:" + S.STOP_RESTARTED, self.select)
        self.assertEqual(os.readlink(self.root / "opt/lilith-authority-dev/current"), f"releases/{OLD}")
        self.host.stopped()
        self.select()
        self.host.running(("7" * 32, "77"), OLD)
        self.assertEqual(self.status()["phase"], S.STOP_ACROSS_SELECT)
        self.host.running(NEW_WITNESS, NEW)
        self.host.units[S.WITNESS_SERVICE]["NRestarts"] = "1"
        self.assertEqual(self.status()["phase"], S.STOP_RESTARTED)

    def test_old_cannot_be_retired_while_anything_uses_it(self):
        self.stage()
        self.select()
        self.host.running(NEW_WITNESS, NEW)
        self.refused("CI2_PRE_PHASE:F5_WITNESS_RUNNING", self.retire)
        self.host.signer_running(NEW_SIGNER, NEW)
        self.refused("CI2_REPLACEMENT_INVOCATION_INVALID", self.retire, "")
        self.refused("CI2_ACCEPTED_REPLACEMENTS_NOT_RUNNING", self.retire, "8" * 32)
        stray = self.root / "proc/999"
        stray.mkdir()
        (stray / "maps").write_text(f"7f00-7f10 r-xp 0 08:01 1 {I.RELEASES}/{OLD}/venv/lib/x.so\n", encoding="ascii")
        self.refused("CI2_OLD_RELEASE_IN_USE:999", self.retire)
        self.assertTrue(self.host.p(f"{I.RELEASES}/{OLD}").is_dir())
        (stray / "maps").unlink()
        self.assertEqual(self.retire()["phase"], S.F7)

    def test_stage_refuses_any_other_payload_or_manifest(self):
        cases = {
            "a witness member with other bytes": {**self.new_payloads, "lilith_recovery_witness/server.py":
                                                  self.new_payloads["lilith_recovery_witness/server.py"] + b"\n"},
            "a delta member left at OLD": {**self.new_payloads, "lilith_authority_dev/protocol.py":
                                           self.old_payloads["lilith_authority_dev/protocol.py"]},
            "a member outside the delta": {**self.new_payloads, "lilith_authority_dev/core.py":
                                           self.new_payloads["lilith_authority_dev/core.py"] + b"\n"},
        }
        for label, payloads in cases.items():
            with self.subTest(label=label):
                out = Path(tempfile.mkdtemp(dir=self.out))
                with S.layout_v3():
                    archive, stamp, manifest = T19.archive_for(out, NEW, payloads)
                self.refused("CI2_MANIFEST_PIN_INVALID", self.stage, manifest, archive, stamp)
                with mock.patch.object(CI2, "NEW_MANIFEST_SHA256", manifest):
                    self.refused("CI2_PAYLOAD_DELTA", self.stage, manifest, archive, stamp)
        self.assertEqual(sorted(os.listdir(self.root / "opt/lilith-authority-dev/releases")), [OLD])
        self.stage()
        self.refused("CI2_PRE_PHASE:F1_NEW_STAGED", self.stage)

    def test_credentials_units_and_anchor_are_stops_in_every_phase(self):
        os.chmod(self.host.p(S.KPAN_BLOB), 0o640)
        self.assertEqual(self.status()["phase"], S.STOP_KPAN)
        os.chmod(self.host.p(S.KPAN_BLOB), 0o600)
        target = H.S.WITNESS_HOST_FILES["assets/lilith-recovery-witness.service"]
        saved = self.host.p(target).read_bytes()
        self.host.write(target, saved + b"\n")
        self.assertEqual(self.status()["phase"], S.STOP_UNITS)
        self.host.write(target, saved)
        (self.host.p(S.ANCHOR_DIR) / "unexpected").write_bytes(b"")
        self.assertEqual(self.status()["phase"], S.STOP_UNITS)
        (self.host.p(S.ANCHOR_DIR) / "unexpected").unlink()
        self.assertEqual(self.status()["phase"], S.F0)
        self.refused("CI2_OLD_RELEASE_NOT_THE_INSTALLED_RELEASE", S.ci2_status, self.system, P3.OLD_RELEASE, NEW)
        self.refused("CI2_NEW_RELEASE_NOT_THE_PINNED_RELEASE", S.ci2_status, self.system, OLD, "b" * 40)

    def test_an_extra_file_in_the_old_tree_is_a_stop(self):
        """Bytecode beside the installed OLD tree is an extra file: the tree check stays exact (no allowance)."""
        cache = self.host.p(f"{I.RELEASES}/{OLD}/lilith_memory/__pycache__")
        cache.mkdir()
        (cache / "owner_proof.cpython-312.pyc").write_bytes(b"bytecode")
        report = self.status()
        self.assertEqual(report["phase"], S.STOP_INCONSISTENT)
        self.assertIn("TREE_EXTRA_FILE:lilith_memory/__pycache__/owner_proof.cpython-312.pyc", report["failures"][0])
        (cache / "owner_proof.cpython-312.pyc").unlink()
        cache.rmdir()
        self.assertEqual(self.status()["phase"], S.F0)

    def test_only_the_container_is_a_dev_host(self):
        for label, overrides, machine in (("the retired VM", {"hostname": lambda: "lilith-dev-01"}, MACHINE),
                                          ("PROD", {"hostname": lambda: "lilith-01"}, MACHINE),
                                          ("the VM's machine id", {}, I.DEV_MACHINE_ID)):
            with self.subTest(label):
                (self.root / "etc/machine-id").write_text(machine + "\n", encoding="ascii")
                system = self.host.system(**overrides)
                for form in (["ci2-stage", OLD, NEW, self.manifest, str(self.archive), str(self.stamp)],
                             ["ci2-select", OLD, NEW], ["ci2-status", OLD, NEW],
                             ["ci2-retire-old", OLD, NEW, "5" * 32, "6" * 32]):
                    self.assertEqual(S.main(form, system=system), 2, form[0])
        self.assertEqual(S.main(["ci2-witness-units", OLD, NEW], system=self.system), 2)

    def test_dev_container_binds_only_for_the_call_and_answers_a_missing_sudo(self):
        (self.root / "etc/machine-id").write_text(MACHINE + "\n", encoding="ascii")
        self.refused("NOT_DEV_HOST", I.require_dev_root, self.system)          # outside: the installer's own pins
        ask = [S.SUDO, "-n", "-l", "-U", I.SERVICE_USER]
        with S.dev_container(self.system):
            I.require_dev_root(self.system)
            self.assertEqual((I.DEV_HOSTNAME, I.DEV_MACHINE_ID), S.DEV_CONTAINER)
            answer = self.system.run(ask)
            self.assertEqual(answer.stdout.strip(), f"User {I.SERVICE_USER} is not allowed to run sudo on {CONTAINER}.")
            self.assertEqual(answer.returncode, 1)
            self.host.write(S.SUDO, b"#!/bin/false\n")                       # a present sudo is asked, never answered
            self.assertEqual(self.system.run(ask).stdout, "")
            built = I.manifest_for(NEW, {})                                   # the attested build's identity, kept
            self.assertEqual((built["expectedHost"], built["expectedMachineId"]),
                             ("lilith-dev-01", "ae929170e6fa4c8ab9cc7b9547238d9d"))
        self.assertEqual((I.DEV_HOSTNAME, I.DEV_MACHINE_ID), ("lilith-dev-01", "ae929170e6fa4c8ab9cc7b9547238d9d"))
        self.assertEqual(I.manifest_for(NEW, {}), built)
        self.assertEqual(self.system.run, self.host.run)

    def test_needrestart_is_moot_only_while_absent(self):
        self.host.installer_failures.append("NEEDRESTART_CONTROL_CHANGED")
        self.assertEqual(self.status()["phase"], S.F0)
        self.host.p("/etc/needrestart").mkdir()
        report = self.status()
        self.assertEqual(report["phase"], S.STOP_INCONSISTENT)
        self.assertIn("INSTALLER:NEEDRESTART_CONTROL_CHANGED", report["failures"])


class FakeOperator(OP.Operator):
    def attach(self, dev) -> "FakeOperator":
        self.dev = dev
        return self

    def pins(self, repo):
        return {"control": "c" * 40, "operatorSha256": "d" * 64, "tools": dict(OP.ALL_PINS),
                "result": "CI2_TOOL_PINS_EXACT"}

    def tool_bytes(self, repo, path):
        data = (ROOT / path).read_bytes()
        assert sha(data) == OP.ALL_PINS[path], path
        return data

    def route(self):
        return {"sha256": ROUTE_SHA}

    def route_argv(self, command):
        return ["route", command]

    def plink_stdin(self, command, data):
        return self.dev.plink(command, data)

    def _invoke(self, command):
        return self.dev.invoke(command)

    def ssh(self, command):
        raise AssertionError("no other remote route: " + command)


class Dev(FT.Dev):
    """The DEV container, synthetic, with the CI2 entry point and forms (root: no sudo in any command)."""

    def plink(self, command: str, payload: bytes):
        import gzip
        import re

        assert "sudo" not in command, command
        match = re.search(r"grep -qx '([0-9a-f]{64})'.*base64 -d \| (\S+) -I -B -c \"[^\"]+\" (\S+) (\S+) (.*)\Z",
                          command)
        assert match is not None, command
        digest, interpreter, pins, entry, rest = match.groups()
        assert sha(payload.rstrip(b"\n")) == digest
        sources = json.loads(gzip.decompress(base64.b64decode(payload)))
        declared = dict(item.split("=", 1) for item in pins.split(","))
        assert list(sources) == list(declared) and all(sha(s.encode()) == declared[n] for n, s in sources.items())
        assert entry == "ci2_release_stages" and interpreter == OP.M9.SYSTEM_PYTHON
        assert list(sources) == [Path(p).stem for p in OP.STAGES_BUNDLE]
        args = rest.split()
        assert args[1:3] == [OLD, NEW], args
        if args[0] != "ci2-status":
            self.mutations.append(args[0])
        t = self.test
        try:
            if args[0] == "ci2-status":
                report = t.status()
            elif args[0] == "ci2-stage":
                assert args[4:] == [f"{OP.TRANSFER_DIR}/release-{NEW}.tar.gz", f"{OP.TRANSFER_DIR}/release-{NEW}.json"]
                report = t.stage(args[3])
            elif args[0] == "ci2-select":
                report = t.select()
            else:
                assert args[0] == "ci2-retire-old"
                report = t.retire(args[3], args[4])
        except I.InstallError as exc:
            return done(2, err=f"ci2_release_stages: REFUSED {exc.reason}\n".encode())
        return done(0 if report["result"] == "PASS" else 1, out=json.dumps(report).encode())

    def invoke(self, command: str):
        self.mutations.append(command)
        selected = (self.host.root / "opt/lilith-authority-dev/current").readlink().name
        if command == OP.WITNESS_START_COMMAND:
            self.host.running(NEW_WITNESS, selected)
        elif command == OP.SIGNER_START_COMMAND:
            self.host.signer_running(NEW_SIGNER, selected)
        else:
            raise AssertionError(command)
        return done()


@unittest.skipUnless(T19.POSIX, "release trees need POSIX modes and symlinks")
class OperatorTests(Base):
    def setUp(self):
        super().setUp()
        self.work = Path(tempfile.mkdtemp(dir=self.out))
        self.dev = Dev(self)
        self.op = FakeOperator(new_manifest=self.manifest).attach(self.dev)
        self.repo = Path("repo")

    def go(self, step: str) -> Path:
        path = self.work / f"go-{step}.txt"
        path.write_bytes(self.op.render(self.repo, self.work, step)["text"].encode("ascii"))
        return path

    def run_step(self, step: str) -> dict:
        self.op.status(self.repo, self.work, step + "_GATE")
        return self.op._step(self.repo, self.work, step, self.go(step))

    def check_both(self) -> None:
        for kind in ("SIGNER", "WITNESS"):
            self.assertEqual(self.op.check(self.repo, self.work, kind)["result"], f"CI2_{kind}_STOPPED_CONFIRMED")

    def accept(self, kind: str) -> dict:
        verified = self.op.verify(self.repo, self.work, kind)
        self.assertEqual(verified["result"], f"CI2_{kind}_VERIFIED", verified["reasons"])
        statement = self.work / f"accept-{kind}.txt"
        statement.write_bytes(self.op.render(self.repo, self.work, "ACCEPT_" + kind)["text"].encode("ascii"))
        return self.op._accept(self.repo, self.work, kind, statement)

    def stop(self, reason: str, call, *args):
        with self.assertRaises(OP.Stop) as caught:
            call(*args)
        self.assertIn(reason, str(caught.exception))

    def to(self, last: str) -> None:
        self.assertEqual(self.op.preflight(self.repo, self.work)["result"], "CI2_PREFLIGHT_EXACT")
        for step in OP.ORDER[:OP.ORDER.index(last) + 1]:
            if step == "SELECT":
                self.check_both()
            if step == "SIGNER_START":
                self.accept("WITNESS")
            if step == "RETIRE":
                self.accept("SIGNER")
            self.assertTrue(self.run_step(step)["result"].startswith(f"CI2_{step}_REACHED"), step)

    def test_the_full_mocked_transition_f0_to_f7(self):
        before = self.private_state()
        phases = [self.op.preflight(self.repo, self.work)["result"]]
        for step in OP.ORDER:
            if step == "SELECT":
                self.check_both()
            if step == "SIGNER_START":
                self.accept("WITNESS")
            if step == "RETIRE":
                self.accept("SIGNER")
            record = self.run_step(step)
            self.assertEqual(record["result"], f"CI2_{step}_REACHED_{record['expected']}", record)
            phases.append(record["postPhase"])
        self.assertEqual(phases, ["CI2_PREFLIGHT_EXACT", *S.PHASES[1:]])
        self.assertEqual(self.dev.mutations, ["ci2-stage", "ci2-select", OP.WITNESS_START_COMMAND,
                                              OP.SIGNER_START_COMMAND, "ci2-retire-old"])
        self.assertFalse((self.root / f"opt/lilith-authority-dev/releases/{OLD}").exists())
        markers = sorted(p.name for p in (self.work / OP.M6.ATTEMPT_DIR).iterdir())
        self.assertEqual(markers, sorted(f"{m}.json" for _s, _p, _q, m in OP.STEPS.values()))
        self.assertEqual(self.private_state(), before)

    def test_select_needs_both_confirmed_checks_after_stage(self):
        self.assertEqual(self.op.preflight(self.repo, self.work)["result"], "CI2_PREFLIGHT_EXACT")
        self.stop("EARLIER_STEP_NOT_REACHED:STAGE", self.op.check, self.repo, self.work, "SIGNER")
        self.run_step("STAGE")
        self.op.status(self.repo, self.work, "F1")
        self.stop("SIGNER_STOPPED_CHECK_REQUIRED", self.op.render, self.repo, self.work, "SELECT")
        self.op.check(self.repo, self.work, "SIGNER")
        self.stop("SIGNER_ALREADY_CHECKED", self.op.check, self.repo, self.work, "SIGNER")
        self.stop("WITNESS_STOPPED_CHECK_REQUIRED", self.op.render, self.repo, self.work, "SELECT")
        self.op.check(self.repo, self.work, "WITNESS")
        text = self.op.render(self.repo, self.work, "SELECT")["text"]
        for kind in ("SIGNER", "WITNESS"):
            self.assertIn(self.op._check(self.work, kind)[1], text)
        self.stop("KIND_INVALID", self.op.check, self.repo, self.work, "BROKER")
        self.assertEqual(self.dev.mutations, ["ci2-stage"])

    def test_a_unit_running_at_the_check_is_a_stop(self):
        self.to("STAGE")
        self.host.signer_running(("7" * 32, "77"), OLD)
        record = self.op.check(self.repo, self.work, "SIGNER")
        self.assertEqual(record["result"], "CI2_SIGNER_STOPPED_STOP")
        self.assertIn("SIGNER_NOT_STOPPED", record["reasons"])
        self.assertIn("SIGNER_RAN_SINCE_BOOT", record["reasons"])
        self.op.check(self.repo, self.work, "WITNESS")
        self.stop("LATEST_STATUS_NOT_F1_NEW_STAGED:FS_ENDING_INCARNATION_CHANGED", self.op.render, self.repo,
                  self.work, "SELECT")
        self.host.signer_stopped()                                       # a recorded STOP is final: no re-check
        self.op.status(self.repo, self.work, "F1")
        self.stop("SIGNER_ALREADY_CHECKED", self.op.check, self.repo, self.work, "SIGNER")
        self.stop("SIGNER_STOPPED_CHECK_REQUIRED", self.op.render, self.repo, self.work, "SELECT")
        self.assertEqual(self.dev.mutations, ["ci2-stage"])

    def test_the_signer_must_hold_exactly_its_unit_credential(self):
        self.to("SIGNER_START")
        credentials = self.host.p(S.SIGNER_RUNTIME_CREDENTIALS)
        (credentials / "extra-key").write_bytes(b"")
        verified = self.op.verify(self.repo, self.work, "SIGNER")
        self.assertEqual(verified["result"], "CI2_SIGNER_STOP")
        self.assertIn("SIGNER_CREDENTIALS_NOT_KACT", verified["reasons"])
        (credentials / "extra-key").unlink()
        self.assertEqual(self.op.verify(self.repo, self.work, "SIGNER")["result"], "CI2_SIGNER_VERIFIED")

    def test_every_go_names_the_route_the_ci2_release_and_only_its_own_step(self):
        self.to("SELECT")
        self.op.status(self.repo, self.work, "F4")
        text = self.op.render(self.repo, self.work, "WITNESS_START")["text"]
        self.assertIn("exactly one K-WIT and one K-PAN load", text)
        self.assertIn("(its payload unchanged)", text)
        self.assertIn(CI2.NEW_RELEASE_ATTESTATION["archiveSha256"], text)
        self.assertIn(CI2.MODE, text)
        self.assertIn(f"Route file SHA-256 {ROUTE_SHA}.", text)
        self.assertIn("the lilith-dev container only", text)
        self.assertNotIn("sudo", text)
        self.assertNotIn("lilith-dev-01", text)
        self.assertNotIn("PROD release", text)
        self.run_step("WITNESS_START")
        self.op.status(self.repo, self.work, "F5")
        self.stop("WITNESS_ACCEPTANCE_REQUIRED", self.op.render, self.repo, self.work, "SIGNER_START")

    def test_a_changed_anchor_or_credential_is_never_a_verified_witness(self):
        self.to("WITNESS_START")
        (self.host.p(S.ANCHOR_DIR) / "chain/00000002.json").write_bytes(b"{}")
        verified = self.op.verify(self.repo, self.work, "WITNESS")
        self.assertEqual(verified["result"], "CI2_WITNESS_STOP")
        self.assertIn("ANCHOR_STATE_CHANGED", verified["reasons"])
        self.stop("WITNESS_NOT_VERIFIED", self.op.render, self.repo, self.work, "ACCEPT_WITNESS")

    def test_retire_refuses_before_consuming_its_go_while_old_is_in_use(self):
        self.to("SIGNER_START")
        self.accept("SIGNER")
        self.op.status(self.repo, self.work, "F6")
        go = self.go("RETIRE")
        stray = self.root / "proc/999"
        stray.mkdir()
        (stray / "cwd").symlink_to(f"{I.RELEASES}/{OLD}")
        self.stop("OLD_RELEASE_IN_USE:999", self.op._step, self.repo, self.work, "RETIRE", go)
        self.assertFalse((self.work / OP.M6.ATTEMPT_DIR / "ci2-retire.json").exists())
        self.assertNotIn("ci2-retire-old", self.dev.mutations)

    def test_an_unexpected_incarnation_refuses_the_preflight(self):
        self.host.signer_running(("7" * 32, "77"), OLD)
        self.assertEqual(self.op.preflight(self.repo, self.work)["result"], "CI2_PREFLIGHT_STOP")
        self.stop("LATEST_PREFLIGHT_NOT_EXACT", self.op.render, self.repo, self.work, "STAGE")
        self.assertEqual(self.dev.mutations, [])

    def test_steps_never_run_out_of_order_or_twice(self):
        self.assertEqual(self.op.preflight(self.repo, self.work)["result"], "CI2_PREFLIGHT_EXACT")
        self.op.status(self.repo, self.work, "F0")
        for step in OP.ORDER[1:]:
            with self.subTest(step):
                self.stop("EARLIER_STEP_NOT_REACHED", self.op.render, self.repo, self.work, step)
        go = self.go("STAGE")
        self.op._step(self.repo, self.work, "STAGE", go)
        self.stop("ATTEMPT_ALREADY_CONSUMED:ci2-stage", self.op._step, self.repo, self.work, "STAGE", go)
        self.assertEqual(self.dev.mutations, ["ci2-stage"])

    def test_a_mutation_failure_is_a_stop_with_no_retry(self):
        self.to("SELECT")
        self.op.status(self.repo, self.work, "F4")
        go = self.go("WITNESS_START")
        self.dev.invoke = lambda command: (self.dev.mutations.append(command), done(1))[1]   # the start fails
        record = self.op._step(self.repo, self.work, "WITNESS_START", go)
        self.assertEqual(record["result"], "CI2_WITNESS_START_STOP")
        self.assertIn("no retry", record["next"])
        self.assertEqual(self.dev.mutations.count(OP.WITNESS_START_COMMAND), 1)
        self.stop("STEP_NOT_REACHED:WITNESS_START", self.op.render, self.repo, self.work, "SIGNER_START")

    def test_a_crashed_post_read_counts_only_after_one_clean_independent_recheck(self):
        self.to("SELECT")
        self.op.status(self.repo, self.work, "F4")
        go = self.go("WITNESS_START")
        plink, state = self.dev.plink, {"n": 0}

        def crash_once(command, payload):
            result = plink(command, payload)
            if "ci2-status" in command and OP.WITNESS_START_COMMAND in self.dev.mutations and state["n"] == 0:
                state["n"] = 1
                return done(OP.CLIENT_EXIT_CRASH, out=result.stdout)
            return result

        self.dev.plink = crash_once
        record = self.op._step(self.repo, self.work, "WITNESS_START", go)
        self.assertEqual((record["result"], record["postPhase"]), ("CI2_WITNESS_START_REACHED_F5_WITNESS_RUNNING", S.F5))
        self.assertTrue(record["postRecheck"].endswith("WITNESS_START_POST_RECHECK"))
        self.assertEqual(self.dev.mutations.count(OP.WITNESS_START_COMMAND), 1)


    # ---- recovery R1: the container restarted after the witness start (2026-12-08) ----

    @staticmethod
    def tree(directory: Path) -> dict[str, str]:
        return {p.relative_to(directory).as_posix(): sha(p.read_bytes()) for p in directory.rglob("*") if p.is_file()}

    def restart_after_the_witness_start(self) -> Path:
        """Window A reached F5, then a host upgrade restarted the container: both units stopped and not run since the
        boot, every foreign unit in its state with a new incarnation. Returns a new record directory (not created)."""
        self.to("WITNESS_START")
        self.assertEqual(self.op.verify(self.repo, self.work, "WITNESS")["result"], "CI2_WITNESS_VERIFIED")
        self.host.stopped()
        for i, facts in enumerate(self.host.foreign.values(), 1):
            facts.update(InvocationID=f"{i + 9:x}" * 32, MainPID=str(9000 + i))
        self.assertEqual(self.op.status(self.repo, self.work, "F4")["phase"], S.F4)
        self.assertEqual(self.op.verify(self.repo, self.work, "WITNESS")["result"], "CI2_WITNESS_STOP")
        return Path(tempfile.mkdtemp(dir=self.out)) / "r1"

    def test_recovery_r1_rebaselines_once_and_finishes_in_the_new_directory(self):
        new = self.restart_after_the_witness_start()
        old, untouched = self.work, self.tree(self.work)
        record = self.op.rebaseline(self.repo, self.work, new)
        self.assertEqual(record["result"], "CI2_REBASELINE_EXACT", record["reasons"])
        self.assertEqual(record["rebaselineOf"]["foreignUnits"], H.FOREIGN)
        self.assertNotEqual(record["foreignUnits"], H.FOREIGN)
        self.assertEqual(record["rebaselineOf"]["preflightSha256"], self.op._preflight(self.work)[1])
        carried = record["rebaselineOf"]["carried"]
        self.assertEqual(sorted(rel for rel in carried if rel.startswith("attempts/")),
                         ["attempts/ci2-select.json", "attempts/ci2-stage.json"])
        self.assertEqual(sorted({rel.split("/")[1] for rel in carried if rel.startswith("steps/")}),
                         ["01-STAGE", "02-SELECT"])
        self.assertFalse(any("WITNESS_START" in rel or rel.startswith("verify/") for rel in carried))
        for rel, digest in carried.items():
            self.assertEqual(sha((self.work / rel).read_bytes()), digest, rel)
        self.assertEqual(self.op._preflight(new)[1], record["preflightSha256"])
        self.stop("WORKDIR_NOT_EMPTY", self.op.rebaseline, self.repo, self.work, new)
        self.work = new                                       # the transition continues in the new directory only
        self.assertIn(record["preflightSha256"], self.op.render(self.repo, self.work, "WITNESS_START")["text"])
        for step in OP.ORDER[2:]:
            if step == "SIGNER_START":
                self.accept("WITNESS")
            if step == "RETIRE":
                self.accept("SIGNER")
            self.assertTrue(self.run_step(step)["result"].startswith(f"CI2_{step}_REACHED"), step)
        self.assertEqual(self.dev.mutations, ["ci2-stage", "ci2-select", OP.WITNESS_START_COMMAND,
                                              OP.WITNESS_START_COMMAND, OP.SIGNER_START_COMMAND, "ci2-retire-old"])
        self.assertEqual(self.tree(old), untouched)                         # the old record directory, as it was

    def test_rebaseline_refuses_outside_its_one_case(self):
        self.to("STAGE")
        target = Path(tempfile.mkdtemp(dir=self.out)) / "r1"
        self.stop("WORKDIR_IS_THE_OLD_WORKDIR", self.op.rebaseline, self.repo, self.work, self.work)
        self.stop("EARLIER_STEP_NOT_REACHED:SELECT", self.op.rebaseline, self.repo, self.work, target)
        self.check_both()
        self.run_step("SELECT")
        self.run_step("WITNESS_START")
        self.accept("WITNESS")
        self.stop("OLD_WORKDIR_PAST_THE_WITNESS", self.op.rebaseline, self.repo, self.work, target)
        target.mkdir()
        (target / "x").write_bytes(b"")
        self.stop("WORKDIR_NOT_EMPTY", self.op.rebaseline, self.repo, self.work, target)
        self.assertEqual(self.dev.mutations, ["ci2-stage", "ci2-select", OP.WITNESS_START_COMMAND])

    def rebaseline_stops(self, change, reason: str) -> None:
        new = self.restart_after_the_witness_start()
        change()
        record = self.op.rebaseline(self.repo, self.work, new)
        self.assertEqual(record["result"], "CI2_REBASELINE_STOP")
        self.assertIn(reason, record["reasons"])
        self.stop("LATEST_PREFLIGHT_NOT_EXACT", self.op.render, self.repo, new, "WITNESS_START")
        self.assertEqual(self.dev.mutations, ["ci2-stage", "ci2-select", OP.WITNESS_START_COMMAND])

    def test_rebaseline_stops_on_a_unit_that_ran_since_the_boot(self):
        self.rebaseline_stops(lambda: self.host.running(NEW_WITNESS, NEW), "UNITS_RAN_SINCE_BOOT")

    def test_rebaseline_stops_on_a_changed_anchor(self):
        self.rebaseline_stops(lambda: (self.host.p(S.ANCHOR_DIR) / "chain/00000002.json").write_bytes(b"{}"),
                              "NOT_THE_PREFLIGHT:anchor")

    def test_rebaseline_stops_on_a_foreign_unit_in_another_state(self):
        unit = sorted(self.host.foreign)[0]
        self.rebaseline_stops(lambda: self.host.foreign[unit].update(ActiveState="inactive", SubState="dead"),
                              "FOREIGN_UNIT_STATE_CHANGED:" + unit)


class RouteTests(unittest.TestCase):
    """The route file and the argv: every binding checked before a launch; no infrastructure value in the repository."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, ignore_errors=True))
        self.client = self.dir / "ssh.exe"
        self.client.write_bytes(b"synthetic ssh client")
        self.identity = self.dir / "id_ed25519"
        self.identity.write_bytes(b"synthetic identity")
        self.blob = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes(range(32))
        self.known = self.dir / "known_hosts"
        self.known.write_text(f"192.0.2.7 ssh-ed25519 {base64.b64encode(self.blob).decode()}\n", encoding="ascii")
        self.write_route()

    def fingerprint(self) -> str:
        return "SHA256:" + base64.b64encode(hashlib.sha256(self.blob).digest()).decode().rstrip("=")

    def write_route(self, **changes) -> Path:
        route = {"client": str(self.client), "clientSha256": sha(self.client.read_bytes()), "identity": str(self.identity),
                 "knownHosts": str(self.known), "hostKeySha256": self.fingerprint(), "user": "operator",
                 "host": "192.0.2.7", **changes}
        self.route_file = self.dir / "route.json"
        self.route_file.write_text(json.dumps(route), encoding="utf-8")
        return self.route_file

    def operator(self, run=None) -> OP.Operator:
        return OP.Operator(run=run) if run else OP.Operator()

    def stop(self, reason: str, call, *args):
        with self.assertRaises(OP.Stop) as caught:
            call(*args)
        self.assertIn(reason, str(caught.exception))

    def test_the_route_needs_its_file_and_every_pin(self):
        with mock.patch.dict(os.environ, {OP.ROUTE_ENV: ""}):
            self.stop("ROUTE_UNSET", self.operator().route)
        with mock.patch.dict(os.environ, {OP.ROUTE_ENV: str(self.route_file)}):
            self.assertEqual(self.operator().route()["sha256"], sha(self.route_file.read_bytes()))
            cases = (({"clientSha256": "0" * 64}, "ROUTE_CLIENT_PIN_MISMATCH"),
                     ({"hostKeySha256": "SHA256:" + "A" * 43}, "ROUTE_HOST_KEY_PIN_MISMATCH"),
                     ({"host": "192.0.2.8"}, "ROUTE_KNOWN_HOSTS_NOT_ONE_KEY"),
                     ({"identity": str(self.dir / "absent")}, "ROUTE_IDENTITY_MISSING"),
                     ({"extra": "x"}, "ROUTE_INVALID"),
                     ({"user": ""}, "ROUTE_INVALID"))
            for changes, reason in cases:
                with self.subTest(reason=reason, changes=changes):
                    self.write_route(**changes)
                    self.stop(reason, self.operator().route)
            self.write_route()
            line = self.known.read_text(encoding="ascii")
            for known, reason in ((line + line, "ROUTE_KNOWN_HOSTS_NOT_ONE_KEY"),
                                  (line.replace("ssh-ed25519", "ssh-rsa"), "ROUTE_KNOWN_HOSTS_NOT_ONE_KEY"),
                                  ("192.0.2.7 ssh-ed25519 !!\n", "ROUTE_UNAVAILABLE")):
                with self.subTest(reason=reason, known=known[:40]):
                    self.known.write_text(known, encoding="ascii")
                    self.stop(reason, self.operator().route)

    def test_the_argv_is_the_pinned_login_then_the_container(self):
        command = "B=$(cat); printf %s \"$B\" | sha256sum | grep -qx 'x' || exit 96; echo 'it''s'"
        with mock.patch.dict(os.environ, {OP.ROUTE_ENV: str(self.route_file)}):
            argv = self.operator().route_argv(command)
        self.assertEqual(argv[:4], [str(self.client), "-T", "-i", str(self.identity)])
        options = [argv[i + 1] for i, item in enumerate(argv[:-2]) if item == "-o"]
        self.assertEqual(options, [*OP.SSH_OPTIONS, f"UserKnownHostsFile={self.known}",
                                   f"GlobalKnownHostsFile={self.known}"])
        self.assertIn("StrictHostKeyChecking=yes", options)
        self.assertIn("HostKeyAlgorithms=ssh-ed25519", options)
        self.assertEqual(argv[-2], "operator@192.0.2.7")
        remote = shlex.split(argv[-1])
        self.assertEqual(remote[:-1], ["sudo", "-n", "/usr/bin/systemd-run", "-M", CONTAINER, "--pipe", "--quiet",
                                       "--wait", "/bin/bash", "-c"])
        self.assertEqual(remote[-1], f'test "$(hostname)" = {CONTAINER} && test "$(cat /etc/machine-id)" = {MACHINE} '
                                     f"|| exit 97; {command}")

    def test_both_remote_paths_take_the_route_and_a_clean_exit_with_stderr_is_not_success(self):
        seen = []

        def run(argv, **kwargs):
            seen.append((list(argv), kwargs.get("input")))
            return subprocess.CompletedProcess(argv, 0, b"out", b"warning" if kwargs.get("input") else b"")

        with mock.patch.dict(os.environ, {OP.ROUTE_ENV: str(self.route_file)}):
            operator = self.operator(run)
            self.assertEqual(operator.ssh("true").returncode, 0)
            result = operator.plink_stdin("cat", b"payload")
        self.assertEqual(result.returncode, OP.M9.TRANSPORT_STDERR_EXIT)
        self.assertEqual([argv[0] for argv, _ in seen], [str(self.client)] * 2)
        self.assertEqual([data for _, data in seen], [None, b"payload"])
        self.assertTrue(all(argv[-1].startswith("sudo -n /usr/bin/systemd-run -M lilith-dev ") for argv, _ in seen))


class TransformTests(unittest.TestCase):
    def test_the_ci2_tools_are_the_p3_tools_moved_by_exactly_the_transform(self):
        values = {"contract": sha((TOOLS / "ci2_signer_upgrade.py").read_bytes()),
                  "stages": sha((TOOLS / "ci2_release_stages.py").read_bytes())}
        for name, blocks in (("release_stages", X.STAGES_BLOCKS), ("operator", X.OPERATOR_BLOCKS)):
            with self.subTest(name):
                p3 = (TOOLS / f"owner_prod_{name}.py").read_text(encoding="utf-8")
                ci2 = (TOOLS / f"ci2_{name}.py").read_text(encoding="utf-8")
                self.assertEqual(X.body(ci2), X.transform(X.body(p3), blocks, **values))

    def test_the_p3_tools_are_byte_unchanged(self):
        self.assertEqual(sha((TOOLS / "owner_prod_release_stages.py").read_bytes()),
                         "955751eb119c8ed4af7fc5f1347e3f5ae181f369a2a976d87b18a475942cc6e8")
        self.assertEqual(sha((TOOLS / "owner_prod_signer_upgrade.py").read_bytes()),
                         "f79a2cb86550203c8b180a922881937bd82645ddab8362fff1ed013a7f8a682b")
        self.assertEqual(OP.TOOL_PINS[OP.P3_CONTRACT], "f79a2cb86550203c8b180a922881937bd82645ddab8362fff1ed013a7f8a682b")


class ContractTests(unittest.TestCase):
    def test_new_is_the_attested_merge_build_and_ready(self):
        self.assertEqual(NEW, "0e37418856de56e75b95c4b701565a700c438fb7")
        self.assertEqual(CI2.NEW_MANIFEST_SHA256, "bb36e4da5fc6cb8dce0d524932fac4f5e0f99efbdf3b1030f774e7b5273ab669")
        self.assertEqual(CI2.NEW_RELEASE_ATTESTATION["archiveSha256"],
                         "2646eda8f6994e330320b5ea3c62f9881bc3811c1147c6fe0206ef1c0cc681a2")
        self.assertEqual((OLD, CI2.OLD_MANIFEST_SHA256), (P3.NEW_RELEASE, P3.NEW_MANIFEST_SHA256))
        self.assertTrue(CI2.ready_to_transition())
        self.assertEqual(CI2.NEW_RELEASE_ATTESTATION["recoveryWitnessReleaseDigest"],
                         P3.NEW_RELEASE_ATTESTATION["recoveryWitnessReleaseDigest"])     # the witness is unchanged

    def test_the_delta_is_the_git_bytes_of_88a1168_against_0e37418(self):
        import release_file_set as RFS

        merged = subprocess.run(["git", "-C", str(ROOT), "merge-base", "--is-ancestor", NEW, "HEAD"])
        if merged.returncode == 128:
            self.skipTest("shallow clone without the merge commit")
        self.assertEqual(merged.returncode, 0)
        source_of = {target: source for source, target in RFS.RUNTIME_SOURCE_MAP.items()}

        def at(commit: str, member: str) -> bytes | None:
            shown = subprocess.run(["git", "-C", str(ROOT), "show", f"{commit}:{source_of[member]}"],
                                   capture_output=True)
            return shown.stdout if shown.returncode == 0 else None

        self.assertEqual(set(CI2.PAYLOAD_DELTA), {"lilith_authority_dev/protocol.py", "lilith_authority_root/cli.py"})
        for member, (before, after) in CI2.PAYLOAD_DELTA.items():
            self.assertEqual(sha(at(OLD, member)), before, member)
            self.assertEqual(sha(at(NEW, member)), after, member)
        for member in RFS.runtime_payloads(ROOT):
            if member in CI2.PAYLOAD_DELTA or member not in source_of:
                continue
            self.assertEqual(at(OLD, member), at(NEW, member), member)
        self.assertEqual(CI2.WITNESS_MEMBERS, frozenset())
        self.assertEqual(CI2.PAYLOAD_ADDED, {})

    def test_check_payload_refuses_any_other_difference(self):
        installed = {m: b for m, (b, _a) in CI2.PAYLOAD_DELTA.items()}
        with self.assertRaises(CI2.Refused):
            CI2.new_payload_pins({**installed, next(iter(installed)): "0" * 64})
        with self.assertRaises(CI2.Refused):
            CI2.check_payload({}, installed)


class PinTests(unittest.TestCase):
    def test_no_adjudicated_step_and_the_one_known_client_crash_rule(self):
        self.assertEqual(OP.ADJUDICATED_STEPS, {})
        self.assertEqual(OP.CLIENT_EXIT_CRASH, 3221225477)

    def test_the_stopped_baseline_and_the_container_are_the_owner_decided_ones(self):
        self.assertEqual((S.ENDING_SIGNER_INCARNATION, S.ENDING_WITNESS_INCARNATION), (("", "0"), ("", "0")))
        self.assertEqual(S.DEV_CONTAINER, ("lilith-dev", "f37c52d936fd4290a47642469275d4ef"))
        self.assertEqual(S.PHASES, ("F0_OLD_STOPPED", "F1_NEW_STAGED", "F4_NEW_SELECTED", "F5_WITNESS_RUNNING",
                                    "F6_SIGNER_RUNNING", "F7_OLD_RETIRED"))
        self.assertEqual(OP.ORDER, ["STAGE", "SELECT", "WITNESS_START", "SIGNER_START", "RETIRE"])
        self.assertEqual(OP.BY_STEP["SELECT"][1], S.F1)
        record = " ".join((ROOT / "docs/architecture/cognitive-integrity-ci2-dev-transition.md").read_text(
            encoding="utf-8").split())
        for value in (*CI2.NEW_RELEASE_ATTESTATION.values(), NEW, CI2.NEW_MANIFEST_SHA256, OLD, *S.DEV_CONTAINER):
            self.assertIn(str(value), record)
        for member, (before, after) in CI2.PAYLOAD_DELTA.items():
            self.assertIn(before, record)
            self.assertIn(after, record)

    def test_the_route_commands_have_no_stop_and_no_sudo(self):
        self.assertFalse(hasattr(OP, "SIGNER_STOP_COMMAND") or hasattr(OP, "WITNESS_STOP_COMMAND"))
        self.assertEqual(OP.WITNESS_START_COMMAND, "/usr/bin/systemctl start lilith-recovery-witness.service")
        self.assertEqual(OP.SIGNER_START_COMMAND, "/usr/bin/systemctl start lilith-authority-dev.service")
        self.assertEqual("sudo -n " + OP.SIGNER_START_COMMAND, OP.E22OP.SIGNER_START_COMMAND)
        self.assertEqual("sudo -n " + OP.WITNESS_START_COMMAND, OP.E22OP.WITNESS_START_COMMAND)
        command, _ = FakeOperator().bundled(ROOT, OP.STAGES_BUNDLE, f"ci2-status {OLD} {NEW}")
        self.assertNotIn("sudo", command)
        self.assertEqual(OP.TRANSFER_DIR, "/root/lilith-ci2-transfer")

    def test_layout_v3_binding_equals_the_v3_installer(self):
        import install_authority_dev_v3 as V3

        with S.layout_v3():
            self.assertEqual(I.EXPECTED_PATHS, V3.EXPECTED_PATHS)
        self.assertEqual(frozenset(CI2.LAYOUT_ADDED), V3.ADDED_RUNTIME_PATHS)

    def test_operator_pins_and_bundle(self):
        for path, pin in OP.TOOL_PINS.items():
            self.assertEqual(sha((ROOT / path).read_bytes()), pin, path)
        for path, pin in OP.E23OP.ALL_PINS.items():
            self.assertEqual(OP.ALL_PINS[path], pin, path)
        self.assertEqual(OP.STAGES_BUNDLE[:-5], OP.E23OP.STAGES_BUNDLE)
        self.assertEqual([Path(p).stem for p in OP.STAGES_BUNDLE[-5:]],
                         ["fm1_signer_upgrade", "fm2_signer_upgrade", "owner_prod_signer_upgrade", "ci2_signer_upgrade",
                          "ci2_release_stages"])

    def test_bundled_modules_never_touch_sys_path(self):
        for name in ("ci2_release_stages", "ci2_signer_upgrade"):
            source = (TOOLS / f"{name}.py").read_text(encoding="utf-8")
            module = types.ModuleType(name)
            module.__file__ = f"<mb6-bundle:{name}>"
            before = list(sys.path)
            with mock.patch.dict(sys.modules, {"fm2_signer_upgrade": FM2, "owner_prod_signer_upgrade": P3}):
                exec(compile(source, module.__file__, "exec"), module.__dict__)  # noqa: S102 - the reviewed source
            self.assertEqual(sys.path, before, name)

    def test_the_ci2_tools_never_start_stop_reload_read_a_credential_or_name_prod(self):
        source = (TOOLS / "ci2_release_stages.py").read_text(encoding="utf-8")
        for needle in ("\"start\"", "\"stop\"", "\"restart\"", "\"enable\"", "daemon-reload", "systemd-tmpfiles",
                       "systemd-creds", "subprocess", "open("):
            self.assertNotIn(needle, source, needle)
        self.assertEqual(source.count("read_bytes()"), 1)
        for name in ("ci2_release_stages.py", "ci2_operator.py", "ci2_signer_upgrade.py"):
            text = X.body((TOOLS / name).read_text(encoding="utf-8"))       # the code (docstrings may say "no PROD")
            for needle in ("deployment.json", "lilith-01", "prod.", "LILITH_ENV"):
                self.assertNotIn(needle, text, (name, needle))
            whole = (TOOLS / name).read_text(encoding="utf-8")              # no route value: no address, no login
            self.assertIsNone(re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b|[\w.-]+@[\w.-]+\.\w+", whole), name)


if __name__ == "__main__":
    unittest.main()
