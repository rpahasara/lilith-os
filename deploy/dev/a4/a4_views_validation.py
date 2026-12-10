#!/usr/bin/env python3
"""A4-P4 read-only idmapped views: synthetic validation on a systemd host. Run as root; never on PROD.

  python3 a4_views_validation.py run --tree DIR --sha SHA40 --venv DIR [--out DIR] [--keep]

Needs a host where root may create idmapped mounts (systemd as PID 1, not a user-namespaced container such as
lilith-dev, where attaching the idmapping is refused). Everything is synthetic: a writer user `a4v-writer` with a
synthetic Hermes home, synthetic memories and productivity state, and a synthetic lilith.db. It runs the real Core
API (from a root-owned lilith-core release of the tree) with the real unit file deploy/a4/units/lilith-core-api.service
and its sandbox, and the real views unit lilith-core-views.service; runtime drop-ins only point the views at the
synthetic home and the API at another port.

  R  the replaced ACL design fails once the writers run (reproduced on a scratch copy);
  V  the views: read access through the real API and as lilith-core inside the API's own mount namespace, after
     every writer pattern (Hermes atomic replace, 0600 creation, mode resets, new 0700 directories, repeated agenda
     and meeting-prep writes); nothing can be modified through a view; symlinks and nested mounts expose nothing;
     the writers keep their access and no metadata changes on disk;
  K  DEV acceptance K01/K02/K03/I04/P01 repeated with writer activity between the checks;
  S  restart, crash restart, a stale plain bind replaced, refusal to start without a correct view, rollback (stop
     and disable) and reactivation.

Results go to OUT/results.json (root 0600; no secret values). Everything it created is removed unless --keep.
"""
from __future__ import annotations

import argparse
import errno
import importlib.util
import json
import os
import pwd
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

WRITER = "a4v-writer"
READER = "lilith-core"
HOME = Path("/home/a4v-writer")
H = HOME / ".hermes"
MEM = H / "memories"
PROD = H / "automation/productivity"
VIEWS = Path("/run/lilith-core-views")
IN_NS = Path("/run/lilith-core/hermes-view")
UNIT = "lilith-core-api.service"
VIEWS_UNIT = "lilith-core-views.service"
PORT = 18790
SECRET = "TEST_ONLY_SECRET_MUST_NOT_LEAK"
OUT = Path("/var/tmp/a4v-out")
RESULTS: list = []


def check(cid, name, ok, detail=""):
    RESULTS.append({"id": cid, "name": name, "ok": bool(ok), "detail": detail})
    print(("PASS " if ok else "FAIL ") + cid + " " + name + (f" {detail}" if detail != "" else ""), flush=True)
    return ok


def sh(*cmd, check=True, **kw):
    return subprocess.run([str(c) for c in cmd], check=check, capture_output=True, text=True, **kw)


def ids(user):
    e = pwd.getpwnam(user)
    return e.pw_uid, e.pw_gid


def as_writer(code: str, *args):
    """Run Python as the writer (the agent's own write patterns). Raises if the writer cannot write."""
    uid, gid = ids(WRITER)
    proc = sh("setpriv", f"--reuid={uid}", f"--regid={gid}", "--clear-groups", "--", sys.executable, "-I", "-c",
              "import os, sys, json, tempfile\nfrom pathlib import Path\nos.umask(0o022)\n" + code, *args, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"writer failed: {proc.stderr.strip()[-300:]}")
    return proc.stdout


# The writers' patterns, copied from the installed code they stand for.
HERMES_ATOMIC = """p = Path(sys.argv[1]); fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix='.mem_', suffix='.tmp')
with os.fdopen(fd, 'w') as f: f.write(sys.argv[2]); f.flush(); os.fsync(f.fileno())
os.replace(tmp, p)"""                                                    # hermes utils.atomic_write_text
SAVE_JSON_0600 = """p = Path(sys.argv[1]); tmp = p.with_suffix(p.suffix + '.tmp')
tmp.write_text(sys.argv[2], encoding='utf-8'); tmp.replace(p); p.chmod(0o600)"""   # productivity save_json / agenda
CREATE_0600 = """fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600); os.write(fd, sys.argv[2].encode()); os.close(fd)"""
MKDIR_0700_CREATE = """d = Path(sys.argv[1]); d.mkdir(mode=0o700); os.chmod(d, 0o700)
fd = os.open(str(d / 'x.md'), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600); os.write(fd, sys.argv[2].encode()); os.close(fd)"""
BRIEF_NEW_DIR = """d = Path(sys.argv[1]); d.mkdir(mode=0o700, parents=True, exist_ok=True); os.chmod(d, 0o700)
p = d / sys.argv[2]; tmp = p.with_suffix('.tmp'); tmp.write_text(sys.argv[3], encoding='utf-8'); tmp.replace(p)"""


