#!/usr/bin/env python3
"""Root-managed, encrypted backups of the A4 stores, with verification, rotation and a FORGET-safe restore (A4-b1/b2).

Run as root. Built and drilled on DEV with synthetic data; PROD activation is a separate decision (D5).

  a4_backup.py backup  --config CFG [--pre-change NAME]
  a4_backup.py verify  --config CFG [--backup ID]
  a4_backup.py rotate  --config CFG [--now ISO]
  a4_backup.py restore --config CFG --backup ID --store NAME --to PATH --owner USER

Config (root-owned JSON):
  {"out_dir": "/var/backups/lilith-core", "gnupg_home": "/etc/lilith-backup/gnupg",
   "host_key": "<fingerprint>", "owner_key": "<fingerprint>",
   "stores": {"lilith": "/var/lib/lilith-core/lilith.db", "learning": "/var/lib/lilith-learning/cognitive_memory.db"},
   "retention": {"daily": 14, "weekly": 8, "pre_change_days": 30},
   "erasure_ledger": "<path or empty>", "erasure_key": "<path or empty>"}

backup   each store is copied with the SQLite online backup API (consistent without stopping writers) into a root-only
         temporary directory, checked (`integrity_check`), counted, hashed, and encrypted with gpg to two recipients:
         the host key (routine restores and drills) and the owner's offline key (its private half is never on the
         host). The plaintext is removed. A manifest (counts, plaintext and ciphertext SHA-256, the previous
         manifest's hash) is written root 0400 and signed with the host key.
verify   decrypts the newest (or the named) backup into a root-only temporary directory, checks the signature, the
         ciphertext and plaintext hashes and `integrity_check`, then removes the temporary copy.
rotate   keeps the newest `daily` daily and `weekly` weekly (Sunday) backups and pre-change backups younger than
         `pre_change_days`. It removes only expired backup directories this tool wrote, and only the files their
         manifest lists, appending each removal to rotation.log. Live stores are never touched.
restore  decrypts and verifies one store into PATH (which must not exist), owner USER, 0600. It REFUSES when the
         live FORGET ledger has an erasure in progress, or when the restored copy still holds any subject that a
         COMPLETE erasure tombstoned: a backup must never bring erased data back. The operator then re-runs the
         existing FORGET procedure on the restored copy; this tool erases nothing itself. The ledger is never restored
         from a backup: the live ledger is authoritative.

No row content, key material or plaintext path inside the backup is printed.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import pwd
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

GPG = os.environ.get("A4_BACKUP_GPG", "/usr/bin/gpg")
MANIFEST = "manifest.json"
MESSAGE = "gmail.message"   # the tombstone type FORGET uses for source messages


class BackupError(RuntimeError):
    pass


def _now():
    return datetime.now(timezone.utc)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_config(path: Path) -> dict:
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    for key in ("out_dir", "gnupg_home", "host_key", "owner_key", "stores"):
        if not cfg.get(key):
            raise BackupError(f"config: {key} missing")
    cfg.setdefault("retention", {"daily": 14, "weekly": 8, "pre_change_days": 30})
    return cfg


def _gpg(cfg, *args, stdin=None):
    proc = subprocess.run([GPG, "--batch", "--quiet", "--no-tty", "--homedir", cfg["gnupg_home"],
                           "--trust-model", "always", *args], input=stdin, capture_output=True)
    if proc.returncode != 0:
        raise BackupError("gpg failed: " + proc.stderr.decode("utf-8", "replace").strip().splitlines()[-1][:200]
                          if proc.stderr else "gpg failed")
    return proc.stdout


def _tmpdir(cfg) -> Path:
    base = Path(cfg["out_dir"]) / ".tmp"
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(base, 0o700)
    return Path(tempfile.mkdtemp(dir=base))


def _check(path: Path) -> dict:
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        counts = {t: conn.execute('SELECT COUNT(*) FROM "%s"' % t.replace('"', '""')).fetchone()[0] for t in tables}
    finally:
        conn.close()
    return {"integrity": integrity, "counts": counts}


def _manifests(cfg) -> list:
    """(id, manifest) for every backup directory this tool wrote, oldest first."""
    out = []
    root = Path(cfg["out_dir"])
    if not root.is_dir():
        return out
    for d in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")):
        m = d / MANIFEST
        if m.is_file():
            out.append((d.name, json.loads(m.read_text(encoding="utf-8"))))
    return out


def backup(cfg, pre_change=None, now=None) -> dict:
    now = now or _now()
    bid = now.strftime("%Y%m%dT%H%M%SZ") + (f"-pre-{pre_change}" if pre_change else "")
    if pre_change and not all(c.isalnum() or c in "-_" for c in pre_change):
        raise BackupError("pre-change name: letters, digits, - and _ only")
    root = Path(cfg["out_dir"])
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    target = root / bid
    if target.exists():
        raise BackupError(f"backup exists: {bid}")
    previous = _manifests(cfg)
    prev_hash = _sha256(root / previous[-1][0] / MANIFEST) if previous else None
    tmp = _tmpdir(cfg)
    target.mkdir(mode=0o700)
    try:
        stores = {}
        for name, src in sorted(cfg["stores"].items()):
            plain = tmp / f"{name}.db"
            source = sqlite3.connect(f"file:{Path(src).as_posix()}?mode=ro", uri=True, timeout=30)
            dest = sqlite3.connect(plain)
            try:
                source.backup(dest)
            finally:
                dest.close()
                source.close()
            checked = _check(plain)
            if checked["integrity"] != "ok":
                raise BackupError(f"{name}: integrity_check failed on the copy")
            cipher = target / f"{name}.db.gpg"
            _gpg(cfg, "--recipient", cfg["host_key"], "--recipient", cfg["owner_key"], "--output", str(cipher),
                 "--encrypt", str(plain))
            os.chmod(cipher, 0o400)
            stores[name] = {"file": cipher.name, "plain_sha256": _sha256(plain), "cipher_sha256": _sha256(cipher),
                            "counts": checked["counts"]}
            plain.unlink()
        kind = "pre-change" if pre_change else ("weekly" if now.weekday() == 6 else "daily")
        manifest = {"id": bid, "created_at": now.isoformat(timespec="seconds"), "kind": kind, "stores": stores,
                    "recipients": [cfg["host_key"], cfg["owner_key"]], "previous_manifest_sha256": prev_hash}
        mpath = target / MANIFEST
        mpath.write_text(json.dumps(manifest, indent=1, sort_keys=True), encoding="utf-8")
        _gpg(cfg, "--local-user", cfg["host_key"], "--output", str(mpath) + ".sig", "--detach-sign", str(mpath))
        for p in (mpath, Path(str(mpath) + ".sig")):
            os.chmod(p, 0o400)
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return {"backup": bid, "kind": kind, "stores": {k: v["counts"] for k, v in stores.items()}}


def _decrypt_verified(cfg, bid, name, into: Path) -> Path:
    d = Path(cfg["out_dir"]) / bid
    mpath = d / MANIFEST
    _gpg(cfg, "--verify", str(mpath) + ".sig", str(mpath))
    manifest = json.loads(mpath.read_text(encoding="utf-8"))
    entry = manifest["stores"].get(name)
    if entry is None:
        raise BackupError(f"store {name} not in backup {bid}")
    cipher = d / entry["file"]
    if _sha256(cipher) != entry["cipher_sha256"]:
        raise BackupError(f"{name}: ciphertext hash mismatch")
    plain = into / f"{name}.db"
    _gpg(cfg, "--output", str(plain), "--decrypt", str(cipher))
    if _sha256(plain) != entry["plain_sha256"]:
        raise BackupError(f"{name}: plaintext hash mismatch")
    checked = _check(plain)
    if checked["integrity"] != "ok" or checked["counts"] != entry["counts"]:
        raise BackupError(f"{name}: integrity or counts differ from the manifest")
    return plain


def verify(cfg, bid=None) -> dict:
    found = _manifests(cfg)
    if not found:
        raise BackupError("no backups")
    if bid is None:
        bid = found[-1][0]
    manifest = dict(found)[bid]
    # The chain: each manifest names the hash of the one before it.
    ids = [i for i, _ in found]
    pos = ids.index(bid)
    expected_prev = _sha256(Path(cfg["out_dir"]) / ids[pos - 1] / MANIFEST) if pos else None
    prev = manifest.get("previous_manifest_sha256")
    chain_ok = prev == expected_prev or prev in _rotated_predecessors(cfg, bid)
    tmp = _tmpdir(cfg)
    try:
        for name in manifest["stores"]:
            _decrypt_verified(cfg, bid, name, tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return {"verified": bid, "stores": sorted(manifest["stores"]), "chain_ok": bool(chain_ok)}


def _rotated_predecessors(cfg, bid) -> set:
    """Manifest hashes of predecessors of bid that rotation removed (recorded in rotation.log)."""
    log = Path(cfg["out_dir"]) / "rotation.log"
    if not log.is_file():
        return set()
    records = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line]
    return {r["manifest_sha256"] for r in records if r.get("next") == bid}


def rotate(cfg, now=None) -> dict:
    now = now or _now()
    keep_n = cfg["retention"]
    found = _manifests(cfg)
    daily = [i for i, m in found if m["kind"] == "daily"]
    weekly = [i for i, m in found if m["kind"] == "weekly"]
    keep = set(daily[-int(keep_n["daily"]):] if keep_n["daily"] else [])
    keep |= set(weekly[-int(keep_n["weekly"]):] if keep_n["weekly"] else [])
    horizon = now - timedelta(days=int(keep_n["pre_change_days"]))
    keep |= {i for i, m in found if m["kind"] == "pre-change" and datetime.fromisoformat(m["created_at"]) >= horizon}
    if found:
        keep.add(found[-1][0])                         # the newest backup is never removed
    removed = []
    ids = [i for i, _ in found]
    log = Path(cfg["out_dir"]) / "rotation.log"
    for bid, manifest in found:
        if bid in keep:
            continue
        d = Path(cfg["out_dir"]) / bid
        listed = {e["file"] for e in manifest["stores"].values()} | {MANIFEST, MANIFEST + ".sig"}
        present = {p.name for p in d.iterdir()}
        if present - listed:
            continue                                   # something it did not write: leave the directory alone
        nxt = ids[ids.index(bid) + 1] if ids.index(bid) + 1 < len(ids) else None
        record = {"removed": bid, "at": now.isoformat(timespec="seconds"), "kind": manifest["kind"],
                  "manifest_sha256": _sha256(d / MANIFEST), "next": nxt}
        for name in sorted(present):
            os.chmod(d / name, 0o600)
            (d / name).unlink()
        d.rmdir()
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, sort_keys=True) + "\n")
        os.chmod(log, 0o600)
        removed.append(bid)
    return {"kept": sorted(keep), "removed": removed}


def erased_subjects_present(db_path: Path, ledger_path: str, key_path: str) -> int:
    """How many subjects in db_path a COMPLETE erasure tombstoned. Raises when an erasure is still open."""
    if not ledger_path:
        return 0
    key = Path(key_path).read_bytes().strip()
    if len(key) < 32:
        raise BackupError("erasure key too short")
    lines = [json.loads(line) for line in Path(ledger_path).read_text(encoding="utf-8").splitlines() if line] \
        if Path(ledger_path).exists() else []
    finished = {e["erasure_id"] for e in lines if e.get("state") in ("COMPLETE", "ABORTED")}
    if {e["erasure_id"] for e in lines if e.get("state") == "PENDING"} - finished:
        raise BackupError("an erasure is in progress: restore refused")
    tombstones = {t for e in lines if e.get("state") == "COMPLETE" for t in e.get("tombstones", [])}
    if not tombstones:
        return 0
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        found = set()
        if "world_belief" in tables:
            found |= {(a, b) for a, b in conn.execute("SELECT entity_type, entity_id FROM world_belief")}
        if "drafts" in tables:
            found |= {("career.application", t) for (t,) in conn.execute(
                "SELECT target_id FROM drafts WHERE target_type='career.application'")}
        if "job_applications" in tables:
            found |= {("career.application", i) for (i,) in conn.execute("SELECT id FROM job_applications")}
        if "career_activities" in tables:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(career_activities)")}
            if "source_message_id" in cols:
                found |= {(MESSAGE, m) for (m,) in conn.execute(
                    "SELECT source_message_id FROM career_activities WHERE source_message_id IS NOT NULL")}
    finally:
        conn.close()
    marks = {hmac.new(key, ("%s|%s" % (a, b)).encode("utf-8"), hashlib.sha256).hexdigest() for a, b in found}
    return len(marks & tombstones)


def restore(cfg, bid, name, to: Path, owner: str) -> dict:
    if to.exists():
        raise BackupError(f"target exists: {to}")
    tmp = _tmpdir(cfg)
    try:
        plain = _decrypt_verified(cfg, bid, name, tmp)
        hits = erased_subjects_present(plain, cfg.get("erasure_ledger", ""), cfg.get("erasure_key", ""))
        if hits:
            raise BackupError(f"RESTORE_REFUSED: {hits} erased subject(s) present; re-run FORGET on the copy first")
        entry = pwd.getpwnam(owner)
        staged = to.parent / (to.name + ".a4restore")
        shutil.copyfile(plain, staged)
        os.chown(staged, entry.pw_uid, entry.pw_gid)
        os.chmod(staged, 0o600)
        os.replace(staged, to)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return {"restored": str(to), "backup": bid, "store": name, "owner": owner}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for cmd in ("backup", "verify", "rotate", "restore"):
        p = sub.add_parser(cmd)
        p.add_argument("--config", required=True, type=Path)
        if cmd == "backup":
            p.add_argument("--pre-change")
        if cmd in ("verify", "restore"):
            p.add_argument("--backup", required=(cmd == "restore"))
        if cmd == "rotate":
            p.add_argument("--now")
        if cmd == "restore":
            p.add_argument("--store", required=True)
            p.add_argument("--to", required=True, type=Path)
            p.add_argument("--owner", required=True)
    args = ap.parse_args(argv)
    if os.name != "nt" and os.geteuid() != 0:
        print(json.dumps({"error": "run as root"}))
        return 2
    os.umask(0o077)
    try:
        cfg = load_config(args.config)
        if args.cmd == "backup":
            out = backup(cfg, args.pre_change)
        elif args.cmd == "verify":
            out = verify(cfg, args.backup)
        elif args.cmd == "rotate":
            out = rotate(cfg, datetime.fromisoformat(args.now) if args.now else None)
        else:
            out = restore(cfg, args.backup, args.store, args.to, args.owner)
    except (BackupError, sqlite3.Error, OSError, KeyError, ValueError) as exc:
        print(json.dumps({"error": type(exc).__name__, "detail": str(exc)[:300]}))
        return 2
    print(json.dumps(out, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
