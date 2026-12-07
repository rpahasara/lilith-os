#!/usr/bin/env python3
"""Move a SQLite store to its service identity, verified, with the original preserved (Phase A4, v2 §5 / v3 §5).

Run as root, with the store's writers stopped (the operator freezes them first; this tool refuses a held lock).

  a4_db_move.py move     --src PATH --dst PATH --owner USER [--stamp TS]
  a4_db_move.py rollback --src PATH --dst PATH --stamp TS --restore-owner USER
  a4_db_move.py compare  PATH PATH

move:
  1. copies src with the SQLite online backup API into dst + ".a4tmp" (dst's directory must exist and belong to the
     owner or root);
  2. runs `PRAGMA integrity_check` on the copy and compares per-table row counts and a logical-dump SHA-256 with the
     source; any difference stops the move and removes only the temporary copy;
  3. fsyncs, renames the copy to dst, owner:owner 0600;
  4. preserves the original in place: renamed src + ".pre-a4-<TS>", root:root 0400. Nothing is deleted;
  5. occupies src with a root-owned mode-0 directory, so a writer that was missed fails loudly instead of creating a
     new, empty store at the old path (a silent fork of the data).
rollback puts the preserved original back under its own name (owner restore-owner, 0600) and moves dst aside as
dst + ".rolled-back-<TS>" (kept, root 0400). Writes made after the move must be exported first (writers are frozen,
so that window is minutes).

The journal mode is kept as it is (the design keeps `delete`). Prints one JSON summary; no row content is printed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pwd
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path


class MoveError(RuntimeError):
    pass


def _ro(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise MoveError(f"missing: {path}")
    return sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=1.0)


def fingerprint(path: Path) -> dict:
    """integrity, per-table counts and the logical-dump hash of a store. Reads only."""
    conn = _ro(path)
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        counts = {t: conn.execute('SELECT COUNT(*) FROM "%s"' % t.replace('"', '""')).fetchone()[0] for t in tables}
        digest = hashlib.sha256()
        for line in conn.iterdump():
            digest.update(line.encode("utf-8"))
            digest.update(b"\n")
        journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        conn.close()
    return {"integrity": integrity, "counts": counts, "dump_sha256": digest.hexdigest(), "journal_mode": journal}


def _not_locked(path: Path) -> None:
    """A writer that still holds the store would make the copy stale: refuse."""
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=rw", uri=True, timeout=0.5)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("ROLLBACK")
    except sqlite3.OperationalError as exc:
        raise MoveError("store is locked: stop its writers first") from exc
    finally:
        conn.close()


def _fsync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _chown(path: Path, user: str, mode: int) -> None:
    entry = pwd.getpwnam(user)
    os.chown(path, entry.pw_uid, entry.pw_gid)
    os.chmod(path, mode)


def move(src: Path, dst: Path, owner: str, stamp: str) -> dict:
    if os.geteuid() != 0:
        raise MoveError("run as root")
    if dst.exists():
        raise MoveError(f"destination exists: {dst}")
    for side in ("-wal", "-journal"):
        if Path(str(src) + side).exists() and Path(str(src) + side).stat().st_size:
            raise MoveError(f"source has a non-empty {side} file: stop its writers first")
    _not_locked(src)
    before = fingerprint(src)
    if before["integrity"] != "ok":
        raise MoveError("source integrity_check failed")
    tmp = Path(str(dst) + ".a4tmp")
    try:
        source = _ro(src)
        target = sqlite3.connect(tmp)
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
        after = fingerprint(tmp)
        if (after["integrity"], after["counts"], after["dump_sha256"]) != ("ok", before["counts"], before["dump_sha256"]):
            raise MoveError("verification failed: copy differs from source")
        if after["journal_mode"] != before["journal_mode"]:
            conn = sqlite3.connect(tmp)
            conn.execute(f"PRAGMA journal_mode={before['journal_mode']}")
            conn.close()
        _fsync(tmp)
        _chown(tmp, owner, 0o600)
        os.replace(tmp, dst)
    except BaseException:
        if tmp.exists():
            tmp.unlink()
        raise
    preserved = Path(f"{src}.pre-a4-{stamp}")
    os.replace(src, preserved)
    os.chown(preserved, 0, 0)
    os.chmod(preserved, 0o400)
    _occupy(src)
    return {"moved": str(dst), "owner": owner, "preserved": str(preserved), "placeholder": str(src),
            "counts": before["counts"], "dump_sha256": before["dump_sha256"], "journal_mode": before["journal_mode"]}


def _occupy(src: Path) -> None:
    """Keep the old path taken: a root-owned, mode-0 directory. A writer nobody knew about then fails loudly
    ("unable to open database file") instead of sqlite3.connect() silently creating an empty store there."""
    src.mkdir(mode=0)
    os.chown(src, 0, 0)
    os.chmod(src, 0)


def _vacate(src: Path) -> None:
    """Remove the placeholder before a rollback; anything else at the old path is refused."""
    if src.is_symlink() or not src.is_dir():
        return
    if src.lstat().st_uid not in (0, os.getuid()):  # run as root, only a root-owned placeholder is accepted
        raise MoveError(f"source path is occupied by something other than the move placeholder: {src}")
    os.chmod(src, 0o700)
    if any(src.iterdir()):
        os.chmod(src, 0)
        raise MoveError(f"source path is occupied by something other than the move placeholder: {src}")
    src.rmdir()


def rollback(src: Path, dst: Path, stamp: str, restore_owner: str) -> dict:
    if os.geteuid() != 0:
        raise MoveError("run as root")
    preserved = Path(f"{src}.pre-a4-{stamp}")
    if not preserved.is_file():
        raise MoveError(f"no preserved original: {preserved}")
    _vacate(src)
    if src.exists():
        raise MoveError(f"source path is occupied: {src}")
    aside = None
    if dst.exists():
        aside = Path(f"{dst}.rolled-back-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}")
        os.replace(dst, aside)
        os.chown(aside, 0, 0)
        os.chmod(aside, 0o400)
    os.replace(preserved, src)
    _chown(src, restore_owner, 0o600)
    return {"restored": str(src), "owner": restore_owner, "set_aside": str(aside) if aside else None,
            "dump_sha256": fingerprint(src)["dump_sha256"]}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("move")
    m.add_argument("--src", required=True, type=Path)
    m.add_argument("--dst", required=True, type=Path)
    m.add_argument("--owner", required=True)
    m.add_argument("--stamp", default=datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
    r = sub.add_parser("rollback")
    r.add_argument("--src", required=True, type=Path)
    r.add_argument("--dst", required=True, type=Path)
    r.add_argument("--stamp", required=True)
    r.add_argument("--restore-owner", required=True)
    c = sub.add_parser("compare")
    c.add_argument("a", type=Path)
    c.add_argument("b", type=Path)
    args = ap.parse_args(argv)
    try:
        if args.cmd == "move":
            out = move(args.src, args.dst, args.owner, args.stamp)
        elif args.cmd == "rollback":
            out = rollback(args.src, args.dst, args.stamp, args.restore_owner)
        else:
            a, b = fingerprint(args.a), fingerprint(args.b)
            out = {"equal": (a["counts"], a["dump_sha256"]) == (b["counts"], b["dump_sha256"]),
                   "integrity": [a["integrity"], b["integrity"]]}
    except (MoveError, sqlite3.Error, KeyError, OSError) as exc:
        print(json.dumps({"error": type(exc).__name__, "detail": str(exc)}))
        return 2
    print(json.dumps(out, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