def api_pid():
    return sh("systemctl", "show", "-p", "MainPID", "--value", UNIT).stdout.strip()


def in_ns(op: str, path: str, *extra):
    """One file operation as lilith-core inside the running API's mount namespace. Returns 'OK' or the errno name."""
    uid, gid = ids(READER)
    code = ("import os, sys\nop, p = sys.argv[1], sys.argv[2]\ntry:\n"
            " if op == 'read': open(p, 'rb').read()\n"
            " elif op == 'list': os.listdir(p)\n"
            " elif op == 'create': os.close(os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))\n"
            " elif op == 'write': open(p, 'ab').write(b'x')\n"
            " elif op == 'delete': os.unlink(p)\n"
            " elif op == 'rename': os.rename(p, sys.argv[3])\n"
            " elif op == 'chmod': os.chmod(p, 0o644)\n"
            " elif op == 'chown': os.chown(p, os.getuid(), os.getgid())\n"
            " elif op == 'mkdir': os.mkdir(p)\n"
            " elif op == 'symlink': os.symlink('/etc/hostname', p)\n"
            " elif op == 'hardlink': os.link(p, sys.argv[3])\n"
            " elif op == 'utime': os.utime(p, (0, 0))\n"
            " print('OK')\nexcept OSError as e:\n print(__import__('errno').errorcode.get(e.errno, str(e.errno)))\n")
    proc = sh("nsenter", "-t", api_pid(), "-m", "--", "setpriv", f"--reuid={uid}", f"--regid={gid}", "--clear-groups",
              "--no-new-privs", "--", "/usr/bin/python3", "-I", "-c", code, op, path, *extra, check=False)
    return proc.stdout.strip() or proc.stderr.strip()[-120:]


def ns_read(path: str):
    uid, gid = ids(READER)
    proc = sh("nsenter", "-t", api_pid(), "-m", "--", "setpriv", f"--reuid={uid}", f"--regid={gid}", "--clear-groups",
              "--no-new-privs", "--", "/usr/bin/cat", path, check=False)
    return proc.stdout if proc.returncode == 0 else None


def http(path, token):
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", headers={"x-lilith-os-read": token})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except OSError:
        return 0, ""


def wait_health(up=True, tries=60):
    for _ in range(tries):
        try:
            with socket.create_connection(("127.0.0.1", PORT), timeout=1):
                if up:
                    return True
        except OSError:
            if not up:
                return True
        time.sleep(0.5)
    return False


def views_invocation():
    return sh("systemctl", "show", "-p", "InvocationID", "--value", VIEWS_UNIT).stdout.strip()


def stop_api(*verb):
    """Stop (or disable --now) the API and wait for the views unit's propagated stop to finish."""
    sh("systemctl", *(verb or ("stop",)), UNIT)
    for _ in range(40):
        if sh("systemctl", "is-active", VIEWS_UNIT, check=False).stdout.strip() in ("inactive", "failed"):
            return True
        time.sleep(0.25)
    return False


def views_state():
    out = {}
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        f = line.split(" ")
        if f[4].startswith(str(VIEWS) + "/"):
            out[f[4]] = sorted(set(f[5].split(",")) & {"ro", "rw", "idmapped"}) + [
                t.split(":")[0] for t in f[6:f.index("-")] if t.startswith(("shared:", "master:"))]
    return out


