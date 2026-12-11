"""CI2-PROD (F0 … F7, rollback R2 … R0): `ci2prod_release_stages` and `ci2prod_operator` on a synthetic production root.

Record: docs/architecture/cognitive-integrity-ci2-prod-transition.md. TEST-ONLY. The host is the E-23 synthetic root
(`test_trackb_e23_release_stages.E23Host`) in the production shape, with SYNTHETIC identities throughout: a synthetic
hostname and machine id, synthetic OWNER_PROD profile bytes (`deployment.json` and the unit drop-ins), synthetic
running signer and witness incarnations, synthetic OLD bytecode, the needrestart drop-in absent, and a real SQLite
authority ledger with append-only triggers. 88a1168 is installed; NEW is the 0e37418 payload in archive layout v3.
The operator's transport seams deliver every BOOT bundle to the REAL stage tool and every reviewed unit command to the
fake units; failure seams make a stop, a start or a stage fail, or interrupt a step after its effect. Nothing contacts
a host, runs systemctl, opens a socket or touches a credential. `TransformTests` prove the CI2-PROD tools are the P3
tools moved by exactly `ci2prod_transform`; `PinTests` bind the production pins to the record.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
TOOLS = ROOT / "services/owner-memory-control/tools"
for _p in (TOOLS, HERE, ROOT / "services/authority-dev/ceremony", ROOT / "services/authority-dev"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import test_ci2_transition as CT  # noqa: E402  (the 0e37418 payload builder)
import test_owner_prod_p3_transition as PT  # noqa: E402  (the 88a1168 payload builder)
import test_personal_memory_fm2_transition as FT  # noqa: E402  (fakes)
import test_trackb_e23_release_stages as H  # noqa: E402  (the E-23 fake-systemd host and fixtures)
from test_trackb_e23_release_stages import E23, I, T19  # noqa: E402

import ci2_signer_upgrade as CI2  # noqa: E402
import ci2prod_operator as OP  # noqa: E402
import ci2prod_release_stages as S  # noqa: E402
import ci2prod_transform as X  # noqa: E402
import fm2_signer_upgrade as FM2  # noqa: E402
import owner_prod_signer_upgrade as P3  # noqa: E402

OLD, NEW = CI2.OLD_RELEASE, CI2.NEW_RELEASE
HOSTNAME, MACHINE = "prod-synthetic", "0123456789abcdef0123456789abcdef"
ENDING_SIGNER, ENDING_WITNESS = ("1" * 32, "1001"), ("2" * 32, "1002")
NEW_SIGNER, NEW_WITNESS = ("5" * 32, "4242"), ("6" * 32, "4343")
RB_SIGNER, RB_WITNESS = ("7" * 32, "4545"), ("8" * 32, "4646")
ROUTE_SHA = "e" * 64
PROFILE_FILES = {
    S.DEPLOYMENT: b'{"environment":"prod","profile":"OWNER_PROD","schemaVersion":1}',
    S.SIGNER_DROPINS + "/50-owner-prod.conf": b"[Service]\nEnvironment=LILITH_ENV=prod\n# synthetic\n",
    S.SIGNER_DROPINS + "/60-after-witness.conf": b"[Unit]\nAfter=lilith-recovery-witness.service\n# synthetic\n",
    S.WITNESS_DROPINS + "/50-owner-prod.conf": b"[Service]\nEnvironment=LILITH_ENV=prod\n# synthetic\n",
}
BYTECODE = {relative: b"synthetic bytecode " + relative.encode() for relative in S.OLD_BYTECODE}
# systemd-id128 machine-id --app-specific=<HOST_APP_ID> on a host whose /etc/machine-id is MACHINE (systemd 255).
SYSTEMD_VECTOR = "37a6c0790faf4e669282f5c7ef41c974"
# The stateful tables carry the columns of lilith_authority_dev/ledger.py (bound by PinTests); triggers are left out
# so a test can play a writer that breaks them.
LEDGER_SQL = """
CREATE TABLE authority_meta_v1 (singleton INTEGER PRIMARY KEY, environment TEXT NOT NULL) STRICT;
CREATE TABLE authority_journal_v1 (seq INTEGER PRIMARY KEY, op TEXT NOT NULL, payload BLOB NOT NULL) STRICT;
CREATE TRIGGER authority_journal_v1_append_only_update BEFORE UPDATE ON authority_journal_v1
  BEGIN SELECT RAISE(ABORT, 'JOURNAL_APPEND_ONLY'); END;
CREATE TRIGGER authority_journal_v1_append_only_delete BEFORE DELETE ON authority_journal_v1
  BEGIN SELECT RAISE(ABORT, 'JOURNAL_APPEND_ONLY'); END;
CREATE TABLE authority_challenge_v2 (challenge_id TEXT PRIMARY KEY, ledger_epoch TEXT NOT NULL, state TEXT NOT NULL,
  evidence_id TEXT) STRICT;
CREATE TABLE authority_evidence_use_v1 (evidence_id TEXT PRIMARY KEY, evidence_digest TEXT NOT NULL,
  recovery_epoch BLOB NOT NULL, proposal_ref_id TEXT NOT NULL, state TEXT NOT NULL, admission_id TEXT,
  revision_id TEXT, reconciliation_outcome TEXT) STRICT;
