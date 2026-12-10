# -*- coding: utf-8 -*-
"""Phase A4 identities, data custody and backups: source-level tests. TEST_ONLY; synthetic; throwaway files.

The full install runs as root in the DEV acceptance (deploy/dev/a4/a4_dev_acceptance.py). These tests cover what can
be checked without root: the database move's verification, the FORGET restore guard, rotation, the
release file map, the unit files' hardening, the career identity's wiring and the Core API's redactor source.
"""
import hashlib
import hmac
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent.parent
A4 = ROOT / "deploy" / "a4"
CAREER = ROOT / "deploy" / "prod" / "career"
posix_only = unittest.skipUnless(os.name == "posix", "the A4 tools use pwd/grp and run as root on Linux")


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def make_db(path, rows=3, extra=None):
    conn = sqlite3.connect(path)
    conn.executescript("CREATE TABLE job_applications (id INTEGER PRIMARY KEY, role_title TEXT);"
                       "CREATE TABLE world_belief (key TEXT PRIMARY KEY, entity_type TEXT, entity_id TEXT);"
                       "CREATE TABLE career_activities (id INTEGER PRIMARY KEY, source_message_id TEXT);")
    for i in range(1, rows + 1):
        conn.execute("INSERT INTO job_applications VALUES (?, ?)", (i, f"TEST_ONLY role {i}"))
    conn.execute("INSERT INTO career_activities VALUES (1, 'm-synthetic-1')")
    for sql in extra or ():
        conn.execute(sql)
    conn.commit()
    conn.close()