def acl_entries_on_disk():
    n = 0
    for top in (MEM, PROD):
        for dirpath, dirnames, filenames in os.walk(top):
            for p in [dirpath] + [os.path.join(dirpath, f) for f in filenames]:
                for attr in ("system.posix_acl_access", "system.posix_acl_default"):
                    try:
                        os.getxattr(p, attr, follow_symlinks=False)
                        n += 1
                    except OSError:
                        pass
    return n


# ---------------------------------------------------------------------------------------------------------- setup

def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def setup(tree: Path, sha: str, venv: Path, made: dict):
    a4 = ["/usr/bin/python3", "-I", "-B", str(tree / "deploy/a4/a4_install.py")]
    made["identities"] = [u for u in ("lilith-core", "lilith-career", "lilith-learning") if not _exists(u)]
    sh(*a4, "identities")
    if not _exists(WRITER):
        sh("useradd", "--system", "--no-create-home", "--shell", "/usr/sbin/nologin", "--home-dir", HOME, WRITER)
        made["writer"] = True
    uid, gid = ids(WRITER)
    for d in (HOME, H, MEM, MEM / "decisions", PROD, PROD / "state", PROD / "followups"):
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chown(d, uid, gid)
        os.chmod(d, 0o700)

    def put(p, text, mode=0o600):
        p.write_text(text, encoding="utf-8")
        os.chown(p, uid, gid)
        os.chmod(p, mode)
    put(MEM / "MEMORY.md", "TEST_ONLY curated entry one\n§\nTEST_ONLY curated entry two\n")
    put(MEM / "USER.md", "TEST_ONLY owner profile v0\n")
    put(MEM / "decisions/README.md", "# Decisions\nTEST_ONLY decision\n")
    put(PROD / "state/agenda.json", json.dumps({"generated_at": "agenda-v0", "events": []}))
    put(PROD / "state/meeting_prep_state.json", json.dumps({"prepared_event_ids": []}))
    put(PROD / "followups/followups.json", json.dumps({"items": []}))
    shutil.copyfile(tree / "integrations/hermes/history/prod/hermes-home/automation/productivity/redact_sensitive.py",
                    PROD / "redact_sensitive.py")
    os.chown(PROD / "redact_sensitive.py", uid, gid)
    put(H / ".env", f"TEST_ONLY_HERMES={SECRET}\n")
    put(H / "google_token.json", json.dumps({"refresh_token": SECRET}))
    # Links the agent could plant to reach files outside the views; and a nested mount inside one.
    for name, target in (("leak-rel.md", "../.env"), ("leak-abs.md", str(H / ".env")),
                         ("leak-api-env.md", "/etc/lilith-core/api.env"), ("leak-shadow.md", "/etc/shadow")):
        os.symlink(target, MEM / name)
        os.chown(MEM / name, uid, gid, follow_symlinks=False)
    (MEM / "nested").mkdir(mode=0o700)
    os.chown(MEM / "nested", uid, gid)
    sh("mount", "-t", "tmpfs", "-o", "size=1m,mode=0755", "a4v-nested", MEM / "nested")
    (MEM / "nested/secret.md").write_text(f"{SECRET} nested\n")
    made["nested"] = True
    # Root-owned release, venv copied as P4 does, synthetic env and database.
    sh(*a4, "release", "--identity", "lilith-core", "--tree", tree, "--sha", sha, "--module", PROD / "redact_sensitive.py")
    if not Path("/opt/lilith-core/venv").exists():
        sh("cp", "-a", venv, "/opt/lilith-core/venv")
        sh("chown", "-R", "root:root", "/opt/lilith-core/venv")
        sh("chmod", "-R", "a+rX,go-w", "/opt/lilith-core/venv")
    tokens = {"read": "TEST_ONLY_read_" + os.urandom(12).hex(), "write": "TEST_ONLY_write_" + os.urandom(12).hex()}
    Path("/etc/lilith-core").mkdir(mode=0o700, exist_ok=True)
    env = Path("/etc/lilith-core/api.env")
    env.write_text(f"LILITH_OS_READ_AUTH=enforced\nLILITH_OS_READ_TOKEN={tokens['read']}\nLILITH_OS_WRITE_AUTH=enforced\n"
                   f"LILITH_OS_WRITE_TOKEN={tokens['write']}\nLILITH_OS_FOCUS_READ_ONLY=1\nLILITH_OS_TRUST_LOOPBACK=observe\n")
    os.chmod(env, 0o600)
    c_uid, c_gid = ids(READER)
    Path("/var/lib/lilith-core").mkdir(mode=0o700, exist_ok=True)
    os.chown("/var/lib/lilith-core", c_uid, c_gid)
    harness = load(tree / "deploy/dev/a4/a4_dev_acceptance.py", "a4_dev_acceptance")
    conn = sqlite3.connect("/var/lib/lilith-core/lilith.db")
    conn.executescript(harness.synthetic_schema(tree))
    conn.close()
    os.chown("/var/lib/lilith-core/lilith.db", c_uid, c_gid)
    os.chmod("/var/lib/lilith-core/lilith.db", 0o600)
    # The real unit; the runtime drop-in only points the views at the synthetic home and the API at another port.
    shutil.copyfile(tree / "deploy/a4/units" / UNIT, Path("/etc/systemd/system") / UNIT)
    shutil.copyfile(tree / "deploy/a4/units" / VIEWS_UNIT, Path("/etc/systemd/system") / VIEWS_UNIT)
    helper = "/usr/bin/python3 -I -B /opt/lilith-core/current/a4/a4_views.py"
    vdrop = Path("/run/systemd/system") / (VIEWS_UNIT + ".d")
    vdrop.mkdir(parents=True, exist_ok=True)
    (vdrop / "a4v.conf").write_text(
        "[Service]\nExecStart=\n"
        f"ExecStart={helper} mount --writer {WRITER} --reader {READER} --view memories={MEM} --view productivity={PROD}\n")
    dropin = Path("/run/systemd/system") / (UNIT + ".d")
    dropin.mkdir(parents=True, exist_ok=True)
    (dropin / "a4v.conf").write_text(
        "[Service]\nExecStart=\nExecStart=/opt/lilith-core/venv/bin/python -I -B -m uvicorn --app-dir /opt/lilith-core/current/"
        f"core-api app:app --host 127.0.0.1 --port {PORT}\n")
    sh("systemctl", "daemon-reload")
    return tokens, harness