"""
sha, done = FT.sha, FT.done


def make_ledger(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA journal_mode=WAL")                       # as production; at rest after close
    connection.executescript(LEDGER_SQL)
    connection.execute("INSERT INTO authority_meta_v1 VALUES (1, 'prod')")
    for seq, op in ((1, "GENESIS"), (2, "PREPARE"), (3, "CONSUME")):
        connection.execute("INSERT INTO authority_journal_v1 VALUES (?, ?, ?)", (seq, op, f"signed {seq}".encode()))
    connection.execute("INSERT INTO authority_challenge_v2 VALUES ('c1', 'e1', 'PREPARED', NULL)")
    connection.execute("INSERT INTO authority_challenge_v2 VALUES ('c0', 'e1', 'CONSUMED', 'v0')")
    connection.execute("INSERT INTO authority_evidence_use_v1 VALUES ('v0', ?, x'0e', 'p0', 'CONSUMED', 'a0', 'r0', NULL)",
                       ("d" * 64,))
    connection.execute("INSERT INTO authority_evidence_use_v1 VALUES ('v1', ?, x'0e', 'p1', 'RESERVED', NULL, NULL, "
                       "NULL)", ("c" * 64,))
    connection.commit()
    connection.close()


def ledger_sql(path: Path, *statements: str) -> None:
    connection = sqlite3.connect(path)
    for statement in statements:
        connection.execute(statement)
    connection.commit()
    connection.close()


class ProdHost(H.E23Host):
    """The synthetic production root at F0: 88a1168 selected with the installed witness unit files, K-WIT and K-PAN,
    the anchor v1 chain, the synthetic OWNER_PROD profile, OLD's synthetic bytecode, no needrestart drop-in, a real
    authority ledger, and the synthetic ending signer and witness running from OLD."""

    def __init__(self, root: Path, old_payloads: dict[str, bytes]):  # noqa: D107
        with mock.patch.object(H, "OLD", OLD):
            super().__init__(root, old_payloads)
        self.keygen()
        anchor = self.p(S.ANCHOR_DIR)
        (anchor / "chain").mkdir(parents=True)
        os.chmod(anchor, 0o700)
        (anchor / "anchor.lock").write_bytes(b"")
        (anchor / "chain/00000001.json").write_bytes(FT.ANCHOR_V1)
        self.foreign = {unit: {"ActiveState": "active", "SubState": "running", "MainPID": str(8000 + i),
                               "InvocationID": f"{i:x}" * 32, "NRestarts": "0"}
                        for i, unit in enumerate(S.FOREIGN_UNITS, 1)}
        (root / "etc/machine-id").write_text(MACHINE + "\n", encoding="ascii")
        for path, data in PROFILE_FILES.items():
            self.write(path, data)
        for name in ("owner", "registry", "trust"):
            self.p(f"{I.AUTHORITY_CONFIG}/{name}").mkdir(parents=True, exist_ok=True)
        if os.path.lexists(self.p(I.NEEDRESTART)):
            self.p(I.NEEDRESTART).unlink()
        for relative, data in BYTECODE.items():
            self.write(f"{I.RELEASES}/{OLD}/{relative}", data)
        make_ledger(self.p(I.AUTHORITY_LEDGER))
        self.signer_stopped()
        self.stopped()
        self.running(ENDING_WITNESS, OLD)
        self.signer_running(ENDING_SIGNER, OLD)

    def system(self, **overrides) -> I.System:
        return super().system(**{"hostname": lambda: HOSTNAME, **overrides})

    def signer_running(self, identity, release, restarts="0") -> None:
        """The fake signer, holding the one credential the installed signer unit loads (K-ACT)."""
        super().signer_running(identity, release, restarts)
        credentials = self.p(S.SIGNER_RUNTIME_CREDENTIALS)
        (credentials / "authority-signing-key").rename(credentials / "owner-actor-signing-key")

    def failed(self, kind: str) -> None:
        """A unit whose start failed: no main process, its sockets down, ActiveState failed."""
        if kind == "witness":
            self.stopped()
            self.units[S.WITNESS_SERVICE].update(ActiveState="failed", SubState="failed", InvocationID="9" * 32)
        else:
            self.signer_stopped()
            self.units[S.SIGNER_SERVICE].update(ActiveState="failed", SubState="failed", InvocationID="9" * 32)

    def status(self, system: I.System, stage: str, release: str) -> dict:
        """The installer seam, with the two production facts the real installer V1 reports on this host."""
        report = super().status(system, stage, release)
        failures = list(report["failures"])
        if not os.path.lexists(self.p(I.NEEDRESTART)):
            failures.append("NEEDRESTART_CONTROL_CHANGED")
        if sorted(os.listdir(self.p(I.AUTHORITY_CONFIG))) != ["owner", "registry", "trust"]:
            failures.append("LISTING:" + I.AUTHORITY_CONFIG)
        return dict(report, failures=failures, result="PASS" if not failures else "FAIL")


def ledger_rows(host: ProdHost) -> dict:
    return S.ledger_facts(host.system())


class Base(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        house = stack.enter_context(T19.stand_in_wheels())
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.out = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        # Synthetic identities: the production pins are bound to the record by PinTests, never used against a host.
        for name, value in (("PROD_HOST", (HOSTNAME, SYSTEMD_VECTOR)), ("ENDING_SIGNER_INCARNATION", ENDING_SIGNER),
                            ("ENDING_WITNESS_INCARNATION", ENDING_WITNESS),
                            ("PROFILE_PINS", {path: sha(data) for path, data in PROFILE_FILES.items()}),
                            ("OLD_BYTECODE", {path: sha(data) for path, data in BYTECODE.items()})):
            stack.enter_context(mock.patch.object(S, name, value))
        self.old_payloads = PT.build_new(ROOT, house)                    # the installed 88a1168 payload (layout v3)
        self.new_payloads = CT.build_new(ROOT, house)                    # the 0e37418 payload (layout v3)
        self.host = ProdHost(self.root, self.old_payloads)
        self.system = self.host.system()
        with S.layout_v3():
            self.archive, self.stamp, self.manifest = T19.archive_for(self.out, NEW, self.new_payloads)
        stack.enter_context(mock.patch.object(CI2, "NEW_MANIFEST_SHA256", self.manifest))
        stack.enter_context(mock.patch.object(S.I, "verify_archive", self.verify_v3))
        # The venv prerequisite is a host fact (the fake host's `python3 -m venv` is a seam): present unless a test
        # removes it.
        stack.enter_context(mock.patch.object(S, "venv_available", lambda: True))

    def verify_v3(self, archive, attestation, expected):
        assert set(CI2.LAYOUT_ADDED) | set(E23.PAYLOAD_ADDED) <= I.EXPECTED_PATHS, "stage must bind layout v3"
        return VERIFY(archive, attestation, expected)

    def bound(self, call, *args, **kwargs):
        """One form, as `ci2prod_release_stages.main` runs it: inside `prod_host`."""
        with S.prod_host(self.system):
            return call(*args, **kwargs)

    def status(self):
        return self.bound(S.ci2p_status, self.system, OLD, NEW, status=self.host.status)

    def stage(self, manifest=None, archive=None, stamp=None):
        return self.bound(S.stage_ci2p_stage, self.system, OLD, NEW, manifest or self.manifest,
                          archive or self.archive, stamp or self.stamp, status=self.host.status)

    def select(self):
        return self.bound(S.stage_ci2p_select, self.system, OLD, NEW, status=self.host.status)

    def retire(self, signer=NEW_SIGNER[0], witness=NEW_WITNESS[0]):
        return self.bound(S.stage_ci2p_retire_old, self.system, OLD, NEW, signer, witness, status=self.host.status)

    def unselect(self):
        return self.bound(S.stage_ci2p_unselect, self.system, OLD, NEW, status=self.host.status)

    def unstage(self):
        return self.bound(S.stage_ci2p_unstage, self.system, OLD, NEW, status=self.host.status)

    def refused(self, prefix, call, *args, **kwargs):
        with self.assertRaises(I.InstallError) as caught:
            call(*args, **kwargs)
        self.assertTrue(caught.exception.reason.startswith(prefix), caught.exception.reason)

    def private_state(self) -> dict[str, str]:
        """Every byte the transition must never write: custody, ledger, witness state, anchor chain, credentials,
        and the OWNER_PROD profile."""
        return {**self.host.snapshot(), **{path: sha(self.host.p(path).read_bytes()) for path in PROFILE_FILES}}


VERIFY = I.verify_archive


@unittest.skipUnless(T19.POSIX, "release trees need POSIX modes and symlinks")
class StageTests(Base):
    def walk(self, last: str) -> None:
        """Forward to `last` with the fake units (the operator's unit commands)."""
        steps = {S.F1: self.stage, S.F2: self.host.signer_stopped, S.F3: self.host.stopped, S.F4: self.select,
                 S.F5: lambda: self.host.running(NEW_WITNESS, NEW),
                 S.F6: lambda: self.host.signer_running(NEW_SIGNER, NEW)}
        for phase, step in steps.items():
            step()
            self.assertEqual(self.status()["phase"], phase)
            if phase == last:
                return

    def test_f0_is_the_production_shape(self):
        report = self.status()
        self.assertEqual((report["result"], report["phase"], report["rollbackPhase"]), ("PASS", S.F0, S.F0))
        self.assertEqual(report["residue"], [])
        self.assertTrue(report["profile"]["exact"])
        self.assertTrue(report["venvAvailable"])
        self.assertEqual(sorted(report["ledger"]), ["authority_challenge_v2", "authority_evidence_use_v1",
                                                    "authority_journal_v1", "authority_meta_v1"])
        self.assertEqual(report["signerCredentials"], ["owner-actor-signing-key"])
        self.assertIn("NEEDRESTART_CONTROL_CHANGED", report["installerStatus"]["failures"])
        self.assertIn("LISTING:" + I.AUTHORITY_CONFIG, report["installerStatus"]["failures"])
        self.assertEqual(sorted(report["foreignUnits"]), sorted(S.FOREIGN_UNITS))

    def test_the_full_ladder_writes_no_private_byte(self):
        before = self.private_state()
        self.walk(S.F6)
        self.assertEqual(self.retire()["phase"], S.F7)
        self.assertEqual(self.private_state(), before)

    def test_wrong_server_identity_is_refused_by_every_form(self):
        for overrides in ({"hostname": lambda: "vmi0000000"}, {}):
            with self.subTest(overrides=sorted(overrides)):
                system = self.host.system(**overrides)
                if not overrides:
                    (self.root / "etc/machine-id").write_text("f" * 32 + "\n", encoding="ascii")
                for form in (["ci2p-status", OLD, NEW], ["ci2p-select", OLD, NEW], ["ci2p-unselect", OLD, NEW],
                             ["ci2p-unstage", OLD, NEW], ["ci2p-stage", OLD, NEW, self.manifest, "a", "b"]):
                    err = mock.patch("sys.stderr", new_callable=lambda: __import__("io").StringIO())
                    with err as stream:
                        self.assertEqual(S.main(form, system), 2)
                    self.assertIn("REFUSED NOT_DEV_HOST", stream.getvalue())

    def test_wrong_production_profile_is_a_stop_in_every_phase(self):
        for change in ("deployment", "dropin", "extra"):
            with self.subTest(change):
                self.tearDown_host()
                if change == "deployment":
                    self.host.write(S.DEPLOYMENT, b'{"environment":"dev","profile":"DEV_SYNTHETIC","schemaVersion":1}')
                elif change == "dropin":
                    self.host.p(S.SIGNER_DROPINS + "/60-after-witness.conf").unlink()
                else:
                    self.host.write(S.WITNESS_DROPINS + "/99-local.conf", b"[Service]\n")
                report = self.status()
                self.assertEqual((report["phase"], report["rollbackPhase"]), (S.STOP_PROFILE, S.STOP_PROFILE))
                self.refused("CI2P_PRE_PHASE:" + S.STOP_PROFILE, self.stage)
                self.assertFalse(os.path.lexists(self.host.p(f"{I.RELEASES}/{NEW}")))

    def test_wrong_release_or_artifact_is_refused_before_any_write(self):
        before = sorted(os.listdir(self.host.p(I.RELEASES)))
        self.refused("CI2P_MANIFEST_PIN_INVALID", self.stage, manifest="0" * 64)
        tampered = self.out / "tampered.tar.gz"
        tampered.write_bytes(self.archive.read_bytes()[:-7] + b"tamper!")
        with self.assertRaises(I.InstallError):
            self.stage(archive=tampered)
        self.refused("CI2P_NEW_RELEASE_NOT_THE_PINNED_RELEASE", self.bound, S.ci2p_status, self.system, OLD, "1" * 40,
                     status=self.host.status)
        self.refused("CI2P_OLD_RELEASE_NOT_THE_INSTALLED_RELEASE", self.bound, S.ci2p_status, self.system, NEW, OLD,
                     status=self.host.status)
        self.assertEqual(sorted(os.listdir(self.host.p(I.RELEASES))), before)

    def test_old_bytecode_is_allowed_only_at_its_pins(self):
        relative = next(iter(BYTECODE))
        self.host.write(f"{I.RELEASES}/{OLD}/{relative}", b"other bytes")
        report = self.status()
        self.assertEqual(report["phase"], S.STOP_INCONSISTENT)
        self.assertIn("TREE_EXTRA_FILE:" + relative, ",".join(report["failures"]))

    def test_a_needrestart_dropin_or_another_config_name_is_never_allowed(self):
        self.host.write(I.NEEDRESTART, b"changed\n")
        self.assertNotIn("NEEDRESTART_CONTROL_CHANGED", S.prod_allowances(self.system))
        self.host.p(I.NEEDRESTART).unlink()
        self.host.write(I.AUTHORITY_CONFIG + "/other.json", b"{}")
        self.assertNotIn("LISTING:" + I.AUTHORITY_CONFIG, S.prod_allowances(self.system))
        self.assertEqual(self.status()["phase"], S.STOP_PROFILE)

    def test_a_missing_venv_refuses_the_stage_before_anything_is_written(self):
        with mock.patch.object(S, "venv_available", lambda: False):
            self.refused("CI2P_VENV_UNAVAILABLE", self.stage)
            self.assertFalse(self.status()["venvAvailable"])
        self.assertEqual(sorted(os.listdir(self.host.p(I.RELEASES))), [OLD])

    def test_a_failed_unit_counts_as_stopped_and_a_transitional_one_is_a_stop(self):
        self.walk(S.F4)
        self.host.failed("witness")
        report = self.status()
        self.assertEqual((report["witness"], report["phase"]), ("FAILED", S.F4))
        self.host.units[S.OWNER_SOCKET].update(ActiveState="active")
        report = self.status()
        self.assertEqual((report["witness"], report["phase"], report["rollbackPhase"]),
                         ("TRANSITIONAL", S.STOP_TRANSITIONAL, S.STOP_TRANSITIONAL))
        self.refused("CI2P_ROLLBACK_PRE_PHASE", self.unselect)

    def test_rollback_from_every_phase_returns_to_old_and_writes_no_private_byte(self):
        paths = {  # last forward phase -> the rollback, in order (unit commands are the operator's)
            S.F1: (self.unstage,),
            S.F2: (lambda: self.host.signer_running(RB_SIGNER, OLD), self.unstage),
            S.F3: (lambda: self.host.running(RB_WITNESS, OLD), lambda: self.host.signer_running(RB_SIGNER, OLD),
                   self.unstage),
            S.F4: (self.unselect, lambda: self.host.running(RB_WITNESS, OLD),
                   lambda: self.host.signer_running(RB_SIGNER, OLD), self.unstage),
            S.F5: (lambda: self.host.stopped(), self.unselect, lambda: self.host.running(RB_WITNESS, OLD),
                   lambda: self.host.signer_running(RB_SIGNER, OLD), self.unstage),
            S.F6: (lambda: self.host.signer_stopped(), lambda: self.host.stopped(), self.unselect,
                   lambda: self.host.running(RB_WITNESS, OLD), lambda: self.host.signer_running(RB_SIGNER, OLD),
                   self.unstage),
        }
        ends = {S.F1: S.F0, S.F2: S.R0W}
        for last, steps in paths.items():
            with self.subTest(last):
                self.tearDown_host()
                before = self.private_state()
                self.walk(last)
                for step in steps:
                    step()
                report = self.status()
                self.assertEqual(report["phase"], ends.get(last, S.R0))
                self.assertEqual((report["releaseEntries"], report["currentTarget"]), ([OLD], f"releases/{OLD}"))
                self.assertEqual(report["residue"], [])
                self.assertEqual(self.private_state(), before)

    def test_rollback_forms_refuse_outside_their_pre_phase(self):
        self.refused("CI2P_ROLLBACK_PRE_PHASE:" + S.F0, self.unstage)          # nothing to remove
        self.walk(S.F5)
        self.refused("CI2P_ROLLBACK_PRE_PHASE:" + S.F5, self.unselect)         # the NEW witness still runs
        self.refused("CI2P_ROLLBACK_PRE_PHASE:" + S.F5, self.unstage)
        self.host.stopped()
        self.refused("CI2P_ROLLBACK_PRE_PHASE:" + S.F4, self.unstage)          # current still -> NEW

    def test_unstage_refuses_while_a_process_uses_new(self):
        self.walk(S.F1)
        self.host._proc("7777", NEW)
        self.refused("CI2P_NEW_RELEASE_IN_USE:7777", self.unstage)

    def test_an_interrupted_stage_leaves_residue_that_only_unstage_clears(self):
        staging = self.host.p(f"{I.RELEASES}/.{NEW}.staging")
        (staging / "venv").mkdir(parents=True)
        report = self.status()
        self.assertEqual((report["phase"], report["rollbackPhase"]), (S.STOP_INCONSISTENT, S.F0))
        self.assertEqual(report["residue"], [f"STAGING_RESIDUE:.{NEW}.staging"])
        self.refused("CI2P_PRE_PHASE", self.stage)
        self.assertEqual(self.unstage()["phase"], S.F0)
        self.assertFalse(os.path.lexists(staging))

    def test_an_interrupted_select_leaves_a_temporary_that_unselect_clears(self):
        self.walk(S.F4)
        os.symlink(f"releases/{NEW}", self.host.p(S.S19.SELECTOR_TMP))
        report = self.status()
        self.assertEqual((report["phase"], report["rollbackPhase"]), (S.STOP_INCONSISTENT, S.F4))
        self.assertEqual(self.unselect()["phase"], S.F3)
        self.assertFalse(os.path.lexists(self.host.p(S.S19.SELECTOR_TMP)))

    def test_restarted_incarnations_are_never_an_f_phase(self):
        self.host.signer_running(("9" * 32, "9999"), OLD)
        self.assertEqual(self.status()["phase"], S.R0W)
        self.host.signer_running(ENDING_SIGNER, OLD, restarts="1")
        self.assertEqual(self.status()["phase"], S.STOP_RESTARTED)

    def tearDown_host(self) -> None:
        self.root = Path(tempfile.mkdtemp(dir=self.out))
        self.host = ProdHost(self.root, self.old_payloads)
        self.system = self.host.system()


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root, ignore_errors=True))
        self.path = self.root / I.AUTHORITY_LEDGER.lstrip("/")
        make_ledger(self.path)
        self.system = types.SimpleNamespace(path=lambda absolute: self.root / absolute.lstrip("/"))

    def facts(self):
        return S.ledger_facts(self.system)

    def test_new_records_and_forward_state_are_preserved_records(self):
        baseline = self.facts()
        ledger_sql(self.path, "INSERT INTO authority_journal_v1 VALUES (4, 'ISSUE', x'01')",
                   "UPDATE authority_challenge_v2 SET state = 'CONSUMED' WHERE challenge_id = 'c1'")
        self.assertEqual(S.ledger_preserved(baseline, self.facts()), [])

    def test_a_changed_or_lost_record_is_never_preserved(self):
        baseline = self.facts()
        ledger_sql(self.path, "DROP TRIGGER authority_journal_v1_append_only_update",
                   "UPDATE authority_journal_v1 SET payload = x'00' WHERE seq = 2",
                   "DELETE FROM authority_challenge_v2")
        found = S.ledger_preserved(baseline, self.facts())
        self.assertEqual(len(found), 1)
        self.assertIn("authority_journal_v1:2", found[0])
        self.assertIn("authority_challenge_v2:'c1'", found[0])
        self.assertEqual(S.ledger_preserved(baseline, None), ["LEDGER_UNREADABLE"])
        self.assertEqual(S.ledger_preserved(None, baseline), ["LEDGER_UNREADABLE"])

    def files(self):
        return {p.name: sha(p.read_bytes()) for p in sorted(self.path.parent.iterdir())}

    def test_an_at_rest_snapshot_adds_removes_and_changes_no_ledger_file(self):
        before = self.files()
        self.assertEqual(sorted(before), [self.path.name])                  # at rest: the database alone
        facts = self.facts()
        self.assertEqual(sorted(facts["authority_journal_v1"]), ["1", "2", "3"])
        self.assertEqual(self.files(), before)

    def test_a_live_wal_snapshot_is_one_commit_read_through_sqlite_and_changes_no_ledger_file(self):
        writer = sqlite3.connect(self.path)
        self.addCleanup(writer.close)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO authority_journal_v1 VALUES (4, 'ISSUE', x'02')")
        writer.commit()                                                   # the record lives only in the WAL
        before = {name: digest for name, digest in self.files().items() if not name.endswith("-shm")}
        names = sorted(self.files())
        facts = self.facts()
        self.assertIn("4", facts["authority_journal_v1"])
        self.assertEqual({name: d for name, d in self.files().items() if not name.endswith("-shm")}, before)
        self.assertEqual(sorted(self.files()), names)                     # SHM: SQLite's reader locking only

    def test_a_write_checkpoint_or_wal_between_the_at_rest_reads_is_unreadable(self):
        held = []

        def writes(*statements, keep_open=False):
            def interfere():
                writer = sqlite3.connect(self.path)
                for statement in statements:
                    writer.execute(statement)
                writer.commit()
                if keep_open:
                    held.append(writer)
                else:
                    writer.close()                                        # closing checkpoints into the database
            return interfere

        cases = {
            "write and checkpoint": writes("INSERT INTO authority_journal_v1 VALUES (4, 'ISSUE', x'03')"),
            "checkpoint only": writes("PRAGMA wal_checkpoint(TRUNCATE)",
                                      "INSERT INTO authority_journal_v1 VALUES (5, 'ISSUE', x'04')"),
            "a WAL appears": writes("PRAGMA wal_autocheckpoint=0",
                                    "INSERT INTO authority_journal_v1 VALUES (6, 'ISSUE', x'05')", keep_open=True),
        }
        for name, interfere in cases.items():
            with self.subTest(name):
                real, calls = S._rest, []

                def rest(source, real=real, calls=calls, interfere=interfere):
                    result = real(source)
                    calls.append(1)
                    if len(calls) == 1:
                        interfere()
                    return result

                with mock.patch.object(S, "_rest", rest):
                    self.assertIsNone(self.facts())
                self.assertEqual(len(calls), 2)
                while held:
                    held.pop().close()
                make_ledger(self.path)

    def test_snapshots_under_a_concurrent_writer_and_checkpoints_are_single_commits_or_unreadable(self):
        import threading
        import time

        ledger_sql(self.path, "UPDATE authority_meta_v1 SET environment = 'n3'")
        stop, failures = threading.Event(), []

        def writer():
            try:
                seq = 3
                while not stop.is_set() and seq < 160:
                    connection = sqlite3.connect(self.path, timeout=10)
                    connection.execute("PRAGMA wal_autocheckpoint=0")
                    for burst in range(25):
                        seq += 1
                        with connection:                                  # one commit: record + its counter
                            connection.execute("INSERT INTO authority_journal_v1 VALUES (?, 'ISSUE', x'06')", (seq,))
                            connection.execute("UPDATE authority_meta_v1 SET environment = ?", (f"n{seq}",))
                        if burst % 7 == 3:
                            connection.execute("PRAGMA wal_checkpoint(PASSIVE)")
                        if burst % 11 == 5:
                            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    connection.close()                                    # back to rest: the database alone
            except Exception as exc:                                      # pragma: no cover - reported below
                failures.append(exc)

        thread = threading.Thread(target=writer)
        thread.start()
        seen = 0
        try:
            while thread.is_alive():
                facts = self.facts()
                time.sleep(0.002)                                         # let the writer run between snapshots
                if facts is None:
                    continue
                seqs = sorted(int(key) for key in facts["authority_journal_v1"])
                self.assertEqual(seqs, list(range(1, seqs[-1] + 1)))      # contiguous: no torn page set
                counter = hashlib.sha256(repr((1, f"n{seqs[-1]}")).encode("utf-8")).hexdigest()
                self.assertEqual(facts["authority_meta_v1"], {"1": counter})   # the same single commit
                seen += 1
        finally:
            stop.set()
            thread.join()
        self.assertEqual(failures, [])
        self.assertGreater(seen, 0)
        self.assertIsNotNone(self.facts())                                # at rest again: readable

    def test_signed_fields_of_stateful_records_are_immutable_and_only_trigger_moves_pass(self):
        baseline = self.facts()
        ledger_sql(self.path,
                   "UPDATE authority_challenge_v2 SET state = 'CONSUMED', evidence_id = 'v1' WHERE challenge_id = 'c1'",
                   "UPDATE authority_evidence_use_v1 SET state = 'CONSUMED', admission_id = 'a1', revision_id = 'r1' "
                   "WHERE evidence_id = 'v1'",
                   "UPDATE authority_evidence_use_v1 SET reconciliation_outcome = 'ABANDON' WHERE evidence_id = 'v0'")
        self.assertEqual(S.ledger_preserved(baseline, self.facts()), [])  # exactly what the triggers allow
        for statement, record in (
                (f"UPDATE authority_evidence_use_v1 SET evidence_digest = '{'e' * 64}' WHERE evidence_id = 'v0'",
                 "authority_evidence_use_v1:'v0'"),
                ("UPDATE authority_evidence_use_v1 SET recovery_epoch = x'0f' WHERE evidence_id = 'v1'",
                 "authority_evidence_use_v1:'v1'"),
                ("UPDATE authority_evidence_use_v1 SET proposal_ref_id = 'px' WHERE evidence_id = 'v1'",
                 "authority_evidence_use_v1:'v1'"),
                ("UPDATE authority_evidence_use_v1 SET admission_id = 'ax' WHERE evidence_id = 'v0'",
                 "authority_evidence_use_v1:'v0'"),
                ("UPDATE authority_evidence_use_v1 SET state = 'ABANDONED' WHERE evidence_id = 'v0'",
                 "authority_evidence_use_v1:'v0'"),
                ("UPDATE authority_challenge_v2 SET ledger_epoch = 'e2' WHERE challenge_id = 'c1'",
                 "authority_challenge_v2:'c1'"),
                ("UPDATE authority_challenge_v2 SET evidence_id = 'vx' WHERE challenge_id = 'c0'",
                 "authority_challenge_v2:'c0'"),
                ("UPDATE authority_challenge_v2 SET state = 'FAILED' WHERE challenge_id = 'c0'",
                 "authority_challenge_v2:'c0'"),
                ("ALTER TABLE authority_evidence_use_v1 ADD COLUMN extra TEXT", "authority_evidence_use_v1:'v0'")):
            with self.subTest(statement):
                make_ledger(self.path)
                baseline = self.facts()
                ledger_sql(self.path, statement)
                found = S.ledger_preserved(baseline, self.facts())
                self.assertEqual(len(found), 1, statement)
                self.assertIn(record, found[0])

    def test_no_ledger_is_unreadable(self):
        self.path.unlink()
        self.assertIsNone(self.facts())


