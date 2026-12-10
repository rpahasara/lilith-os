#!/usr/bin/env python3
"""Read-only, idmapped views of the two Hermes directories the Core API reads (Phase A4, P4).

The Core API runs as lilith-core but reads two directories that the agent (lilith) owns and keeps rewriting:
~/.hermes/memories and ~/.hermes/automation/productivity. The agent's writers create files 0600 (mkstemp + rename)
and reset modes to 0600, and they create new subdirectories, so a read grant stored on the files (POSIX ACLs) is lost
within minutes. An idmapped bind mount does not depend on the files' metadata: in the view, files owned by the writer
appear owned by the reader, read-only. Nothing on disk changes.

  a4_views.py mount  --writer USER --reader USER --view NAME=DIR [--view NAME=DIR ...] [--root DIR]
  a4_views.py umount [--root DIR]
  a4_views.py status [--root DIR]

mount   (as root, from lilith-core-views.service) creates <root>/<NAME> for each view: a non-recursive, read-only
        bind of DIR, idmapped so that the writer's uid/gid appear as the reader's. Every other id appears as the
        overflow id (nobody). Each view is then made a private mount: a bind of a directory on a shared mount (the
        host's / is shared) joins the source's peer group, so a mount made under DIR later would appear in the view
        and in the service's sandbox. Each view is verified before the service may start: a mount point, read-only,
        idmapped and private (no shared: or master: propagation) in /proc/self/mountinfo, its root owned by the
        reader, and creating a file in it fails. Any failure removes what was mounted and exits non-zero, so the
        service does not start with a missing or wrong view (util-linux leaves a plain bind mounted when attaching the
        idmapping fails; that is detected and removed).
umount  (ExecStop of the views unit) unmounts every view under root and removes the directories. Missing views
        are fine.
status  prints what is mounted under root. Reads only.

<root> (default /run/lilith-core-views) is root:root 0700: nobody but root and the unit's own bind mounts reach the
views. DIR must be a real directory (no symlink in its path) owned by the writer.
"""
from __future__ import annotations

import argparse
import errno
import grp
import json
import os
import pwd
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path("/run/lilith-core-views")
MOUNT = "/usr/bin/mount"
UMOUNT = "/usr/bin/umount"
NAME = re.compile(r"^[a-z][a-z0-9-]{0,31}$")


class ViewError(RuntimeError):
    pass


def _mountinfo() -> dict:
    """mount point -> per-mount options plus propagation tags (shared:N, master:N, ...), from this process's mount
    table (octal escapes decoded). The last entry for a point is the one on top."""
    out = {}
    for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines():
        fields = line.split(" ")
        point = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[4])
        out[point] = set(fields[5].split(",")) | set(fields[6:fields.index("-")])
    return out


def _ids(user: str) -> tuple[int, int]:
    try:
        entry = pwd.getpwnam(user)
    except KeyError as exc:
        raise ViewError(f"no such user: {user}") from exc
    grp.getgrgid(entry.pw_gid)
    return entry.pw_uid, entry.pw_gid


def _root_dir(root: Path) -> None:
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(root)
    if not os.path.isdir(root) or os.path.islink(root) or st.st_uid != 0:
        raise ViewError(f"view root is not a root-owned directory: {root}")
    os.chmod(root, 0o700)


def _unmount(point: Path) -> None:
    while str(point) in _mountinfo():
        subprocess.run([UMOUNT, str(point)], check=True, capture_output=True, text=True)


def _source(path: str, writer_uid: int) -> Path:
    src = Path(path)
    if not src.is_absolute() or os.path.realpath(src) != str(src):
        raise ViewError(f"source must be an absolute path without symlinks: {path}")
    st = os.lstat(src)
    if not os.path.isdir(src) or st.st_uid != writer_uid:
        raise ViewError(f"source is not a directory owned by the writer: {path}")
    return src