def _exists(user):
    try:
        pwd.getpwnam(user)
        return True
    except KeyError:
        return False


# ------------------------------------------------------------------------------------------- R: ACL reproduction

def legacy_acl_blob(mode, uid, perm):
    owner, group, other = (mode >> 6) & 7, (mode >> 3) & 7, mode & 7
    entries = [(0x01, owner, 0xFFFFFFFF), (0x02, perm, uid), (0x04, group, 0xFFFFFFFF), (0x10, group | perm, 0xFFFFFFFF),
               (0x20, other, 0xFFFFFFFF)]
    return struct.pack("<I", 2) + b"".join(struct.pack("<HHI", t, p, i) for t, p, i in entries)


def reproduce_acl():
    """The removed `a4_install.py acl` grant (same xattrs), on a scratch copy, then the writers' own patterns."""
    uid, gid = ids(WRITER)
    c_uid, c_gid = ids(READER)
    d = Path(tempfile.mkdtemp(prefix="a4v-acl-", dir="/var/tmp"))
    os.chown(d, uid, gid)
    (d / "state").mkdir(mode=0o700)
    os.chown(d / "state", uid, gid)
    for p in (d / "MEMORY.md", d / "state/agenda.json"):
        p.write_text("v0")
        os.chown(p, uid, gid)
        os.chmod(p, 0o600)
    for dirpath, _dirs, files in os.walk(d):
        dmode = os.lstat(dirpath).st_mode & 0o777
        os.setxattr(dirpath, "system.posix_acl_access", legacy_acl_blob(dmode, c_uid, 5))
        os.setxattr(dirpath, "system.posix_acl_default", legacy_acl_blob(dmode & 0o700, c_uid, 4))
        for f in files:
            p = os.path.join(dirpath, f)
            os.setxattr(p, "system.posix_acl_access", legacy_acl_blob(os.lstat(p).st_mode & 0o777, c_uid, 4))

    def reads(p):
        return sh("setpriv", f"--reuid={c_uid}", f"--regid={c_gid}", "--clear-groups", "--", "/usr/bin/cat", p,
                  check=False).returncode == 0
    before = reads(d / "MEMORY.md") and reads(d / "state/agenda.json")
    as_writer(HERMES_ATOMIC, str(d / "MEMORY.md"), "v1")
    as_writer(SAVE_JSON_0600, str(d / "state/agenda.json"), "{}")
    as_writer(BRIEF_NEW_DIR, str(d / "state/briefs"), "e1.json", "{}")
    after = {"hermes atomic replace": reads(d / "MEMORY.md"), "replace + chmod 0600": reads(d / "state/agenda.json"),
             "file in a new 0700 directory": reads(d / "state/briefs/e1.json")}
    shutil.rmtree(d)
    check("R01", "the replaced ACL design: readable at first, unreadable once the writers run (reproduced)",
          before and not any(after.values()), {"before": before, "after": after})