class Tmp(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="a4-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, ignore_errors=True))


@posix_only
class DbMove(Tmp):
    def setUp(self):
        super().setUp()
        self.m = load(A4 / "a4_db_move.py", "a4_db_move")

    def test_fingerprint_is_content_based(self):
        a, b = self.dir / "a.db", self.dir / "b.db"
        make_db(a)
        make_db(b)
        fa, fb = self.m.fingerprint(a), self.m.fingerprint(b)
        self.assertEqual((fa["integrity"], fa["counts"]["job_applications"]), ("ok", 3))
        self.assertEqual(fa["dump_sha256"], fb["dump_sha256"])
        conn = sqlite3.connect(b)
        conn.execute("UPDATE job_applications SET role_title='changed' WHERE id=2")
        conn.commit()
        conn.close()
        self.assertNotEqual(fa["dump_sha256"], self.m.fingerprint(b)["dump_sha256"])

    def test_move_verifies_preserves_and_rolls_back(self):
        src, dst = self.dir / "old" / "lilith.db", self.dir / "new" / "lilith.db"
        src.parent.mkdir()
        dst.parent.mkdir()
        make_db(src)
        before = self.m.fingerprint(src)
        with mock.patch.object(self.m.os, "geteuid", return_value=0, create=True), \
                mock.patch.object(self.m, "_chown"), mock.patch.object(self.m.os, "chown", create=True):
            out = self.m.move(src, dst, "lilith-core", "T1")
            self.assertTrue(src.is_dir())       # placeholder: a missed writer fails instead of forking the data
            with self.assertRaises(sqlite3.OperationalError):
                sqlite3.connect(src).execute("CREATE TABLE fork (x)")
            self.assertTrue(Path(out["preserved"]).is_file())
            self.assertEqual(self.m.fingerprint(dst)["dump_sha256"], before["dump_sha256"])
            self.assertFalse((self.dir / "new" / "lilith.db.a4tmp").exists())
            with self.assertRaises(self.m.MoveError):
                self.m.move(Path(out["preserved"]), dst, "lilith-core", "T2")   # destination exists
            back = self.m.rollback(src, dst, "T1", "lilith")
            self.assertTrue(src.is_file())
            self.assertEqual(back["dump_sha256"], before["dump_sha256"])
            self.assertFalse(dst.exists())
            self.assertTrue(Path(back["set_aside"]).is_file())

    def test_rollback_refuses_anything_but_the_empty_placeholder(self):
        src, dst = self.dir / "lilith.db", self.dir / "core.db"
        make_db(src)
        with mock.patch.object(self.m.os, "geteuid", return_value=0, create=True), \
                mock.patch.object(self.m, "_chown"), mock.patch.object(self.m.os, "chown", create=True):
            self.m.move(src, dst, "lilith-core", "T1")
            os.chmod(src, 0o700)
            (src / "planted").write_text("x")
            os.chmod(src, 0)
            with self.assertRaises(self.m.MoveError):
                self.m.rollback(src, dst, "T1", "lilith")
            self.assertTrue(dst.is_file())
            os.chmod(src, 0o700)

    def test_move_refuses_a_locked_store(self):
        src = self.dir / "busy.db"
        make_db(src)
        holder = sqlite3.connect(src)
        holder.execute("BEGIN IMMEDIATE")
        try:
            with mock.patch.object(self.m.os, "geteuid", return_value=0, create=True):
                with self.assertRaises(self.m.MoveError):
                    self.m.move(src, self.dir / "x.db", "lilith-core", "T")
        finally:
            holder.rollback()
            holder.close()
        self.assertFalse((self.dir / "x.db").exists())


@posix_only
class ForgetRestoreGuard(Tmp):
    def setUp(self):
        super().setUp()
        self.b = load(A4 / "a4_backup.py", "a4_backup")
        self.key = self.dir / "erasure.key"
        self.key.write_bytes(b"k" * 40)
        self.ledger = self.dir / "erasure.jsonl"
        self.db = self.dir / "restored.db"
        make_db(self.db, extra=["INSERT INTO world_belief VALUES ('b1', 'owner', 'o1')"])

    def mark(self, kind, ident):
        return hmac.new(b"k" * 40, f"{kind}|{ident}".encode(), hashlib.sha256).hexdigest()

    def ledger_lines(self, *lines):
        self.ledger.write_text("".join(json.dumps(x) + "\n" for x in lines))

    def test_counts_tombstoned_subjects_of_every_kind(self):
        self.ledger_lines({"erasure_id": "e1", "state": "COMPLETE", "tombstones": [
            self.mark("career.application", 2), self.mark("owner", "o1"), self.mark("gmail.message", "m-synthetic-1"),
            self.mark("career.application", 99)]})
        self.assertEqual(self.b.erased_subjects_present(self.db, str(self.ledger), str(self.key)), 3)

    def test_clean_when_nothing_erased_or_aborted(self):
        self.ledger_lines({"erasure_id": "e1", "state": "ABORTED", "tombstones": [self.mark("career.application", 1)]})
        self.assertEqual(self.b.erased_subjects_present(self.db, str(self.ledger), str(self.key)), 0)
        self.assertEqual(self.b.erased_subjects_present(self.db, "", ""), 0)

    def test_open_erasure_refuses(self):
        self.ledger_lines({"erasure_id": "e1", "state": "PENDING", "tombstones": []})
        with self.assertRaises(self.b.BackupError):
            self.b.erased_subjects_present(self.db, str(self.ledger), str(self.key))

    def test_short_key_refuses(self):
        self.key.write_bytes(b"short")
        self.ledger_lines({"erasure_id": "e1", "state": "COMPLETE", "tombstones": ["x"]})
        with self.assertRaises(self.b.BackupError):
            self.b.erased_subjects_present(self.db, str(self.ledger), str(self.key))


@posix_only
class Rotation(Tmp):
    def setUp(self):
        super().setUp()
        self.b = load(A4 / "a4_backup.py", "a4_backup_rot")
        self.cfg = {"out_dir": str(self.dir), "retention": {"daily": 2, "weekly": 1, "pre_change_days": 30}}

    def backup(self, bid, kind, when, extra_file=False):
        d = self.dir / bid
        d.mkdir()
        (d / "lilith.db.gpg").write_bytes(b"cipher")
        (d / "manifest.json").write_text(json.dumps({"id": bid, "kind": kind, "created_at": when.isoformat(),
                                                     "stores": {"lilith": {"file": "lilith.db.gpg"}}}))
        (d / "manifest.json.sig").write_bytes(b"sig")
        if extra_file:
            (d / "operator-note.txt").write_text("not the tool's")

    def test_keeps_the_newest_of_each_kind_and_logs_removals(self):
        now = datetime(2026, 12, 7, tzinfo=timezone.utc)
        for i in range(5):
            self.backup(f"2026120{i}T031500Z", "daily", now - timedelta(days=6 - i))
        self.backup("20261129T031500Z-w", "weekly", now - timedelta(days=8))
        self.backup("20261020T000000Z-pre-old", "pre-change", now - timedelta(days=48))
        self.backup("20261201T000000Z-pre-new", "pre-change", now - timedelta(days=6))
        self.backup("20261101T000000Z-odd", "daily", now - timedelta(days=36), extra_file=True)
        out = self.b.rotate(self.cfg, now)
        left = sorted(p.name for p in self.dir.iterdir() if p.is_dir())
        self.assertEqual(left, sorted(["20261203T031500Z", "20261204T031500Z", "20261129T031500Z-w",
                                       "20261201T000000Z-pre-new", "20261101T000000Z-odd"]))
        self.assertEqual(set(out["removed"]), {"20261200T031500Z", "20261201T031500Z", "20261202T031500Z",
                                               "20261020T000000Z-pre-old"})
        log = [json.loads(l) for l in (self.dir / "rotation.log").read_text().splitlines()]
        self.assertEqual(len(log), 4)
        self.assertTrue(all(len(r["manifest_sha256"]) == 64 for r in log))


@posix_only
class InstallMap(unittest.TestCase):
    def setUp(self):
        self.i = load(A4 / "a4_install.py", "a4_install")

    def test_every_release_pattern_matches_and_no_test_file_ships(self):
        for identity, entries in self.i.RELEASE_FILES.items():
            for pattern, _dest in entries:
                matches = [m for m in ROOT.glob(pattern) if m.is_file() and not m.name.startswith("test_")]
                self.assertTrue(matches, (identity, pattern))
        self.assertEqual(set(self.i.RELEASE_FILES), set(self.i.IDENTITIES))
        self.assertEqual(set(self.i.MODULES), set(self.i.IDENTITIES))

    def test_the_acl_grant_is_gone_and_the_views_helper_ships_with_the_core_release(self):
        self.assertFalse(hasattr(self.i, "acl"))
        self.assertIn(("deploy/a4/a4_views.py", "a4"), self.i.RELEASE_FILES["lilith-core"])


class Units(unittest.TestCase):
    def unit(self, name):
        return (A4 / "units" / name).read_text(encoding="utf-8")

    def test_identity_units_are_hardened_and_run_root_owned_code(self):
        for name, user in (("lilith-core-api.service", "lilith-core"), ("lilith-career-watch.service", "lilith-career"),
                           ("lilith-learning-worker.service", "lilith-learning")):
            text = self.unit(name)
            for line in (f"User={user}", "NoNewPrivileges=yes", "ProtectSystem=strict", "ProtectHome=yes",
                         "PrivateTmp=yes", "ProtectProc=invisible", "UMask=0077"):
                self.assertIn(line, text, (name, line))
            self.assertIn("ExecStart=", text)
            exec_line = next(l for l in text.splitlines() if l.startswith("ExecStart="))
            self.assertIn(" -I ", exec_line, name)
            self.assertNotIn("/home/", exec_line, name)

    def test_no_secret_value_and_only_named_credential_sources(self):
        for path in (A4 / "units").rglob("*"):
            if path.is_file():
                text = path.read_text(encoding="utf-8")
                self.assertNotRegex(text, r"TOKEN=\S", path.name)
                for line in text.splitlines():
                    if line.startswith("LoadCredential="):
                        name, src = line.split("=", 1)[1].split(":", 1)
                        self.assertRegex(name, r"^[a-z_]+$")
                        self.assertTrue(src.startswith(("/etc/", "/home/lilith/.hermes/google_token.json",
                                                        "/home/lilith/.hermes/accounts/secondary/")), line)

    def test_career_unit_holds_no_resolver_or_discord_credential(self):
        text = self.unit("lilith-career-watch.service")
        self.assertNotIn("resolver_token", text)
        self.assertNotIn("discord", text.lower().replace("no discord", ""))
        self.assertNotIn("career_notify", text)

    def test_gateway_dropin_names_only_the_client_file(self):
        text = (A4 / "units" / "hermes-gateway.service.d" / "a4-clients.conf").read_text(encoding="utf-8")
        self.assertIn("EnvironmentFile=/etc/lilith-clients/hermes.env", text)

    def test_core_api_loads_the_redactor_from_its_release(self):
        text = self.unit("lilith-core-api.service")
        self.assertIn("Environment=LILITH_REDACTOR_DIR=/opt/lilith-core/current/core-api", text)
        self.assertIn("BindReadOnlyPaths=", text)
        self.assertNotIn("BindPaths=", text.replace("BindReadOnlyPaths=", ""))

    def test_core_api_reads_hermes_only_through_the_two_verified_idmapped_views(self):
        lines = [l for l in self.unit("lilith-core-api.service").splitlines() if not l.startswith("#")]
        binds = [l for l in lines if l.startswith("BindReadOnlyPaths=")]
        self.assertEqual(binds, [
            "BindReadOnlyPaths=/run/lilith-core-views/memories:/run/lilith-core/hermes-view/memories",
            "BindReadOnlyPaths=/run/lilith-core-views/productivity:/run/lilith-core/hermes-view/automation/productivity"])
        self.assertIn("Requires=lilith-core-views.service", lines)
        self.assertIn("After=network.target lilith-core-views.service", lines)
        self.assertFalse([l for l in lines if "=+" in l or "=-/home" in l])
        for l in lines:
            self.assertFalse(l.startswith(("AmbientCapabilities=", "CapabilityBoundingSet=", "PrivateUsers=")), l)
        views = [l for l in self.unit("lilith-core-views.service").splitlines() if l and not l.startswith("#")]
        helper = "/usr/bin/python3 -I -B /opt/lilith-core/current/a4/a4_views.py"
        self.assertEqual(views, [
            "[Unit]", "Description=LILITH Core API read-only views (lilith-core, Phase A4)",
            "PartOf=lilith-core-api.service", "[Service]", "Type=oneshot", "RemainAfterExit=yes",
            f"ExecStart={helper} mount --writer lilith --reader lilith-core "
            "--view memories=/home/lilith/.hermes/memories --view productivity=/home/lilith/.hermes/automation/productivity",
            f"ExecStop={helper} umount"])
        self.assertIn("User=lilith-core", lines)
        self.assertIn("NoNewPrivileges=yes", lines)


class Redactor(Tmp):
    """The Core API must not import code from the agent-writable productivity directory once it has its own release."""

    def run_app(self, trusted):
        hermes = self.dir / "hermes"
        prod = hermes / "automation" / "productivity"
        prod.mkdir(parents=True)
        marker = self.dir / "PLANTED"
        (prod / "redact_sensitive.py").write_text(
            f"open({str(marker)!r}, 'w').write('x')\ndef redact_sensitive(v):\n    return v\n", encoding="utf-8")
        safe = self.dir / "release"
        safe.mkdir()
        (safe / "redact_sensitive.py").write_text("def redact_sensitive(v):\n    return v\n", encoding="utf-8")
        env = {**os.environ, "HERMES_HOME": str(hermes), "LILITH_DB_PATH": str(self.dir / "x.db")}
        env.pop("LILITH_REDACTOR_DIR", None)
        if trusted:
            env["LILITH_REDACTOR_DIR"] = str(safe)
        proc = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import app",
                               str(HERE.parent)], env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
        return marker.exists()

    def test_release_redactor_is_used_and_planted_code_never_runs(self):
        self.assertFalse(self.run_app(trusted=True))

    def test_control_without_the_setting_the_old_path_is_used(self):
        self.assertTrue(self.run_app(trusted=False))