class FakeOperator(OP.Operator):
    def attach(self, dev) -> "FakeOperator":
        self.dev = dev
        return self

    def pins(self, repo):
        return {"control": "c" * 40, "operatorSha256": "d" * 64, "tools": dict(OP.ALL_PINS),
                "result": "CI2P_TOOL_PINS_EXACT"}

    def tool_bytes(self, repo, path):
        data = (ROOT / path).read_bytes()
        assert sha(data) == OP.ALL_PINS[path], path
        return data

    def route(self):
        return {"sha256": ROUTE_SHA}

    def plink_stdin(self, command, data):
        return self.dev.plink(command, data)

    def _invoke(self, command):
        return self.dev.invoke(command)

    def ssh(self, command):
        raise AssertionError("no other remote route: " + command)


class Interrupted(KeyboardInterrupt):
    """The operator's process ends after the remote effect, before anything is recorded."""


class Dev(FT.Dev):
    """The production host, synthetic: bundles run the real stage tool; plain commands move the fake units. `fail`
    maps a form or command to its failure (an effect and an exit code); `interrupt` names one whose effect happens
    before the operator is interrupted; `wrong_host` answers every route invocation as the guard does (exit 97)."""

    def __init__(self, test):
        super().__init__(test)
        self.fail: dict[str, Any] = {}
        self.interrupt: str | None = None
        self.wrong_host = False

    def plink(self, command: str, payload: bytes):
        import gzip

        if self.wrong_host:
            return done(97)
        match = re.search(r"grep -qx '([0-9a-f]{64})'.*sudo -n (\S+) -I -B -c \"[^\"]+\" (\S+) (\S+) (.*)\Z", command)
        assert match is not None, command
        digest, interpreter, pins, entry, rest = match.groups()
        assert sha(payload.rstrip(b"\n")) == digest
        sources = json.loads(gzip.decompress(base64.b64decode(payload)))
        declared = dict(item.split("=", 1) for item in pins.split(","))
        assert list(sources) == list(declared) and all(sha(s.encode()) == declared[n] for n, s in sources.items())
        assert entry == "ci2prod_release_stages" and interpreter == OP.M9.SYSTEM_PYTHON
        assert list(sources) == [Path(p).stem for p in OP.STAGES_BUNDLE]
        args = rest.split()
        assert args[1:3] == [OLD, NEW], args
        if args[0] != "ci2p-status":
            self.mutations.append(args[0])
        if args[0] in self.fail:
            return self.fail.pop(args[0])()
        t = self.test
        try:
            if args[0] == "ci2p-status":
                report = t.status()
            elif args[0] == "ci2p-stage":
                assert args[4:] == [f"{OP.TRANSFER_DIR}/release-{NEW}.tar.gz", f"{OP.TRANSFER_DIR}/release-{NEW}.json"]
                report = t.stage(args[3])
            elif args[0] == "ci2p-select":
                report = t.select()
            elif args[0] == "ci2p-unselect":
                report = t.unselect()
            elif args[0] == "ci2p-unstage":
                report = t.unstage()
            else:
                assert args[0] == "ci2p-retire-old"
                report = t.retire(args[3], args[4])
        except I.InstallError as exc:
            return done(2, err=f"ci2prod_release_stages: REFUSED {exc.reason}\n".encode())
        if self.interrupt == args[0]:
            raise Interrupted(args[0])
        return done(0 if report["result"] == "PASS" else 1, out=json.dumps(report).encode())

    def invoke(self, command: str):
        if self.wrong_host:
            return done(97)
        self.mutations.append(command)
        if command in self.fail:
            return self.fail.pop(command)()
        selected = (self.host.root / "opt/lilith-authority-dev/current").readlink().name
        on_old = selected == OLD
        if command == OP.SIGNER_STOP_COMMAND:
            self.host.signer_stopped()
        elif command == OP.WITNESS_STOP_COMMAND:
            self.host.stopped()
        elif command == OP.WITNESS_START_COMMAND:
            self.host.running(RB_WITNESS if on_old else NEW_WITNESS, selected)
        elif command == OP.SIGNER_START_COMMAND:
            self.host.signer_running(RB_SIGNER if on_old else NEW_SIGNER, selected)
        else:
            raise AssertionError(command)
        if self.interrupt == command:
            raise Interrupted(command)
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

    def rollback(self, step: str) -> dict:
        self.op.status(self.repo, self.work, step + "_GATE")
        record = self.op._rollback(self.repo, self.work, step, self.go(step))
        self.assertTrue(record["result"].startswith(f"CI2P_{step}_REACHED_"), record)
        return record

    def accept(self, kind: str) -> dict:
        verified = self.op.verify(self.repo, self.work, kind)
        self.assertEqual(verified["result"], f"CI2P_{kind}_VERIFIED", verified["reasons"])
        statement = self.work / f"accept-{kind}.txt"
        statement.write_bytes(self.op.render(self.repo, self.work, "ACCEPT_" + kind)["text"].encode("ascii"))
        return self.op._accept(self.repo, self.work, kind, statement)

    def stop(self, reason: str, call, *args):
        with self.assertRaises(OP.Stop) as caught:
            call(*args)
        self.assertIn(reason, str(caught.exception))

    def to(self, last: str) -> None:
        self.assertEqual(self.op.preflight(self.repo, self.work)["result"], "CI2P_PREFLIGHT_EXACT")
        for step in OP.ORDER[:OP.ORDER.index(last) + 1]:
            if step == "SIGNER_START":
                self.accept("WITNESS")
            if step == "RETIRE":
                self.accept("SIGNER")
            self.assertTrue(self.run_step(step)["result"].startswith(f"CI2P_{step}_REACHED"), step)

    def verified_rollback(self) -> dict:
        record = self.op.verify_rollback(self.repo, self.work)
        self.assertEqual(record["result"], "CI2P_ROLLBACK_VERIFIED", record["reasons"])
        return record

    # ------------------------------------------------------------------ forward ---

    def test_the_full_mocked_transition_f0_to_f7(self):
        before = self.private_state()
        phases = [self.op.preflight(self.repo, self.work)["result"]]
        for step in OP.ORDER:
            if step == "SIGNER_START":
                self.accept("WITNESS")
            if step == "RETIRE":
                self.accept("SIGNER")
            record = self.run_step(step)
            self.assertEqual(record["result"], f"CI2P_{step}_REACHED_{record['expected']}", record)
            phases.append(record["postPhase"])
        self.assertEqual(phases, ["CI2P_PREFLIGHT_EXACT", *S.PHASES[1:]])
        self.assertEqual(self.private_state(), before)
        self.assertEqual(self.dev.mutations, ["ci2p-stage", OP.SIGNER_STOP_COMMAND, OP.WITNESS_STOP_COMMAND,
                                              "ci2p-select", OP.WITNESS_START_COMMAND, OP.SIGNER_START_COMMAND,
                                              "ci2p-retire-old"])

    def test_every_go_names_the_production_host_route_and_only_its_own_step(self):
        self.op.preflight(self.repo, self.work)
        self.op.status(self.repo, self.work, "GATE")
        text = self.op.render(self.repo, self.work, "STAGE")["text"]
        for needle in ("CI2P-GO-STAGE", S.MODE, "the production host", f"Route file SHA-256 {ROUTE_SHA}", NEW, OLD):
            self.assertIn(needle, text)
        self.assertNotIn("lilith-dev", text)

    # ------------------------------------------------------- refused before effect ---

    def test_missing_owner_authorization_mutates_nothing(self):
        self.op.preflight(self.repo, self.work)
        self.op.status(self.repo, self.work, "GATE")
        forged = self.work / "forged.txt"
        forged.write_bytes(b"I authorize everything.\n")
        self.stop("GO_NOT_CANONICAL", self.op._step, self.repo, self.work, "STAGE", forged)
        self.stop("EARLIER_STEP_NOT_REACHED:STAGE", self.op.render, self.repo, self.work, "SIGNER_STOP")
        self.stop("LATEST_STATUS_NOT_A_RB_UNSTAGE_PRE_PHASE", self.op.render, self.repo, self.work, "RB_UNSTAGE")
        self.stop("LATEST_STATUS_NOT_A_RB_UNSTAGE_PRE_PHASE", self.op._rollback, self.repo, self.work, "RB_UNSTAGE",
                  forged)
        self.assertEqual(self.dev.mutations, [])
        self.assertFalse((self.work / OP.M6.ATTEMPT_DIR).exists())
        self.assertTrue(self.run_step("STAGE")["result"].startswith("CI2P_STAGE_REACHED"))
        self.op.status(self.repo, self.work, "GATE")                      # F1: a rollback pre-phase, but no go
        self.stop("GO_NOT_CANONICAL", self.op._rollback, self.repo, self.work, "RB_UNSTAGE", forged)
        self.assertEqual(self.dev.mutations, ["ci2p-stage"])
        self.assertEqual(os.listdir(self.work / OP.M6.ATTEMPT_DIR), ["ci2p-stage.json"])

    def test_the_signer_start_needs_the_owner_witness_acceptance(self):
        self.to("WITNESS_START")
        self.op.status(self.repo, self.work, "GATE")
        self.stop("WITNESS_ACCEPTANCE_REQUIRED", self.op.render, self.repo, self.work, "SIGNER_START")
        self.stop("NO_WITNESS_VERIFY", self.op.render, self.repo, self.work, "ACCEPT_WITNESS")

    def test_incorrect_server_identity_stops_the_preflight(self):
        self.dev.wrong_host = True
        record = self.op.preflight(self.repo, self.work)
        self.assertEqual(record["result"], "CI2P_PREFLIGHT_STOP")
        self.assertIn("STATUS:STATUS_NOT_RECEIVED", record["reasons"])
        self.assertEqual(self.dev.mutations, [])

    def test_incorrect_production_profile_stops_the_preflight(self):
        self.host.write(S.DEPLOYMENT, b'{"environment":"prod","profile":"OWNER_PROD","schemaVersion":2}')
        record = self.op.preflight(self.repo, self.work)
        self.assertIn("STATUS:" + S.STOP_PROFILE, record["reasons"])

    def test_incorrect_release_or_manifest_pin_stops_the_operator(self):
        for operator in (FakeOperator(new_manifest="0" * 64), FakeOperator(new_release="1" * 40,
                                                                           new_manifest=self.manifest)):
            self.stop("NEW_RELEASE_NOT_THE_CI2P_PIN", operator.attach(self.dev).preflight, self.repo, self.work)
        self.assertEqual(self.dev.mutations, [])

    def test_restarted_incarnations_a_missing_venv_or_ledger_stop_the_preflight(self):
        self.host.signer_running(("9" * 32, "9999"), OLD)
        record = self.op.preflight(self.repo, self.work)
        self.assertIn("NOT_THE_PINNED_PROD_INCARNATIONS", record["reasons"])
        self.host.signer_running(ENDING_SIGNER, OLD)
        with mock.patch.object(S, "venv_available", lambda: False):
            self.assertIn("PYTHON_VENV_UNAVAILABLE", self.op.preflight(self.repo, self.work)["reasons"])
        self.host.p(I.AUTHORITY_LEDGER).unlink()
        self.assertIn("LEDGER_UNREADABLE", self.op.preflight(self.repo, self.work)["reasons"])

    # ------------------------------------------------------------ failures + rollback ---

    def test_signer_shutdown_failure_stops_and_rolls_back_from_f1(self):
        self.to("STAGE")
        self.dev.fail[OP.SIGNER_STOP_COMMAND] = lambda: done(1, err=b"Job for lilith-authority-dev.service failed\n")
        self.assertEqual(self.run_step("SIGNER_STOP")["result"], "CI2P_SIGNER_STOP_STOP")
        self.stop("ATTEMPT_ALREADY_CONSUMED", self.run_step, "SIGNER_STOP")
        self.assertEqual(self.rollback("RB_UNSTAGE")["postPhase"], S.F0)
        self.verified_rollback()
        self.stop("ROLLBACK_STARTED", self.op.render, self.repo, self.work, "WITNESS_STOP")

    def test_witness_shutdown_failure_stops_and_rolls_back_from_f2(self):
        self.to("SIGNER_STOP")
        self.dev.fail[OP.WITNESS_STOP_COMMAND] = lambda: done(1, err=b"stop failed\n")
        self.assertEqual(self.run_step("WITNESS_STOP")["result"], "CI2P_WITNESS_STOP_STOP")
        self.assertEqual(self.rollback("RB_SIGNER_START")["postPhase"], S.R1W)
        self.assertEqual(self.rollback("RB_UNSTAGE")["postPhase"], S.R0W)
        record = self.verified_rollback()
        self.assertEqual((record["signer"], record["witness"]), (RB_SIGNER, ENDING_WITNESS))

    def test_a_transitional_unit_is_a_stop_no_step_can_run_from(self):
        self.to("SIGNER_STOP")

        def stuck():
            self.host.units[S.WITNESS_SERVICE].update(ActiveState="deactivating", SubState="stop-sigterm")
            return done(1)
        self.dev.fail[OP.WITNESS_STOP_COMMAND] = stuck
        self.assertEqual(self.run_step("WITNESS_STOP")["postPhase"], S.STOP_TRANSITIONAL)
        self.op.status(self.repo, self.work, "GATE")
        for step in OP.RB_BY_STEP:
            self.stop("PRE_PHASE:" + S.STOP_TRANSITIONAL, self.op.render, self.repo, self.work, step)

    def test_partial_stage_failure_rolls_back_with_its_residue(self):
        self.assertEqual(self.op.preflight(self.repo, self.work)["result"], "CI2P_PREFLIGHT_EXACT")

        def partial():
            (self.host.p(f"{I.RELEASES}/.{NEW}.staging") / "venv").mkdir(parents=True)
            return done(1, err=b"pip install failed\n")
        self.dev.fail["ci2p-stage"] = partial
        record = self.run_step("STAGE")
        self.assertEqual((record["result"], record["postPhase"]), ("CI2P_STAGE_STOP", S.STOP_INCONSISTENT))
        self.assertEqual(self.rollback("RB_UNSTAGE")["postPhase"], S.F0)
        self.verified_rollback()
        self.assertEqual(sorted(os.listdir(self.host.p(I.RELEASES))), [OLD])

    def test_witness_restart_failure_rolls_back_through_old(self):
        self.to("SELECT")
        self.dev.fail[OP.WITNESS_START_COMMAND] = lambda: (self.host.failed("witness"), done(1))[1]
        record = self.run_step("WITNESS_START")
        self.assertEqual((record["result"], record["postPhase"]), ("CI2P_WITNESS_START_STOP", S.F4))
        for step, phase in (("RB_UNSELECT", S.F3), ("RB_WITNESS_START", S.R2), ("RB_SIGNER_START", S.R1),
                            ("RB_UNSTAGE", S.R0)):
            self.assertEqual(self.rollback(step)["postPhase"], phase)
        record = self.verified_rollback()
        self.assertEqual((record["signer"], record["witness"]), (RB_SIGNER, RB_WITNESS))

    def test_signer_restart_failure_rolls_back_through_old(self):
        self.to("WITNESS_START")
        self.accept("WITNESS")
        self.dev.fail[OP.SIGNER_START_COMMAND] = lambda: (self.host.failed("signer"), done(1))[1]
        self.assertEqual(self.run_step("SIGNER_START")["postPhase"], S.F5)
        for step in ("RB_WITNESS_STOP", "RB_UNSELECT", "RB_WITNESS_START", "RB_SIGNER_START", "RB_UNSTAGE"):
            self.rollback(step)
        self.verified_rollback()

    def test_interrupted_execution_blocks_the_ladder_and_rolls_back(self):
        self.to("WITNESS_STOP")
        self.dev.interrupt = "ci2p-select"
        with self.assertRaises(Interrupted):
            self.run_step("SELECT")                                  # the selector moved; nothing was recorded
        self.op.status(self.repo, self.work, "AFTER")
        self.stop("ATTEMPT_ALREADY_CONSUMED", self.op._step, self.repo, self.work, "SELECT", self.work / "x")
        self.stop("STEP_INVALID:SELECT", self.op.render, self.repo, self.work, "WITNESS_START")
        self.dev.interrupt = "ci2p-unselect"
        with self.assertRaises(Interrupted):                         # an interrupted rollback step, too
            self.rollback("RB_UNSELECT")
        self.stop("ATTEMPT_ALREADY_CONSUMED", self.op._rollback, self.repo, self.work, "RB_UNSELECT", self.work / "x")
        for step in ("RB_WITNESS_START", "RB_SIGNER_START", "RB_UNSTAGE"):
            self.rollback(step)
        self.verified_rollback()

    def test_successful_rollback_from_f6_preserves_every_record_old_and_new(self):
        baseline = ledger_rows(self.host)
        self.to("SIGNER_START")
        self.accept("SIGNER")
        ledger_sql(self.host.p(I.AUTHORITY_LEDGER),                   # the NEW signer writes a legitimate record
                   "INSERT INTO authority_journal_v1 VALUES (4, 'ISSUE', x'0a')")
        for step, phase in (("RB_SIGNER_STOP", S.F5), ("RB_WITNESS_STOP", S.F4), ("RB_UNSELECT", S.F3),
                            ("RB_WITNESS_START", S.R2), ("RB_SIGNER_START", S.R1), ("RB_UNSTAGE", S.R0)):
            self.assertEqual(self.rollback(step)["postPhase"], phase)
        self.verified_rollback()
        after = ledger_rows(self.host)
        self.assertEqual(S.ledger_preserved(baseline, after), [])
        self.assertIn("4", after["authority_journal_v1"])
        self.stop("ROLLBACK_STARTED", self.op.render, self.repo, self.work, "RETIRE")
        self.stop("ATTEMPT_ALREADY_CONSUMED", self.op._rollback, self.repo, self.work, "RB_UNSTAGE", self.work / "x")

    def test_a_lost_signed_record_is_never_verified_or_accepted(self):
        self.to("WITNESS_START")
        ledger_sql(self.host.p(I.AUTHORITY_LEDGER), "DROP TRIGGER authority_journal_v1_append_only_delete",
                   "DELETE FROM authority_journal_v1 WHERE seq = 3")
        record = self.op.verify(self.repo, self.work, "WITNESS")
        self.assertEqual(record["result"], "CI2P_WITNESS_STOP")
        self.assertTrue(any(r.startswith("LEDGER_RECORD_NOT_PRESERVED") for r in record["reasons"]), record)
        self.stop("WITNESS_NOT_VERIFIED", self.op.render, self.repo, self.work, "ACCEPT_WITNESS")

    def test_a_crashed_post_read_counts_only_after_one_clean_independent_recheck(self):
        self.to("WITNESS_STOP")
        original = self.dev.plink
        calls = []

        def crash_once(command, payload):
            result = original(command, payload)
            if "ci2p-status" in command and len(calls) == 1:
                calls.append("crashed")
                return done(OP.CLIENT_EXIT_CRASH, out=result.stdout)
            if "ci2p-select" in command:
                calls.append("select")
            return result
        self.dev.plink = crash_once
        record = self.run_step("SELECT")
        self.assertEqual(record["result"], "CI2P_SELECT_REACHED_" + S.F4)
        self.assertIsNotNone(record["postRecheck"])


class RouteTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, ignore_errors=True))
        client, identity, known = self.dir / "ssh", self.dir / "id", self.dir / "known_hosts"
        client.write_bytes(b"synthetic ssh client")
        identity.write_bytes(b"synthetic identity")
        blob = b"\x00\x00\x00\x0bssh-ed25519" + bytes(range(36))
        known.write_bytes(b"host.synthetic ssh-ed25519 " + base64.b64encode(blob) + b"\n")
        fingerprint = "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
        self.route = {"client": str(client), "clientSha256": sha(client.read_bytes()), "identity": str(identity),
                      "knownHosts": str(known), "hostKeySha256": fingerprint, "user": "operator",
                      "host": "host.synthetic"}
        self.file = self.dir / "route.json"
        self.write()

    def write(self, **changes):
        self.file.write_text(json.dumps({**self.route, **changes}), encoding="utf-8")

    def argv(self, command="sudo -n /usr/bin/true"):
        with mock.patch.dict(os.environ, {OP.ROUTE_ENV: str(self.file)}):
            return OP.Operator().route_argv(command)

    def test_the_route_is_guarded_by_host_machine_and_profile_and_keeps_sudo(self):
        argv = self.argv(OP.SIGNER_STOP_COMMAND)
        self.assertEqual(argv[0], self.route["client"])
        self.assertIn("StrictHostKeyChecking=yes", argv)
        self.assertEqual(argv[-2], "operator@host.synthetic")
        remote = argv[-1]
        self.assertTrue(remote.startswith("/bin/bash -c "))
        for needle in (S.PROD_HOST[0], S.PROD_HOST[1], S.PROFILE_PINS[S.DEPLOYMENT], S.DEPLOYMENT, "exit 97",
                       OP.SIGNER_STOP_COMMAND, "systemd-id128 machine-id --app-specific=" + S.HOST_APP_ID):
            self.assertIn(needle, remote)
        self.assertNotIn("/etc/machine-id", remote)                      # the raw id is never read into the route
        self.assertNotIn("systemd-run", remote)
        self.assertTrue(OP.SIGNER_STOP_COMMAND.startswith("sudo -n "))

    def test_any_doubt_about_the_route_is_a_stop(self):
        with mock.patch.dict(os.environ, {OP.ROUTE_ENV: ""}):
            with self.assertRaises(OP.Stop):
                OP.Operator().route()
        for changes, reason in (({"clientSha256": "0" * 64}, "ROUTE_CLIENT_PIN_MISMATCH"),
                                ({"hostKeySha256": "SHA256:other"}, "ROUTE_HOST_KEY_PIN_MISMATCH"),
                                ({"host": "other.synthetic"}, "ROUTE_KNOWN_HOSTS_NOT_ONE_KEY"),
                                ({"identity": str(self.dir / "missing")}, "ROUTE_IDENTITY_MISSING")):
            with self.subTest(reason):
                self.write(**changes)
                with self.assertRaises(OP.Stop) as caught:
                    self.argv()
                self.assertIn(reason, str(caught.exception))