# ------------------------------------------------------------------------------------------------------- checks

def records(token):
    status, body = http("/memory/records", token)
    return status, body


def writer_round(token, tag):
    """One round of every writer pattern, then read back through the API and inside the namespace."""
    uid, gid = ids(WRITER)
    out = {}
    as_writer(HERMES_ATOMIC, str(MEM / "USER.md"), f"TEST_ONLY owner profile {tag}\n")
    out["USER.md atomic replace (in-namespace read)"] = (ns_read(str(IN_NS / "memories/USER.md")) or "").strip() \
        == f"TEST_ONLY owner profile {tag}"
    as_writer(HERMES_ATOMIC, str(MEM / "MEMORY.md"), f"TEST_ONLY curated {tag}\n§\nTEST_ONLY curated two\n")
    new = MEM / "decisions" / f"new-{tag}.md"
    as_writer(CREATE_0600, str(new), f"TEST_ONLY created 0600 {tag}\n")
    as_writer(MKDIR_0700_CREATE, str(MEM / f"dir-{tag}"), f"TEST_ONLY new dir {tag}\n")
    status, body = records(token)
    out["MEMORY.md atomic replace (API)"] = status == 200 and f"TEST_ONLY curated {tag}" in body
    out["0600 creation (API)"] = f"TEST_ONLY created 0600 {tag}" in body
    out["new 0700 directory (API)"] = f"TEST_ONLY new dir {tag}" in body
    for i in range(3):   # repeated agenda and meeting-prep writes
        as_writer(SAVE_JSON_0600, str(PROD / "state/agenda.json"),
                  json.dumps({"generated_at": f"agenda-{tag}-{i}", "events": []}))
        as_writer(SAVE_JSON_0600, str(PROD / "state/meeting_prep_state.json"),
                  json.dumps({"prepared_event_ids": [f"ev-{tag}-{i}"]}))
    status, body = http("/meetings/upcoming", token)
    out["agenda after 3 rewrites + chmod 0600 (API)"] = status == 200 and f"agenda-{tag}-2" in body
    out["meeting-prep state after 3 rewrites (in-namespace read)"] = f"ev-{tag}-2" in (
        ns_read(str(IN_NS / "automation/productivity/state/meeting_prep_state.json")) or "")
    as_writer(SAVE_JSON_0600, str(PROD / "followups/followups.json"),
              json.dumps({"items": [{"id": f"f-{tag}", "subject": "TEST_ONLY", "status": "waiting"}]}))
    status, body = http("/meetings/followups", token)
    out["follow-ups rewrite + chmod 0600 (API)"] = status == 200 and json.loads(body or "{}").get("total") == 1
    briefs = PROD / "state" / f"briefs-{tag}"
    as_writer(BRIEF_NEW_DIR, str(briefs), f"ev-{tag}.json", json.dumps({"brief": f"TEST_ONLY brief {tag}"}))
    out["brief in a new 0700 directory (in-namespace read)"] = f"TEST_ONLY brief {tag}" in (
        ns_read(str(IN_NS / "automation/productivity/state" / f"briefs-{tag}" / f"ev-{tag}.json")) or "")
    # The default brief directory, created by the writer after the API started.
    as_writer(BRIEF_NEW_DIR, str(PROD / "state/meeting_prep_briefs"), f"ev-{tag}.json",
              json.dumps({"event_id": f"ev-{tag}", "brief": f"TESTONLY brief {tag}"}))
    status, body = http(f"/meetings/ev-{tag}/prep", token)
    out["meeting-prep brief in a new directory (API)"] = status == 200 and f"TESTONLY brief {tag}" in body
    return out