@posix_only
class CareerIdentity(Tmp):
    def setUp(self):
        super().setUp()
        sys.path.insert(0, str(CAREER))
        self.addCleanup(lambda: sys.path.remove(str(CAREER)))
        self.ci = load(CAREER / "career_identity.py", "career_identity")

    def test_extractor_is_repointed_to_state_no_database_and_isolated_classifier(self):
        ext = types.SimpleNamespace(DB=Path("/home/lilith/.hermes/lilith-os/data/lilith.db"),
                                    INGEST_STATE=Path("/home/lilith/.hermes/x.json"),
                                    PRIMARY_TOKEN=Path("/p"), SECONDARY_TOKEN=Path("/s"),
                                    HERMES=Path("/home/lilith/.local/bin/hermes"), subprocess=None)
        env = {"STATE_DIRECTORY": str(self.dir), "CREDENTIALS_" + "DIRECTORY": str(self.dir)}
        import gmail_credentials
        real_import = self.ci.importlib.import_module
        with mock.patch.object(self.ci.importlib, "import_module",
                               side_effect=lambda n: ext if n == "career_extractor_v2" else real_import(n)), \
                mock.patch.object(gmail_credentials, "load_config", return_value={"slots": {}}):
            out = self.ci.prepare_extractor(env)
        self.assertEqual(out.DB, self.ci.NO_DATABASE)
        self.assertEqual(out.INGEST_STATE, self.dir / "career_ingest_state.json")
        self.assertEqual(type(out.subprocess).__name__, "IsolatedSubprocess")
        self.assertTrue(callable(out.load_credentials))

    def test_ingest_exits_non_zero_when_it_left_work(self):
        import career_ingest_api
        import career_intake_client
        clean = {"counts": {"classifier_failed": 0}, "fetch_limit_reached": []}
        for result, code in ((clean, 0), (dict(clean, counts={"classifier_failed": 2}), 3),
                             (dict(clean, fetch_limit_reached=["secondary"]), 3)):
            with self.subTest(result=result), \
                    mock.patch.object(self.ci, "prepare_extractor", return_value=None), \
                    mock.patch.object(career_intake_client, "CareerIntakeClient", return_value=None), \
                    mock.patch.object(career_ingest_api, "run", return_value=result), \
                    mock.patch("builtins.print") as printed:
                self.assertEqual(self.ci.ingest({}), code)
                lines = [c.args[0] for c in printed.call_args_list]
                self.assertEqual(any(x.startswith("CAREER INGEST DEGRADED") for x in lines), code == 3)

    def test_state_directory_is_required(self):
        with self.assertRaises(SystemExit):
            self.ci.state_dir({})

    def test_resolver_step_is_skipped_without_its_credential(self):
        self.assertFalse(self.ci.resolver_credential_delivered({}))
        self.assertFalse(self.ci.resolver_credential_delivered({"CREDENTIALS_" + "DIRECTORY": str(self.dir)}))
        (self.dir / "career_resolver_token").write_text("x")
        self.assertTrue(self.ci.resolver_credential_delivered({"CREDENTIALS_" + "DIRECTORY": str(self.dir)}))


if __name__ == "__main__":
    unittest.main()
