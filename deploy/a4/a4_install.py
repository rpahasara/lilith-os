#!/usr/bin/env python3
"""Phase A4 install steps for the service identities. Run as root. Each subcommand is one reviewable step.

  a4_install.py identities
  a4_install.py release    --identity ID --tree REPO --sha SHA40 [--module FILE ...]
  a4_install.py verify     --identity ID
  a4_install.py flip       --identity ID --sha SHA40
  a4_install.py acl        --user USER --path DIR [--path DIR ...]
  a4_install.py credential --identity ID --name NAME           (DEV: synthetic credentials only)
  a4_install.py units      --src DIR [--dest /etc/systemd/system]

identities  creates the system users lilith-core, lilith-career and lilith-learning (no home, no login shell, own
            group). Existing users are left as they are.
release     copies exactly the identity's files from a checked-out tree at SHA into /opt/<id>/releases/<sha>/,
            root:root, directories 0755, files 0644, writes MANIFEST.sha256, verifies it and flips
            /opt/<id>/current atomically. The previous release stays for rollback (`flip` back to it). The service
            can then neither modify its own code nor can the agent (A1 P14).
acl         grants USER read access to DIR and everything under it (directories r-x, files r--) and sets a default
            ACL so files created later are readable too. Only read is granted. Written as POSIX ACL extended
            attributes directly, so no extra package is needed.
credential  writes 32 random bytes (base64url) to /etc/credstore/<id>/<name>, root 0600, and prints only a 12-hex
            fingerprint. For DEV synthetic runs; PROD issuance is a separately approved step (A4 v3 §9).
units       installs the unit files and drop-ins from DIR and runs daemon-reload. It enables and starts nothing.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import pwd
import secrets
import shutil
import stat
import struct
import subprocess
import sys
from pathlib import Path

IDENTITIES = ("lilith-core", "lilith-career", "lilith-learning")
OPT = Path(os.environ.get("A4_OPT_ROOT", "/opt"))
CREDSTORE = Path(os.environ.get("A4_CREDSTORE", "/etc/credstore"))
BACKUP_DIRS = (Path("/var/backups/lilith-core"), Path("/etc/lilith-backup"), Path("/etc/lilith-backup/gnupg"))
# Installed modules that are not in the repository and that an identity imports. Copied from the running install
# (reviewed first) into the release, so nothing is ever imported from the agent's home.
MODULES = {"lilith-core": ("core-api", ("redact_sensitive.py",)),
           "lilith-career": ("career", ("career_extractor_v2.py", "entity_resolver.py", "redact_sensitive.py")),
           "lilith-learning": ("learning", ())}

# identity -> [(source path in the tree, or glob, destination directory in the release)]
RELEASE_FILES = {
    "lilith-core": [("services/core-api/app.py", "core-api"), ("services/core-api/lilith_memory/*.py",
                                                                  "core-api/lilith_memory"),
                    ("deploy/a4/a4_backup.py", "a4"), ("deploy/a4/a4_db_move.py", "a4")],
    "lilith-career": [("deploy/prod/career/*.py", "career")],
    "lilith-learning": [("deploy/dev/learning/*.py", "learning"), ("deploy/prod/lilith_router/*.py", "lilith_router"),
                        ("deploy/prod/lilith_router/router.yaml", "lilith_router")],
}


class InstallError(RuntimeError):
    pass


def _root():
    if os.geteuid() != 0:
        raise InstallError("run as root")


def _run(*cmd):
    proc = subprocess.run(list(cmd), capture_output=True, text=True)
    if proc.returncode != 0:
        raise InstallError(f"{cmd[0]} failed: {proc.stderr.strip()[:200]}")
    return proc.stdout


def identities() -> dict:
    _root()
    made = []
    for name in IDENTITIES:
        try:
            pwd.getpwnam(name)
            continue
        except KeyError:
            pass
        _run("useradd", "--system", "--user-group", "--no-create-home", "--home-dir", "/nonexistent",
             "--shell", "/usr/sbin/nologin", "--comment", f"LILITH {name} (A4)", name)
        made.append(name)
    return {"created": made, "present": [n for n in IDENTITIES if n not in made]}


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def release(identity: str, tree: Path, sha: str, modules=()) -> dict:
    _root()
    if identity not in RELEASE_FILES:
        raise InstallError("unknown identity")
    if len(sha) != 40 or any(c not in "0123456789abcdef" for c in sha):
        raise InstallError("sha must be 40 lowercase hex")
    base = OPT / identity / "releases"
    target = base / sha
    if target.exists():
        raise InstallError(f"release exists: {target}")
    staged = base / (sha + ".staging")
    if staged.exists():
        shutil.rmtree(staged)
    files = []
    for pattern, dest in RELEASE_FILES[identity]:
        matches = sorted(tree.glob(pattern))
        if not matches:
            raise InstallError(f"nothing matches {pattern}")
        files += [(m, Path(dest) / m.name) for m in matches if m.is_file() and not m.name.startswith("test_")]
    dest, required = MODULES[identity]
    given = {Path(m).name: Path(m) for m in modules}
    if set(given) != set(required):
        raise InstallError(f"{identity} needs exactly --module {', '.join(required) or '(none)'}")
    files += [(given[name], Path(dest) / name) for name in required]
    os.makedirs(base, mode=0o755, exist_ok=True)
    for d in (OPT / identity, base):
        os.chown(d, 0, 0)
        os.chmod(d, 0o755)
    manifest = []
    try:
        for src, rel in files:
            if src.is_symlink() or not src.is_file():
                raise InstallError(f"not a regular file: {src}")
            out = staged / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, out)
            manifest.append((_sha256(out), rel.as_posix()))
        (staged / "MANIFEST.sha256").write_text("".join(f"{h}  {p}\n" for h, p in sorted(manifest, key=lambda x: x[1])),
                                                encoding="utf-8")
        (staged / "SOURCE").write_text(json.dumps({"identity": identity, "sha": sha}) + "\n", encoding="utf-8")
        for dirpath, dirnames, filenames in os.walk(staged):
            os.chown(dirpath, 0, 0)
            os.chmod(dirpath, 0o755)
            for f in filenames:
                p = os.path.join(dirpath, f)
                os.chown(p, 0, 0)
                os.chmod(p, 0o644)
        os.rename(staged, target)
    except BaseException:
        shutil.rmtree(staged, ignore_errors=True)
        raise
    verify(identity, target)
    flip(identity, sha)
    return {"identity": identity, "release": str(target), "files": len(manifest)}


def verify(identity: str, target: Path | None = None) -> dict:
    target = target or (OPT / identity / "current").resolve()
    lines = (target / "MANIFEST.sha256").read_text(encoding="utf-8").splitlines()
    listed = set()
    for line in lines:
        digest, rel = line.split("  ", 1)
        p = target / rel
        st = p.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022:
            raise InstallError(f"not root-owned read-only: {rel}")
        if _sha256(p) != digest:
            raise InstallError(f"hash mismatch: {rel}")
        listed.add(rel)
    present = {Path(dp, f).relative_to(target).as_posix() for dp, _d, fs in os.walk(target) for f in fs}
    extra = present - listed - {"MANIFEST.sha256", "SOURCE"}
    if extra:
        raise InstallError(f"unlisted files in release: {sorted(extra)[:5]}")
    for dp, _d, _f in os.walk(target):
        st = os.lstat(dp)
        if st.st_uid != 0 or st.st_mode & 0o022:
            raise InstallError(f"directory not root-owned read-only: {dp}")
    return {"identity": identity, "verified": str(target), "files": len(listed)}


def flip(identity: str, sha: str) -> dict:
    _root()
    target = OPT / identity / "releases" / sha
    if not target.is_dir():
        raise InstallError(f"no release {sha}")
    link = OPT / identity / "current"
    tmp = OPT / identity / ".current.tmp"
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    os.symlink(target, tmp)
    os.replace(tmp, link)
    return {"identity": identity, "current": sha}


# POSIX ACL xattr (version 2): little-endian header u32 version, then entries (u16 tag, u16 perm, u32 id).
_ACL_USER_OBJ, _ACL_USER, _ACL_GROUP_OBJ, _ACL_MASK, _ACL_OTHER = 0x01, 0x02, 0x04, 0x10, 0x20
_UNDEFINED = 0xFFFFFFFF


def _acl_blob(mode: int, uid: int, perm: int) -> bytes:
    owner, group, other = (mode >> 6) & 7, (mode >> 3) & 7, mode & 7
    entries = [(_ACL_USER_OBJ, owner, _UNDEFINED), (_ACL_USER, perm, uid), (_ACL_GROUP_OBJ, group, _UNDEFINED),
               (_ACL_MASK, group | perm, _UNDEFINED), (_ACL_OTHER, other, _UNDEFINED)]
    return struct.pack("<I", 2) + b"".join(struct.pack("<HHI", t, p, i) for t, p, i in entries)


def acl(user: str, paths: list) -> dict:
    _root()
    uid = pwd.getpwnam(user).pw_uid
    count = 0
    for top in paths:
        top = Path(top)
        if not top.is_dir() or top.is_symlink():
            raise InstallError(f"not a directory: {top}")
        for dirpath, dirnames, filenames in os.walk(top, followlinks=False):
            dmode = os.lstat(dirpath).st_mode & 0o777
            os.setxattr(dirpath, "system.posix_acl_access", _acl_blob(dmode, uid, 5))
            os.setxattr(dirpath, "system.posix_acl_default", _acl_blob(dmode & 0o700, uid, 4))
            count += 1
            for f in filenames:
                p = os.path.join(dirpath, f)
                st = os.lstat(p)
                if stat.S_ISREG(st.st_mode):
                    os.setxattr(p, "system.posix_acl_access", _acl_blob(st.st_mode & 0o777, uid, 4))
                    count += 1
    return {"user": user, "read_granted_entries": count}


def credential(identity: str, name: str) -> dict:
    _root()
    if not name.replace("_", "").isalnum():
        raise InstallError("credential name: letters, digits and _ only")
    d = CREDSTORE / identity
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chown(d, 0, 0)
    os.chmod(d, 0o700)
    path = d / name
    if path.exists():
        raise InstallError(f"credential exists: {path} (rotation is a separate step)")
    value = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii").rstrip("=")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(value)
    return {"identity": identity, "name": name, "fingerprint": hashlib.sha256(value.encode()).hexdigest()[:12]}


def units(src: Path, dest: Path) -> dict:
    _root()
    installed = []
    for p in sorted(src.rglob("*")):
        if p.is_file() and (p.suffix in (".service", ".timer") or p.parent.name.endswith(".d")):
            rel = p.relative_to(src)
            out = dest / rel
            out.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            shutil.copyfile(p, out)
            os.chown(out, 0, 0)
            os.chmod(out, 0o644)
            installed.append(rel.as_posix())
    # ProtectSystem=strict units fail namespace setup when a ReadWritePaths= target is missing: create the backup
    # directory (root-only) with the units that write to it.
    for d in BACKUP_DIRS:
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chown(d, 0, 0)
        os.chmod(d, 0o700)
    _run("systemctl", "daemon-reload")
    return {"installed": installed, "directories": [str(d) for d in BACKUP_DIRS]}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("identities")
    r = sub.add_parser("release")
    r.add_argument("--identity", required=True, choices=IDENTITIES)
    r.add_argument("--tree", required=True, type=Path)
    r.add_argument("--sha", required=True)
    r.add_argument("--module", action="append", default=[], type=Path)
    v = sub.add_parser("verify")
    v.add_argument("--identity", required=True, choices=IDENTITIES)
    f = sub.add_parser("flip")
    f.add_argument("--identity", required=True, choices=IDENTITIES)
    f.add_argument("--sha", required=True)
    a = sub.add_parser("acl")
    a.add_argument("--user", required=True)
    a.add_argument("--path", required=True, action="append")
    c = sub.add_parser("credential")
    c.add_argument("--identity", required=True)
    c.add_argument("--name", required=True)
    u = sub.add_parser("units")
    u.add_argument("--src", required=True, type=Path)
    u.add_argument("--dest", default=Path("/etc/systemd/system"), type=Path)
    args = ap.parse_args(argv)
    try:
        if args.cmd == "identities":
            out = identities()
        elif args.cmd == "release":
            out = release(args.identity, args.tree, args.sha, args.module)
        elif args.cmd == "verify":
            out = verify(args.identity)
        elif args.cmd == "flip":
            out = flip(args.identity, args.sha)
        elif args.cmd == "acl":
            out = acl(args.user, args.path)
        elif args.cmd == "credential":
            out = credential(args.identity, args.name)
        else:
            out = units(args.src, args.dest)
    except (InstallError, OSError, KeyError) as exc:
        print(json.dumps({"error": type(exc).__name__, "detail": str(exc)[:300]}))
        return 2
    print(json.dumps(out, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