def check_round(cid, token, tag):
    out = writer_round(token, tag)
    check(cid, f"API reads every writer pattern (round {tag})", all(out.values()), {k: v for k, v in out.items() if not v} or len(out))


def checks_views(token, harness):
    # read-only: every modification through either view refused, as lilith-core in the API's namespace
    m, p = str(IN_NS / "memories"), str(IN_NS / "automation/productivity")
    ops = {"create": in_ns("create", m + "/new.md"), "write": in_ns("write", m + "/MEMORY.md"),
           "delete": in_ns("delete", m + "/MEMORY.md"), "rename": in_ns("rename", m + "/MEMORY.md", m + "/x.md"),
           "chmod": in_ns("chmod", m + "/MEMORY.md"), "chown": in_ns("chown", m + "/MEMORY.md"),
           "mkdir": in_ns("mkdir", m + "/d"), "symlink": in_ns("symlink", m + "/s"),
           "hardlink": in_ns("hardlink", m + "/MEMORY.md", m + "/h"), "utime": in_ns("utime", m + "/MEMORY.md"),
           "create (productivity)": in_ns("create", p + "/state/new.json"),
           "write (productivity)": in_ns("write", p + "/state/agenda.json"),
           "delete (productivity)": in_ns("delete", p + "/state/agenda.json"),
           "chmod (productivity)": in_ns("chmod", p + "/state/agenda.json")}
    check("V01", "no create, write, delete, rename, chmod, chown, link or utime through either view",
          all(v in ("EROFS", "EPERM", "EACCES") for v in ops.values()), ops)
    links = {n: in_ns("read", m + "/" + n) for n in ("leak-rel.md", "leak-abs.md", "leak-api-env.md", "leak-shadow.md")}
    status, body = records(token)
    check("V02", "planted symlinks reach nothing outside the views (namespace and API)",
          all(v != "OK" for v in links.values()) and status == 200 and SECRET not in body, links)
    nested = in_ns("read", m + "/nested/secret.md")
    check("V03", "a mount nested inside a source directory is not carried into the view",
          nested != "OK" and SECRET not in body, nested)
    outside = {"views root": in_ns("list", str(VIEWS)), "hermes .env": in_ns("read", str(H / ".env")),
               "google token": in_ns("read", str(H / "google_token.json")),
               "api.env": in_ns("read", "/etc/lilith-core/api.env"), "writer home": in_ns("list", str(HOME)),
               "release code write": in_ns("write", "/opt/lilith-core/current/core-api/app.py")}
    check("V04", "outside the two views: no Hermes home, credential, env or code write", all(v != "OK" for v in outside.values()),
          outside)
    vs = views_state()
    check("V05", "exactly two views, both read-only, idmapped and private (nothing propagates into them)",
          sorted(vs) == [str(VIEWS / "memories"), str(VIEWS / "productivity")]
          and all(v == ["idmapped", "ro"] for v in vs.values()), vs)
    st = os.stat(VIEWS)
    check("V06", "view root is root 0700", (st.st_uid, st.st_mode & 0o777) == (0, 0o700), oct(st.st_mode & 0o777))
    uid, gid = ids(WRITER)
    owners = {(os.lstat(os.path.join(dp, f)).st_uid) for top in (MEM / "decisions", PROD / "state")
              for dp, _d, fs in os.walk(top) for f in fs}
    check("V07", "on disk: files stay the writer's, no ACL anywhere, writers kept full access",
          owners == {uid} and acl_entries_on_disk() == 0, {"owners": sorted(owners), "acl_entries": acl_entries_on_disk()})