def _verify(point: Path, reader_uid: int, reader_gid: int) -> None:
    opts = _mountinfo().get(str(point))
    if opts is None:
        raise ViewError(f"not mounted: {point}")
    if "ro" not in opts or "idmapped" not in opts:
        raise ViewError(f"view is not read-only and idmapped: {point} {sorted(opts)}")
    if any(o.startswith(("shared:", "master:")) for o in opts):
        raise ViewError(f"view is not private (mounts would propagate into it): {point} {sorted(opts)}")
    st = os.stat(point)
    if (st.st_uid, st.st_gid) != (reader_uid, reader_gid):
        raise ViewError(f"view root is not owned by the reader: {point}")
    probe = point / ".a4-views-write-probe"
    try:
        fd = os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as exc:
        if exc.errno != errno.EROFS:
            raise ViewError(f"write probe failed unexpectedly: {exc.strerror}") from exc
    else:
        os.close(fd)
        os.unlink(probe)
        raise ViewError(f"view is writable: {point}")


def mount(writer: str, reader: str, views: list, root: Path = ROOT) -> dict:
    if os.geteuid() != 0:
        raise ViewError("run as root")
    w_uid, w_gid = _ids(writer)
    r_uid, r_gid = _ids(reader)
    pairs = []
    for spec in views:
        name, sep, path = spec.partition("=")
        if not sep or not NAME.match(name) or name in (n for n, _ in pairs):
            raise ViewError(f"bad view: {spec}")
        pairs.append((name, _source(path, w_uid)))
    _root_dir(root)
    idmap = f"u:{w_uid}:{r_uid}:1 g:{w_gid}:{r_gid}:1"
    done = []
    try:
        for name, src in pairs:
            point = root / name
            _unmount(point)                      # a stale view from a crash is replaced, never reused
            point.mkdir(mode=0o700, exist_ok=True)
            if os.path.islink(point) or not os.path.isdir(point):
                raise ViewError(f"view point is not a directory: {point}")
            done.append(point)
            proc = subprocess.run([MOUNT, "--bind", "-o", f"ro,X-mount.idmap={idmap}", str(src), str(point)],
                                  capture_output=True, text=True)
            if proc.returncode != 0:
                raise ViewError(f"mount failed for {name}: {proc.stderr.strip()[-200:]}")
            proc = subprocess.run([MOUNT, "--make-private", str(point)], capture_output=True, text=True)
            if proc.returncode != 0:
                raise ViewError(f"could not make {name} private: {proc.stderr.strip()[-200:]}")
            _verify(point, r_uid, r_gid)
    except BaseException:
        for point in reversed(done):
            try:
                _unmount(point)
                point.rmdir()
            except (OSError, subprocess.CalledProcessError):
                pass
        raise
    return {"mounted": {name: str(root / name) for name, _ in pairs}, "reader": reader, "writer": writer,
            "read_only": True, "idmapped": True}


def umount(root: Path = ROOT) -> dict:
    if os.geteuid() != 0:
        raise ViewError("run as root")
    removed = []
    if root.is_dir() and not root.is_symlink():
        for point in sorted(root.iterdir()):
            _unmount(point)
            if point.is_dir() and not point.is_symlink():
                point.rmdir()
                removed.append(point.name)
        root.rmdir()
    return {"removed": removed}


def status(root: Path = ROOT) -> dict:
    info = _mountinfo()
    return {p: sorted(o & {"ro", "rw", "idmapped"}) for p, o in info.items() if p.startswith(str(root) + "/")}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("mount")
    m.add_argument("--writer", required=True)
    m.add_argument("--reader", required=True)
    m.add_argument("--view", action="append", required=True)
    for p in (m, sub.add_parser("umount"), sub.add_parser("status")):
        p.add_argument("--root", type=Path, default=ROOT)
    args = ap.parse_args(argv)
    try:
        if args.cmd == "mount":
            out = mount(args.writer, args.reader, args.view, args.root)
        elif args.cmd == "umount":
            out = umount(args.root)
        else:
            out = status(args.root)
    except (ViewError, OSError, KeyError, subprocess.CalledProcessError) as exc:
        print(json.dumps({"error": type(exc).__name__, "detail": str(exc)}))
        return 2
    print(json.dumps(out, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