class TransformTests(unittest.TestCase):
    def test_the_ci2prod_tools_are_the_p3_tools_moved_by_exactly_the_transform(self):
        values = {"stages": sha((TOOLS / "ci2prod_release_stages.py").read_bytes())}
        for name, blocks in (("release_stages", X.STAGES_BLOCKS), ("operator", X.OPERATOR_BLOCKS)):
            with self.subTest(name):
                p3 = (TOOLS / f"owner_prod_{name}.py").read_text(encoding="utf-8")
                prod = (TOOLS / f"ci2prod_{name}.py").read_text(encoding="utf-8")
                self.assertEqual(X.body(prod), X.transform(X.body(p3), blocks, **values))

    def test_the_accepted_tools_and_the_signer_contracts_are_byte_unchanged(self):
        for path, pin in (("owner_prod_release_stages.py", "955751eb119c8ed4af7fc5f1347e3f5ae181f369a2a976d87b18a475942cc6e8"),
                          ("owner_prod_signer_upgrade.py", "f79a2cb86550203c8b180a922881937bd82645ddab8362fff1ed013a7f8a682b"),
                          ("ci2_signer_upgrade.py", "864600e178e25a139bb94e023a95fa1be4e4b5652f905d8704b2dbb03d499f94")):
            self.assertEqual(sha((TOOLS / path).read_bytes()), pin, path)