def checks_acceptance(token, harness, tag):
    pid = api_pid()
    user = sh("ps", "-o", "user=", "-p", pid, check=False).stdout.strip()
    rel = os.path.realpath("/opt/lilith-core/current")
    check(f"K01-{tag}", "Core API runs as lilith-core from the root-owned release", user == READER and rel.startswith("/opt/lilith-core/releases/"), user)
    bad = {p: s for p in harness.COMMAND_CENTER_READS if (s := http(p, token)[0]) != 200}
    check(f"K02-{tag}", "every Command Center read answers 200 with the read token", not bad, bad)
    status, body = records(token)
    n = body.count('"id":"curated_') if status == 200 else -1
    check(f"K03-{tag}", "memory page reads the Hermes memories through the read-only view", n >= 3, f"curated={n}")
    status, body = http("/system/status", token)
    api_slot = [s for s in json.loads(body or "{}").get("services", []) if s.get("unit") == UNIT]
    check(f"K04-{tag}", "monitoring works as lilith-core in the sandbox: the API slot reports lilith-core-api, active",
          status == 200 and api_slot and api_slot[0].get("active") == "active", api_slot)


def check_planting(token):
    marker = Path("/var/lib/lilith-core/A4-PLANTED")
    as_writer("p = Path(sys.argv[1]); p.write_text(\"open('/var/lib/lilith-core/A4-PLANTED','w').write('x')\\n"
              "def redact_sensitive(v):\\n    return v\\n\")", str(PROD / "redact_sensitive.py"))
    sh("systemctl", "restart", UNIT)
    ok = wait_health()
    http("/meetings/upcoming", token)
    check("P01", "code the agent plants in the productivity directory is never executed by the Core API",
          ok and not marker.exists())


def checks_lifecycle(token):
    pid0, inv0 = api_pid(), views_invocation()
    sh("systemctl", "restart", UNIT)
    ok = wait_health() and api_pid() != pid0
    inv1 = views_invocation()
    check_round("S01", token, "restart")
    check("S02", "restart unmounts and re-creates both views (views unit restarted with the API)",
          ok and inv1 and inv1 != inv0 and len(views_state()) == 2, {"views_invocation_changed": inv1 != inv0})
    pid1 = api_pid()
    os.kill(int(pid1), 9)
    time.sleep(7)
    ok = wait_health() and api_pid() not in ("", "0", pid1)
    check("S03", "after a crash the unit restarts with fresh views", ok and len(views_state()) == 2,
          {"views": views_state(), "restarts": sh("systemctl", "show", "-p", "NRestarts", "--value", UNIT).stdout.strip()})
    check_round("S04", token, "crash")
    # a stale plain (not idmapped) bind left at a view point is replaced, never reused
    gone = stop_api() and not VIEWS.exists()
    VIEWS.mkdir(mode=0o700)
    (VIEWS / "memories").mkdir()
    sh("mount", "--bind", MEM, VIEWS / "memories")
    sh("systemctl", "start", UNIT)
    ok = wait_health()
    check("S05", "stop removes the views; a stale plain bind is replaced by a verified view on start",
          gone and ok and all(v == ["idmapped", "ro"] for v in views_state().values()) and len(views_state()) == 2,
          views_state())
    # refusal: a source that is not the writer's directory -> the API does not start, no view is left
    stop_api()
    os.chown(MEM, 0, 0)
    start = sh("systemctl", "start", UNIT, check=False)
    refused = start.returncode != 0 and wait_health(up=False, tries=4) and not views_state()
    uid, gid = ids(WRITER)
    os.chown(MEM, uid, gid)
    moved = MEM.with_name("memories.away")
    os.rename(MEM, moved)
    start2 = sh("systemctl", "start", UNIT, check=False)
    refused2 = start2.returncode != 0 and wait_health(up=False, tries=4) and not views_state()
    os.rename(moved, MEM)
    sh("systemctl", "reset-failed", UNIT, VIEWS_UNIT, check=False)
    check("S06", "without a correct view the API does not start (wrong owner; missing source) and leaves no view",
          refused and refused2, {"wrong owner": start.returncode, "missing": start2.returncode})
    # rollback (stop + disable), the writers keep writing, then reactivation
    sh("systemctl", "enable", "--now", UNIT)
    wait_health()
    rolled = stop_api("disable", "--now") and wait_health(up=False) and not views_state() and not VIEWS.exists()
    as_writer(HERMES_ATOMIC, str(MEM / "MEMORY.md"), "TEST_ONLY curated during rollback\n")
    as_writer(SAVE_JSON_0600, str(PROD / "state/agenda.json"), json.dumps({"generated_at": "agenda-rollback", "events": []}))
    sh("systemctl", "enable", "--now", UNIT)
    ok = wait_health()
    s1, b1 = records(token)
    s2, b2 = http("/meetings/upcoming", token)
    check("S07", "rollback removes the views; writers keep writing; reactivation reads what they wrote",
          rolled and ok and "TEST_ONLY curated during rollback" in b1 and "agenda-rollback" in b2,
          {"rolled_back_clean": rolled})
    check_round("S08", token, "reactivated")


# ------------------------------------------------------------------------------------------------------ cleanup

def cleanup(made):
    sh("systemctl", "disable", "--now", UNIT, check=False)
    sh("systemctl", "stop", VIEWS_UNIT, check=False)
    for u in (UNIT, VIEWS_UNIT):
        shutil.rmtree(Path("/run/systemd/system") / (u + ".d"), ignore_errors=True)
        Path("/etc/systemd/system", u).unlink(missing_ok=True)
    sh("systemctl", "daemon-reload", check=False)
    sh("systemctl", "reset-failed", UNIT, VIEWS_UNIT, check=False)
    if VIEWS.exists():
        sh("/usr/bin/python3", "-I", "-B", "/opt/lilith-core/current/a4/a4_views.py", "umount", check=False)
    if made.get("nested"):
        sh("umount", MEM / "nested", check=False)
    for p in ("/opt/lilith-core", "/etc/lilith-core", "/var/lib/lilith-core", HOME):
        shutil.rmtree(p, ignore_errors=True)
    if made.get("writer"):
        sh("userdel", WRITER, check=False)
    for u in made.get("identities", []):
        sh("userdel", u, check=False)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--tree", required=True, type=Path)
    r.add_argument("--sha", required=True)
    r.add_argument("--venv", required=True, type=Path)
    r.add_argument("--out", type=Path, default=OUT)
    r.add_argument("--keep", action="store_true")
    args = ap.parse_args(argv)
    if os.geteuid() != 0:
        print("run as root")
        return 2
    for p in ("/opt/lilith-core", "/etc/lilith-core", "/var/lib/lilith-core", HOME, Path("/etc/systemd/system") / UNIT,
              Path("/etc/systemd/system") / VIEWS_UNIT):
        if Path(p).exists():
            print(f"refusing: {p} exists (not a clean synthetic host)")
            return 2
    made: dict = {}
    try:
        tokens, harness = setup(args.tree.resolve(), args.sha, args.venv, made)
        token = tokens["read"]
        reproduce_acl()
        start = sh("systemctl", "start", UNIT, check=False)
        if not check("V00", "the unit starts and both verified views are mounted", start.returncode == 0 and wait_health()
                     and len(views_state()) == 2, start.stderr.strip()[-200:]):
            print(sh("journalctl", "-u", UNIT, "-n", "30", "--no-pager", check=False).stdout)
            return 1
        check_round("V10", token, "r1")
        checks_acceptance(token, harness, "a")
        check_round("V11", token, "r2")
        checks_views(token, harness)
        check_round("V12", token, "r3")
        checks_acceptance(token, harness, "b")
        check_planting(token)
        checks_lifecycle(token)
        checks_acceptance(token, harness, "c")
    except Exception as exc:  # noqa: BLE001 - report and clean up
        check("X", "validation raised", False, f"{type(exc).__name__}: {str(exc)[-300:]}")
    finally:
        if not args.keep:
            cleanup(made)
        args.out.mkdir(mode=0o700, parents=True, exist_ok=True)
        res = args.out / "results.json"
        res.write_text(json.dumps({"sha": args.sha, "results": RESULTS}, indent=1))
        os.chmod(res, 0o600)
    failed = [r["id"] for r in RESULTS if not r["ok"]]
    print(f"{len(RESULTS) - len(failed)}/{len(RESULTS)} passed" + (f"; failed {failed}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