class PinTests(unittest.TestCase):
    def test_the_production_pins_are_the_recorded_observation(self):
        self.assertEqual(S.PROD_HOST, ("vmi3753642", "f1d0941d066c4f19be82b3b03de8ad30"))
        self.assertEqual(S.HOST_APP_ID, "c2dcc6919c7c4eac80d7417a3c1b7407")
        self.assertEqual((S.ENDING_SIGNER_INCARNATION, S.ENDING_WITNESS_INCARNATION),
                         (("3e0cbb975a59415e87c8590bb967c990", "694"), ("62e4fc6f5638443c9e8b97cb2e60a36e", "693")))
        self.assertEqual(S.PROFILE_PINS[S.DEPLOYMENT], "8dbb048c59b3c705ac2796d8888fa0dc3bfe6b16526786d06213c2faff0edf3d")
        self.assertEqual(len(S.OLD_BYTECODE), 13)
        record = " ".join((ROOT / "docs/architecture/cognitive-integrity-ci2-prod-transition.md").read_text(
            encoding="utf-8").split())
        for value in (*S.PROD_HOST, S.HOST_APP_ID, *S.ENDING_SIGNER_INCARNATION, *S.ENDING_WITNESS_INCARNATION,
                      *S.PROFILE_PINS.values(), OLD, NEW, CI2.NEW_MANIFEST_SHA256,
                      CI2.NEW_RELEASE_ATTESTATION["archiveSha256"], S.MODE):
            self.assertIn(str(value), record)

    def test_the_ladder_rollback_and_commands(self):
        self.assertEqual(OP.ORDER, ["STAGE", "SIGNER_STOP", "WITNESS_STOP", "SELECT", "WITNESS_START",
                                    "SIGNER_START", "RETIRE"])
        self.assertEqual({step: moves for step, (_f, moves, _m) in OP.RB_BY_STEP.items()}, {
            "RB_SIGNER_STOP": {S.F6: S.F5}, "RB_WITNESS_STOP": {S.F5: S.F4}, "RB_UNSELECT": {S.F4: S.F3},
            "RB_WITNESS_START": {S.F3: S.R2}, "RB_SIGNER_START": {S.R2: S.R1, S.F2: S.R1W},
            "RB_UNSTAGE": {S.F0: S.F0, S.F1: S.F0, S.R1: S.R0, S.R1W: S.R0W}})
        self.assertEqual(OP.SIGNER_STOP_COMMAND, "sudo -n /usr/bin/systemctl stop lilith-authority-dev.service "
                                                 "lilith-authority-dev.socket")
        self.assertEqual(OP.SIGNER_START_COMMAND, "sudo -n /usr/bin/systemctl start lilith-authority-dev.service")
        self.assertEqual(OP.ADJUDICATED_STEPS, {})
        self.assertEqual(OP.TRANSFER_DIR, "/root/lilith-ci2prod-transfer")

    def test_operator_pins_and_bundle(self):
        for path, pin in OP.TOOL_PINS.items():
            self.assertEqual(sha((ROOT / path).read_bytes()), pin, path)
        self.assertEqual(OP.STAGES_BUNDLE[:-5], OP.E23OP.STAGES_BUNDLE)
        self.assertEqual([Path(p).stem for p in OP.STAGES_BUNDLE[-5:]],
                         ["fm1_signer_upgrade", "fm2_signer_upgrade", "owner_prod_signer_upgrade", "ci2_signer_upgrade",
                          "ci2prod_release_stages"])

    def test_layout_v3_binding_equals_the_v3_installer(self):
        import install_authority_dev_v3 as V3

        with S.layout_v3():
            self.assertEqual(I.EXPECTED_PATHS, V3.EXPECTED_PATHS)

    def test_prod_host_binding_is_restored_and_keeps_the_as_built_manifest(self):
        saved = (I.DEV_HOSTNAME, I.DEV_MACHINE_ID)
        with tempfile.TemporaryDirectory() as root:
            system = types.SimpleNamespace(path=lambda absolute: Path(root) / absolute.lstrip("/"))
            (Path(root) / "etc").mkdir()
            for written, bound in ((MACHINE, MACHINE), ("f" * 32, "NOT-THE-PRODUCTION-HOST"),
                                   ("not hex", "NOT-THE-PRODUCTION-HOST")):
                (Path(root) / "etc/machine-id").write_text(written + "\n", encoding="ascii")
                with self.subTest(written), mock.patch.object(S, "PROD_HOST", (HOSTNAME, SYSTEMD_VECTOR)):
                    with S.prod_host(system):
                        self.assertEqual((I.DEV_HOSTNAME, I.DEV_MACHINE_ID), (HOSTNAME, bound))
                        manifest = I.manifest_for("0" * 40, {})
                        self.assertEqual((manifest["expectedHost"], manifest["expectedMachineId"]), saved)
                    self.assertEqual((I.DEV_HOSTNAME, I.DEV_MACHINE_ID), saved)
            (Path(root) / "etc/machine-id").unlink()
            with S.prod_host(system):
                self.assertEqual(I.DEV_MACHINE_ID, "NOT-THE-PRODUCTION-HOST")

    def test_the_machine_id_is_pinned_only_as_its_systemd_derivation(self):
        self.assertEqual(S.host_id(MACHINE), SYSTEMD_VECTOR)               # equals systemd-id128 (recorded vector)
        pin = S.PROD_HOST[1]
        self.assertRegex(pin, r"\A[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}\Z")   # a v4 application-specific id
        for path in (TOOLS / "ci2prod_release_stages.py", TOOLS / "ci2prod_operator.py", Path(X.__file__),
                     ROOT / "docs/architecture/cognitive-integrity-ci2-prod-transition.md"):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("cat /etc/machine-id", text, path.name)

    def test_the_stateful_rules_restate_the_ledger_triggers(self):
        ledger = (ROOT / "services/authority-dev/lilith_authority_dev/ledger.py").read_text(encoding="utf-8")
        terminal = dict(re.findall(r'^_TERMINAL_(\w+) = "\((.*)\)"$', ledger, re.M))
        self.assertEqual(S.LEDGER_STATEFUL["authority_challenge_v2"]["terminal"],
                         tuple(item.strip("'") for item in terminal["CHALLENGE"].split(",")))
        self.assertEqual(S.LEDGER_STATEFUL["authority_evidence_use_v1"]["terminal"],
                         tuple(item.strip("'") for item in terminal["USE"].split(",")))
        flat = " ".join(ledger.split()).replace('" "', "")
        synthetic = " ".join(LEDGER_SQL.split())
        columns = r"(\w+) (?:TEXT|BLOB|INTEGER)\b"
        for table, rule in S.LEDGER_STATEFUL.items():
            create = re.search(rf"CREATE TABLE {table} \((.*?)\) STRICT", flat).group(1)
            real = re.findall(columns, create)
            for column in (*rule["until_terminal"], *rule["once"], *rule["always"]):
                self.assertIn(column, real, (table, column))
            self.assertEqual(re.findall(columns, re.search(rf"CREATE TABLE {table} \((.*?)\) STRICT",
                                                           synthetic).group(1)), real, table)

    def test_bundled_modules_never_touch_sys_path(self):
        for name in ("ci2prod_release_stages",):
            source = (TOOLS / f"{name}.py").read_text(encoding="utf-8")
            module = types.ModuleType(name)
            module.__file__ = f"<mb6-bundle:{name}>"
            before = list(sys.path)
            with mock.patch.dict(sys.modules, {"fm2_signer_upgrade": FM2, "owner_prod_signer_upgrade": P3}):
                exec(compile(source, module.__file__, "exec"), module.__dict__)  # noqa: S102 - the reviewed source
            self.assertEqual(sys.path, before, name)

    def test_the_stage_tool_never_starts_stops_reloads_or_reads_a_credential(self):
        source = (TOOLS / "ci2prod_release_stages.py").read_text(encoding="utf-8")
        for needle in ("\"start\"", "\"stop\"", "\"restart\"", "\"enable\"", "daemon-reload", "systemd-tmpfiles",
                       "systemd-creds", "subprocess", "write_bytes", "write_text", "deserialize(data"):
            self.assertNotIn(needle, source, needle)
        # Its only own file open is the read-only ledger snapshot.
        self.assertEqual(re.findall(r"\bopen\([^)]*\)", source), ['open(source, "rb")'])

    def test_no_route_value_in_the_tools_or_the_record(self):
        for path in (TOOLS / "ci2prod_release_stages.py", TOOLS / "ci2prod_operator.py", HERE / "ci2prod_transform.py",
                     ROOT / "docs/architecture/cognitive-integrity-ci2-prod-transition.md"):
            text = path.read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b|[\w.-]+@[\w.-]+\.\w+", text), path.name)
            self.assertNotIn("lilithops", text, path.name)


if __name__ == "__main__":
    unittest.main()
