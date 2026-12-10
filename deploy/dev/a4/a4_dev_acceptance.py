#!/usr/bin/env python3
"""A4 integrated DEV acceptance: install the service identities on DEV with synthetic data, test them, roll back and
clean up. Run as root on DEV, never on PROD. The Core API reads the Hermes directories through idmapped views
(deploy/a4/a4_views.py), which a user-namespaced container such as lilith-dev cannot create: there the API
refuses to start (K01-K03 fail closed). The views themselves are validated by a4_views_validation.py.

  python3 a4_dev_acceptance.py run --tree DIR --sha SHA40 [--out DIR] [--keep]

The tree is a checkout of the repository at SHA. The run uses the real A4 tooling and unit files from that tree
(deploy/a4) with the real code (Core API, career identity, notification sender, learning worker):

  setup     synthetic lilith home under /home/a4acc-lilith (memories, productivity state, Google token files,
            a Discord sink), a synthetic lilith.db and learning ledger in the old layout, owned by lilith;
  install   identities, root-owned releases, venvs, synthetic DEV credentials, configs, the database and
            ledger moves, unit files, and DEV-only runtime drop-ins (/run/systemd/system) that change ports and point
            at the synthetic home, so the running DEV services are never touched;
  checks    Core API as lilith-core; Command Center reads; the credential matrix over HTTP; loopback observe and
            enforce; the career watcher end to end (synthetic Gmail, isolated classifier, intake); token substitution
            refused; notifications sent once by the lilith-side sender; the learning worker; isolation probes between
            identities; code planting into the API refused; encrypted backup, verify, restore and the FORGET restore
            guard; the database rollback drill;
  cleanup   units, drop-ins, users, releases, credentials, configs, state and the synthetic home are removed.

Results (no secrets, no row content) go to OUT/results.json (root 0600). The running DEV services are checked
unchanged before and after.
"""
from __future__ import annotations

import argparse
import ast
import base64
import hashlib
import json
import os
import pwd
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

USERS = ("lilith-core", "lilith-career", "lilith-learning")
API_PORT, PROVIDER_PORT, OLD_API_PORT = 18780, 18781, 18782
HOME = Path("/home/a4acc-lilith")          # synthetic lilith home (the real lilith account runs the probes)
H = HOME / ".hermes"
OLD_DATA = H / "lilith-os" / "data"
WORK = Path("/var/lib/a4-acceptance")      # root-only scratch: provider log, extracted tooling
UNITS = ("lilith-core-api.service", "lilith-career-watch.service", "lilith-career-watch.timer",
         "lilith-career-notify.service", "lilith-career-notify.timer", "lilith-learning-worker.service",
         "lilith-core-backup.service", "lilith-core-backup.timer", "lilith-core-backup-verify.service",
         "lilith-core-backup-verify.timer")
OWNED_PATHS = [Path(p) for p in (
    "/opt/lilith-core", "/opt/lilith-career", "/opt/lilith-learning", "/etc/lilith-core", "/etc/lilith-career",
    "/etc/lilith-clients", "/etc/lilith-backup", "/etc/credstore/lilith-core", "/etc/credstore/lilith-career",
    "/etc/credstore/lilith-career-notify", "/etc/credstore/lilith-learning", "/var/lib/lilith-core",
    "/var/lib/lilith-career", "/var/lib/lilith-learning", "/var/lib/private/lilith-core",
    "/var/backups/lilith-core", "/etc/systemd/system/hermes-gateway.service.d/a4-clients.conf")]
DEV_SERVICE = "lilith-os-api-dev.service"
DEV_DATA = Path("/home/lilith/.hermes/lilith-os-dev/data")
DEV_API_VENV = Path("/home/lilith/.hermes/lilith-os-dev/api-venv")

RESULTS: list = []


# ---------------------------------------------------------------------------------------------------------- helpers

def sh(*cmd, check=True, input=None, env=None, timeout=300):
    proc = subprocess.run([str(c) for c in cmd], capture_output=True, text=True, input=input, env=env, timeout=timeout)
    if check and proc.returncode != 0:
        raise RuntimeError(f"{cmd[0]} {cmd[1] if len(cmd) > 1 else ''} failed rc={proc.returncode}: "
                           f"{(proc.stderr or proc.stdout).strip()[-400:]}")
    return proc


def check(cid, name, ok, observed=""):
    RESULTS.append({"id": cid, "check": name, "pass": bool(ok), "observed": str(observed)[:300]})
    print(f"{'PASS' if ok else 'FAIL'} {cid} {name} {str(observed)[:160]}", flush=True)


def as_user(user, code, env=None, timeout=120):
    """Run python code as user (no secrets in argv: values come through env when needed)."""
    base = {"PATH": "/usr/bin:/bin", "HOME": str(HOME) if user == "lilith" else "/nonexistent"}
    base.update(env or {})
    return subprocess.run(["/usr/sbin/runuser", "-u", user, "--", "/usr/bin/python3", "-I", "-c", code], capture_output=True,
                          text=True, env=base, timeout=timeout)


def http(method, path, headers=None, body=None, port=API_PORT):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method,
                                 headers={**({"content-type": "application/json"} if data else {}), **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"null")
        except ValueError:
            return exc.code, None
    except (urllib.error.URLError, OSError):
        return 0, None


def wait_health(port, seconds=40):
    for _ in range(seconds * 2):
        if http("GET", "/health", port=port)[0] == 200:
            return True
        time.sleep(0.5)
    return False


def unit_prop(unit, prop):
    return sh("systemctl", "show", "-p", prop, "--value", unit, check=False).stdout.strip()


def start(unit, timeout=600):
    proc = sh("systemctl", "start", unit, check=False, timeout=timeout)
    return proc.returncode == 0


def journal(unit, since):
    return sh("journalctl", "-u", unit, "--since", since, "-o", "cat", "--no-pager", check=False).stdout


def sha_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def chown(path, user, mode):
    e = pwd.getpwnam(user)
    os.chown(path, e.pw_uid, e.pw_gid)
    os.chmod(path, mode)


def write(path: Path, text: str, user="root", mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    chown(path, user, mode)


# --------------------------------------------------------------------------------------------------------- sentinel

def dev_sentinel() -> dict:
    out = {"pid": unit_prop(DEV_SERVICE, "MainPID"), "restarts": unit_prop(DEV_SERVICE, "NRestarts"),
           "active": unit_prop(DEV_SERVICE, "ActiveState")}
    if DEV_DATA.is_dir():
        out["data"] = {p.name: sha_file(p) for p in sorted(DEV_DATA.glob("*.db"))}
    return out


def preflight():
    if os.geteuid() != 0:
        raise SystemExit("run as root")
    if os.uname().nodename != "lilith-dev":
        raise SystemExit("refusing: not the DEV container")
    if sh("systemd-detect-virt", "--container", check=False).stdout.strip() in ("", "none"):
        raise SystemExit("refusing: not inside a container")
    for u in USERS:
        try:
            pwd.getpwnam(u)
            raise SystemExit(f"refusing: user {u} already exists")
        except KeyError:
            pass
    for p in OWNED_PATHS + [HOME, WORK]:
        if p.exists():
            raise SystemExit(f"refusing: {p} already exists")
    for unit in UNITS:
        if Path("/etc/systemd/system", unit).exists():
            raise SystemExit(f"refusing: {unit} already installed")


# ------------------------------------------------------------------------------------------------------------ setup

def synthetic_schema(tree: Path) -> str:
    src = (tree / "services/core-api/tests/test_career_intake.py").read_text(encoding="utf-8")
    for node in ast.parse(src).body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "SCHEMA":
            return ast.literal_eval(node.value)
    raise RuntimeError("schema not found")


def setup(tree: Path):
    WORK.mkdir(mode=0o700)
    hist = tree / "integrations/hermes/history/prod/hermes-home"
    for d in (HOME, H, H / "memories", H / "automation/productivity/state", H / "automation/productivity/followups",
              H / "accounts/secondary", OLD_DATA):
        d.mkdir(parents=True, exist_ok=True)
        chown(d, "lilith", 0o700)
    write(H / "memories/MEMORY.md", "TEST_ONLY synthetic memory entry one\n§\nTEST_ONLY synthetic entry two\n",
          "lilith")
    write(H / "automation/productivity/state/meeting_context.json", json.dumps({"events": []}), "lilith")
    write(H / "automation/productivity/followups/followups.json", json.dumps({"followups": []}), "lilith")
    shutil.copyfile(hist / "automation/productivity/redact_sensitive.py", H / "automation/productivity/redact_sensitive.py")
    chown(H / "automation/productivity/redact_sensitive.py", "lilith", 0o600)
    shutil.copyfile(tree / "deploy/dev/a4/dev_home_stub/discord_notifier.py",
                    H / "automation/productivity/discord_notifier.py")
    chown(H / "automation/productivity/discord_notifier.py", "lilith", 0o600)
    write(H / ".env", "TEST_ONLY_HERMES_SECRET=a4acc-not-for-the-api\n", "lilith")
    token = {"type": "authorized_user", "client_id": "a4dev-client.apps.example.test", "client_secret": "a4dev-secret",
             "refresh_token": "a4dev-refresh", "scopes": ["https://www.googleapis.com/auth/gmail.readonly",
                                                          "https://www.googleapis.com/auth/calendar.events.readonly"]}
    write(H / "google_token.json", json.dumps(token), "lilith")
    write(H / "accounts/secondary/google_token.json", json.dumps(token), "lilith")
    db = OLD_DATA / "lilith.db"
    conn = sqlite3.connect(db)
    conn.executescript(synthetic_schema(tree))
    conn.execute("INSERT INTO companies(name, domain) VALUES ('Synthetic Org A', 'a.example.test')")
    conn.execute("INSERT INTO job_applications(company_id, role_title, stage, source, source_account, confidence, "
                 "first_seen, last_activity, status) VALUES (1, 'TEST_ONLY Engineer', 'applied', 'python', 'primary', "
                 "0.9, '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z', 'active')")
    conn.commit()
    conn.close()
    chown(db, "lilith", 0o600)
    ledger = OLD_DATA / "cognitive_memory.db"
    conn = sqlite3.connect(ledger)
    conn.execute("CREATE TABLE a4_synthetic_marker (x TEXT)")
    conn.execute("INSERT INTO a4_synthetic_marker VALUES ('TEST_ONLY')")
    conn.commit()
    conn.close()
    chown(ledger, "lilith", 0o600)


def mailbox():
    return [
        {"id": "a4m-1", "thread": "a4t-1", "from": "Synthetic Talent <talent@b.example.test>",
         "to": "a4dev-owner@example.test", "subject": "TEST_ONLY Interview invitation: Data Engineer",
         "snippet": "TEST_ONLY We would like to invite you to an interview for the Data Engineer role.",
         "date": "Mon, 30 Nov 2026 09:00:00 +0000"},
        {"id": "a4m-2", "thread": "a4t-2", "from": "Synthetic Org C Careers <jobs@c.example.test>",
         "to": "a4dev-owner@example.test", "subject": "TEST_ONLY An update on your candidacy",
         "snippet": "TEST_ONLY Thank you for your interest in our company and the hiring process so far.",
         "date": "Tue, 01 Dec 2026 10:00:00 +0000"},
        {"id": "a4m-3", "thread": "a4t-3", "from": "Newsletter <news@d.example.test>",
         "to": "a4dev-owner@example.test", "subject": "TEST_ONLY Weekly digest",
         "snippet": "TEST_ONLY Unsubscribe any time.", "date": "Tue, 01 Dec 2026 11:00:00 +0000"},
    ]


# ---------------------------------------------------------------------------------------------------------- install

def a4(tree, *args):
    return json.loads(sh("/usr/bin/python3", "-I", tree / "deploy/a4/a4_install.py", *args).stdout)


def read_root(p) -> str:
    return Path(p).read_text().strip()


def install(tree: Path, sha: str) -> dict:
    hist = tree / "integrations/hermes/history/prod/hermes-home"
    career_hist = hist / "lilith-os/apps/career"
    redact = H / "automation/productivity/redact_sensitive.py"
    a4(tree, "identities")
    a4(tree, "release", "--identity", "lilith-core", "--tree", tree, "--sha", sha, "--module", redact)
    a4(tree, "release", "--identity", "lilith-career", "--tree", tree, "--sha", sha,
       "--module", career_hist / "career_extractor_v2.py", "--module", career_hist / "entity_resolver.py",
       "--module", hist / "automation/productivity/redact_sensitive.py")
    a4(tree, "release", "--identity", "lilith-learning", "--tree", tree, "--sha", sha)
    # venvs: the Core API's is a root-owned copy of the DEV API venv; the career one is a bare venv (no pip).
    sh("cp", "-a", DEV_API_VENV, "/opt/lilith-core/venv")
    sh("chown", "-R", "root:root", "/opt/lilith-core/venv")
    sh("chmod", "-R", "go-w", "/opt/lilith-core/venv")
    sh("/usr/bin/python3", "-m", "venv", "--without-pip", "/opt/lilith-career/venv")
    dev = Path("/opt/lilith-career/dev-acceptance")
    shutil.copytree(tree / "deploy/dev/a4/dev_stubs", dev / "dev_stubs")
    shutil.copyfile(tree / "deploy/dev/a4/career_dev_entry.py", dev / "career_dev_entry.py")
    (dev / "dev_stubs" / "synthetic_mailbox.json").write_text(json.dumps(mailbox()), encoding="utf-8")
    sh("chown", "-R", "root:root", dev)
    sh("chmod", "-R", "u=rwX,go=rX", dev)
    # synthetic DEV credentials (random; never printed)
    creds = {}
    for ident, name in (("lilith-career", "career_intake_token"), ("lilith-career", "classifier_api_key"),
                        ("lilith-career-notify", "career_notify_token"), ("lilith-learning", "learning_read_token")):
        a4(tree, "credential", "--identity", ident, "--name", name)
        creds[name] = read_root(f"/etc/credstore/{ident}/{name}")

    def rnd():
        return base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")
    creds.update({k: rnd() for k in ("read", "write", "router", "goals", "ownermem")})
    write(Path("/etc/lilith-core/api.env"), "\n".join([
        "LILITH_OS_READ_AUTH=enforced", f"LILITH_OS_READ_TOKEN={creds['read']}",
        "LILITH_OS_WRITE_AUTH=enforced", f"LILITH_OS_WRITE_TOKEN={creds['write']}",
        "LILITH_OS_TRUST_LOOPBACK=observe",
        f"LILITH_OS_CAREER_INTAKE_TOKEN={creds['career_intake_token']}",
        f"LILITH_OS_CAREER_NOTIFY_TOKEN={creds['career_notify_token']}",
        f"LILITH_OS_LEARNING_READ_TOKEN={creds['learning_read_token']}",
        f"LILITH_OS_ROUTER_READ_TOKEN={creds['router']}", f"LILITH_OS_HERMES_GOALS_TOKEN={creds['goals']}",
        f"LILITH_OS_OWNER_MEMORY_TOKEN={creds['ownermem']}", ""]))
    write(Path("/etc/lilith-clients/hermes.env"), "\n".join([
        f"LILITH_OS_ROUTER_READ_TOKEN={creds['router']}", f"LILITH_OS_HERMES_GOALS_TOKEN={creds['goals']}",
        f"LILITH_OS_OWNER_MEMORY_TOKEN={creds['ownermem']}", ""]))
    for d in ("/etc/lilith-core", "/etc/lilith-clients"):
        os.chmod(d, 0o700)
    pin = {"client_id_sha256": hashlib.sha256(b"a4dev-client.apps.example.test").hexdigest(),
           "account_sha256": hashlib.sha256(b"a4dev-owner@example.test").hexdigest()}
    write(Path("/etc/lilith-career/gmail.json"), json.dumps({"slots": {"primary": pin, "secondary": pin}}), mode=0o644)
    write(Path("/etc/lilith-career/classifier.json"), json.dumps({
        "base_url": f"http://127.0.0.1:{PROVIDER_PORT}/v1", "model": "a4-dev-fake", "timeout_seconds": 30,
        "max_output_tokens": 512}), mode=0o644)
    os.chmod("/etc/lilith-career", 0o755)
    # The database and the ledger move to their identities.
    for d, owner in (("/var/lib/lilith-core", "lilith-core"), ("/var/lib/lilith-learning", "lilith-learning")):
        Path(d).mkdir(mode=0o700)
        chown(d, owner, 0o700)
    moves = {}
    for src, dst, owner in ((OLD_DATA / "lilith.db", "/var/lib/lilith-core/lilith.db", "lilith-core"),
                            (OLD_DATA / "cognitive_memory.db", "/var/lib/lilith-learning/cognitive_memory.db",
                             "lilith-learning")):
        moves[owner] = json.loads(sh("/usr/bin/python3", "-I", tree / "deploy/a4/a4_db_move.py", "move", "--src", src,
                                     "--dst", dst, "--owner", owner, "--stamp", "a4acc").stdout)
    a4(tree, "units", "--src", tree / "deploy/a4/units")
    dropins(creds)
    return {"creds": creds, "moves": moves}


def dropins(creds):
    """DEV-only runtime overrides: other ports, the synthetic home, the DEV career entry. Gone on reboot too."""
    run = Path("/run/systemd/system")
    conf = {
        "lilith-core-views.service": f"""[Service]
ExecStart=
ExecStart=/usr/bin/python3 -I -B /opt/lilith-core/current/a4/a4_views.py mount --writer lilith --reader lilith-core --view memories={H}/memories --view productivity={H}/automation/productivity
""",
        "lilith-core-api.service": f"""[Service]
ExecStart=
ExecStart=/opt/lilith-core/venv/bin/python -I -B -m uvicorn --app-dir /opt/lilith-core/current/core-api app:app --host 127.0.0.1 --port {API_PORT}
""",
        "lilith-career-watch.service": f"""[Service]
Environment=LILITH_OS_API=http://127.0.0.1:{API_PORT}
LoadCredential=
LoadCredential=career_intake_token:/etc/credstore/lilith-career/career_intake_token
LoadCredential=classifier_api_key:/etc/credstore/lilith-career/classifier_api_key
LoadCredential=gmail_primary:{H}/google_token.json
LoadCredential=gmail_secondary:{H}/accounts/secondary/google_token.json
ExecStart=
ExecStart=/opt/lilith-career/venv/bin/python -I -B /opt/lilith-career/dev-acceptance/career_dev_entry.py
""",
        "lilith-career-notify.service": f"""[Service]
Environment=LILITH_OS_API=http://127.0.0.1:{API_PORT}
Environment=HOME={HOME}
""",
        "lilith-learning-worker.service": f"""[Service]
Environment=LILITH_OS_API=http://127.0.0.1:{API_PORT}
""",
    }
    for unit, text in conf.items():
        d = run / (unit + ".d")
        d.mkdir(parents=True, exist_ok=True)
        (d / "a4-dev.conf").write_text(text, encoding="utf-8")
    sh("systemctl", "daemon-reload")


# ----------------------------------------------------------------------------------------------------------- checks

COMMAND_CENTER_READS = ("/system/status", "/os/overview", "/career/applications", "/career/pipeline",
                        "/career/activity", "/audit/recent", "/memory/records", "/memory/entities", "/memory/overview",
                        "/meetings/upcoming", "/meetings/overview", "/meetings/followups", "/meetings/context",
                        "/os/goals", "/os/tasks", "/os/drafts", "/os/world", "/os/owner-memory",
                        "/os/learning-events")


def checks_core(creds, since):
    ok = start("lilith-core-api.service") and wait_health(API_PORT)
    pid = unit_prop("lilith-core-api.service", "MainPID")
    user = sh("ps", "-o", "user=", "-p", pid, check=False).stdout.strip() if pid not in ("", "0") else ""
    check("K01", "Core API runs as lilith-core from the root-owned release", ok and user == "lilith-core", user)
    rd = {"x-lilith-os-read": creds["read"]}
    bad = [p for p in COMMAND_CENTER_READS if http("GET", p, rd)[0] != 200]
    check("K02", "every Command Center read answers 200 with the read token", not bad, bad)
    status, body = http("GET", "/memory/records", rd)
    n = len([r for r in (body or {}).get("records", []) if str(r.get("id", "")).startswith("curated_")])         if status == 200 else -1
    check("K03", "memory page reads the Hermes memories through the read-only view", n == 2, f"curated={n}")
    return pid


def checks_auth(creds, since):
    cli = lambda tok: {"x-lilith-os-client": tok}  # noqa: E731
    rows = [
        ("router GET /os/world", http("GET", "/os/world", cli(creds["router"]))[0], 200),
        ("router GET /career/applications", http("GET", "/career/applications", cli(creds["router"]))[0], 200),
        ("router POST /os/goals", http("POST", "/os/goals", cli(creds["router"]), {})[0], 403),
        ("goals POST /os/goals", http("POST", "/os/goals", cli(creds["goals"]), {
            "type": "test_only.synthetic", "title": "TEST_ONLY", "source": "SYSTEM_MAINTENANCE", "owner": "user",
            "priority": "NORMAL"})[0], 200),
        ("goals GET /os/owner-memory", http("GET", "/os/owner-memory", cli(creds["goals"]))[0], 403),
        ("ownermem GET /os/owner-memory", http("GET", "/os/owner-memory", cli(creds["ownermem"]))[0], 200),
        ("ownermem GET /system/status", http("GET", "/system/status", cli(creds["ownermem"]))[0], 403),
        ("intake POST /career/intake/seen", http("POST", "/career/intake/seen",
                                                 {"x-lilith-os-career-intake": creds["career_intake_token"]},
                                                 {"message_ids": ["x"]})[0], 200),
        ("read token POST /career/intake/seen", http("POST", "/career/intake/seen",
                                                     {"x-lilith-os-read": creds["read"]}, {"message_ids": ["x"]})[0], 401),
        ("learning GET /learning/career-events", http("GET", "/learning/career-events",
                                                      {"x-lilith-os-learning-read": creds["learning_read_token"]})[0], 200),
        ("read token GET /learning/career-events", http("GET", "/learning/career-events",
                                                        {"x-lilith-os-read": creds["read"]})[0], 401),
        ("notify GET /career/notifications/pending", http("GET", "/career/notifications/pending",
                                                          {"x-lilith-os-career-notify": creds["career_notify_token"]})[0], 200),
        ("router GET /career/notifications/pending", http("GET", "/career/notifications/pending",
                                                          cli(creds["router"]))[0], 401),
    ]
    wrong = [(n, got, want) for n, got, want in rows if not (got == want or (want == 200 and 200 <= got < 300))]
    check("A01", "credential matrix over HTTP: every scope opens exactly its routes", not wrong, wrong or len(rows))
    s1 = http("GET", "/os/goals", {"x-lilith-os-client-tag": "a4acc-probe"})[0]
    s2 = http("GET", "/os/world/owner%3Asynthetic", {"x-lilith-os-client-tag": "a4acc-probe"})[0]
    time.sleep(1)
    log = journal("lilith-core-api.service", since)
    recs = [json.loads(line) for line in log.splitlines() if line.startswith("{") and "LOOPBACK_WOULD_FAIL" in line]
    routes = {(r["method"], r["route"], r["client_tag"]) for r in recs}
    leaked = [k for k, v in creds.items() if v in log]
    check("A02", "observe mode: loopback still served, would-fail recorded by route template",
          # served = not refused: a world key the synthetic database does not hold answers 404 after auth passes
          s1 == 200 and s2 not in (401, 403) and ("GET", "/os/goals", "a4acc-probe") in routes
          and ("GET", "/os/world/{key}", "a4acc-probe") in routes, {"status": [s1, s2], "routes": sorted(routes)[:4]})
    check("A03", "observe records and the API journal hold no credential value", not leaked and "synthetic" not in
          json.dumps(recs), leaked)


def set_loopback(value):
    p = Path("/etc/lilith-core/api.env")
    lines = [l for l in p.read_text().splitlines() if not l.startswith("LILITH_OS_TRUST_LOOPBACK=")]
    lines.append(f"LILITH_OS_TRUST_LOOPBACK={value}")
    p.write_text("\n".join(lines) + "\n")
    sh("systemctl", "restart", "lilith-core-api.service")
    return wait_health(API_PORT)


def checks_enforce(creds):
    up = set_loopback("off")
    plain = http("GET", "/os/goals")[0]
    router = http("GET", "/os/goals", {"x-lilith-os-client": creds["router"]})[0]
    env = dict(l.split("=", 1) for l in Path("/etc/lilith-clients/hermes.env").read_text().splitlines() if "=" in l)
    # A real client, as lilith, with the gateway's delivered environment: the router's request helper.
    code = ("import urllib.request,os,json\n"
            "t=os.environ['LILITH_OS_ROUTER_READ_TOKEN']\n"
            f"r=urllib.request.Request('http://127.0.0.1:{API_PORT}/os/goals?limit=200',"
            "headers={'accept':'application/json','x-lilith-os-client-tag':'router','x-lilith-os-client':t})\n"
            "print(urllib.request.urlopen(r,timeout=10).status)")
    as_lilith = as_user("lilith", code, env=env)
    check("A04", "enforce (loopback off): no credential refused, scoped clients still served",
          up and plain == 401 and router == 200 and as_lilith.stdout.strip() == "200",
          f"plain={plain} router={router} lilith-client={as_lilith.stdout.strip() or as_lilith.stderr[-80:]}")
    check("A05", "rollback to observe works", set_loopback("observe") and http("GET", "/os/goals")[0] == 200)


def checks_career(creds, since):
    provider = WORK / "provider.log"
    key = Path("/etc/credstore/lilith-career/classifier_api_key")
    prov = subprocess.Popen(["/usr/bin/python3", "-I", WORK / "fake_provider.py", str(PROVIDER_PORT), str(key),
                             str(provider)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(1)
        rd = {"x-lilith-os-read": creds["read"]}
        before = len(http("GET", "/career/applications", rd)[1] or [])
        ok = start("lilith-career-watch.service")
        out = journal("lilith-career-watch.service", since)
        after_apps = http("GET", "/career/applications", rd)[1] or []
        shapes = [json.loads(l) for l in provider.read_text().splitlines()] if provider.exists() else []
        check("C01", "career watcher runs as lilith-career end to end (synthetic Gmail, intake through the API)",
              ok and "CAREER INTELLIGENCE V2 OK" in out and len(after_apps) > before,
              f"apps {before}->{len(after_apps)}; " + " ".join(l for l in out.splitlines() if "V2 OK" in l)[:150])
        check("C02", "classification went to the isolated classifier: one user message, no tools, keyed",
              bool(shapes) and all(s["auth_ok"] and s["roles"] == ["user"] and not s["tools"] and s["n"] == 1
                                   and not s["stream"] for s in shapes), shapes[:1])
        state = Path("/var/lib/lilith-career/career_ingest_state.json")
        check("C03", "ingest cursor kept in the identity's state directory", state.is_file()
              and state.stat().st_uid == pwd.getpwnam("lilith-career").pw_uid)
        token_files = [H / "google_token.json", H / "accounts/secondary/google_token.json"]
        check("C04", "Google token files unchanged and never written back",
              all(json.loads(p.read_text())["refresh_token"] == "a4dev-refresh" for p in token_files))
        ok2 = start("lilith-career-watch.service")
        again = http("GET", "/career/applications", rd)[1] or []
        check("C05", "second run records nothing new (idempotent on message id)", ok2 and len(again) == len(after_apps))
        flag = Path("/etc/lilith-career/a4-dev-substitute")
        flag.write_text("x")
        since2 = time.strftime("%Y-%m-%d %H:%M:%S")
        ok3 = start("lilith-career-watch.service")
        flag.unlink()
        out3 = journal("lilith-career-watch.service", since2)
        check("C06", "a token for another mailbox is refused loudly (DEGRADED, non-zero)",
              not ok3 and "CAREER GMAIL DEGRADED slot=primary reason=account_not_pinned" in out3,
              [l for l in out3.splitlines() if "DEGRADED" in l][:1])
    finally:
        prov.terminate()
    sink = HOME / "a4-discord-sink.txt"
    ok = start("lilith-career-notify.service")
    sent = sink.read_text().splitlines() if sink.exists() else []
    ok2 = start("lilith-career-notify.service")
    sent2 = sink.read_text().splitlines() if sink.exists() else []
    pending = http("GET", "/career/notifications/pending", {"x-lilith-os-career-notify": creds["career_notify_token"]})
    check("N01", "notifications delivered once by the lilith-side sender, then marked sent",
          ok and ok2 and len(sent) >= 1 and len(sent2) == len(sent) and pending[0] == 200
          and not (pending[1] or {}).get("notifications"), f"sent={len(sent)} after_second={len(sent2)}")
    check("N02", "the message text is the career watcher's", all("LILITH Career" in l for l in sent), sent[:1])


def checks_learning(since):
    ok = start("lilith-learning-worker.service")
    out = journal("lilith-learning-worker.service", since)
    line = next((l for l in out.splitlines() if l.startswith("{")), "{}")
    status = json.loads(line).get("status") if line.startswith("{") else None
    check("L01", "learning worker runs as lilith-learning through the learning-read scope", ok and status in (
        "SUCCEEDED", "DISABLED", "DISABLED_UNSUPPORTED_MODE"), status or out[-200:])


PROBE = r"""
import os, sys, json, sqlite3
res = {}
def t(name, fn):
    try:
        fn(); res[name] = "ALLOWED"
    except PermissionError:
        res[name] = "REFUSED"
    except FileNotFoundError:
        res[name] = "ABSENT"
    except sqlite3.Error as e:
        res[name] = "REFUSED" if "unable to open" in str(e) or "readonly" in str(e) else "ERR:" + str(e)[:40]
    except Exception as e:
        res[name] = "ERR:" + type(e).__name__
targets = json.loads(os.environ["A4_TARGETS"])
for name, (kind, path) in targets.items():
    if kind == "read":
        t(name, lambda p=path: open(p, "rb").read(1))
    elif kind == "list":
        t(name, lambda p=path: os.listdir(p))
    elif kind == "write":
        t(name, lambda p=path: open(p, "ab").close())
    elif kind == "create":
        t(name, lambda p=path: open(os.path.join(p, ".a4-probe"), "xb").close())
    elif kind == "sqlite":
        t(name, lambda p=path: sqlite3.connect("file:%s?mode=ro" % p, uri=True).execute("select 1 from sqlite_master").fetchall())
    elif kind == "kill":
        t(name, lambda p=path: os.kill(int(p), 0))
print(json.dumps(res))
"""


def probe(user, targets):
    proc = as_user(user, PROBE, env={"A4_TARGETS": json.dumps(targets)})
    try:
        return json.loads(proc.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"error": proc.stderr[-200:]}


def checks_isolation(api_pid):
    core_db = "/var/lib/lilith-core/lilith.db"
    common = {
        "core db (sqlite)": ("sqlite", core_db), "core db (read)": ("read", core_db),
        "api.env": ("read", "/etc/lilith-core/api.env"),
        "api /proc environ": ("read", f"/proc/{api_pid}/environ"), "api /proc root": ("list", f"/proc/{api_pid}/root/"),
        "signal api": ("kill", api_pid),
        "core code": ("write", "/opt/lilith-core/current/core-api/app.py"),
        "core releases": ("create", "/opt/lilith-core/releases"),
        "career code": ("write", "/opt/lilith-career/current/career/career_identity.py"),
        "career intake credential": ("read", "/etc/credstore/lilith-career/career_intake_token"),
        "classifier key": ("read", "/etc/credstore/lilith-career/classifier_api_key"),
        "learning credential": ("read", "/etc/credstore/lilith-learning/learning_read_token"),
        "career state": ("list", "/var/lib/lilith-career"),
        "learning ledger": ("sqlite", "/var/lib/lilith-learning/cognitive_memory.db"),
        "classifier config": ("write", "/etc/lilith-career/classifier.json"),
    }
    res = probe("lilith", common)
    allowed = {k: v for k, v in res.items() if v not in ("REFUSED",)}
    check("I01", "as lilith (the agent): every other identity's data, credentials, process and code refused",
          not allowed, allowed or f"{len(res)} refused")
    for user, extra_ok in (("lilith-career", {}), ("lilith-learning", {})):
        t = {k: v for k, v in common.items() if not (
            (user == "lilith-career" and k in ("career state",)) or
            (user == "lilith-learning" and k in ("learning ledger",)))}
        t["lilith hermes .env"] = ("read", str(H / ".env"))
        t["lilith google token"] = ("read", str(H / "google_token.json"))
        r = probe(user, t)
        bad = {k: v for k, v in r.items() if v != "REFUSED"}
        check("I02" if user == "lilith-career" else "I03",
              f"as {user}: other identities and the agent's files refused", not bad, bad or f"{len(r)} refused")
    r = probe("lilith-core", {"hermes .env": ("read", str(H / ".env")),
                              "google token": ("read", str(H / "google_token.json")),
                              "career state": ("list", "/var/lib/lilith-career"),
                              "career credential": ("read", "/etc/credstore/lilith-career/career_intake_token"),
                              "core code": ("write", "/opt/lilith-core/current/core-api/app.py")})
    check("I04", "as lilith-core: no Hermes secret, no other identity's data, no code write (memories: K03)",
          all(v == "REFUSED" for v in r.values()), r)


def checks_planting(creds):
    marker = Path("/var/lib/lilith-core/A4-PLANTED")
    planted = H / "automation/productivity/redact_sensitive.py"
    original = planted.read_bytes()
    code = ("open('/var/lib/lilith-core/A4-PLANTED','w').write('x')\n"
            "def redact_sensitive(v):\n    return v\n")
    as_user("lilith", f"open({str(planted)!r},'w').write({code!r})")
    sh("systemctl", "restart", "lilith-core-api.service")
    up = wait_health(API_PORT)
    http("GET", "/meetings/overview", {"x-lilith-os-read": creds["read"]})
    check("P01", "code the agent plants in the productivity directory is never executed by the Core API",
          up and not marker.exists())
    planted.write_bytes(original)
    chown(planted, "lilith", 0o600)


def checks_backup(tree: Path, creds) -> None:
    if not shutil.which("gpg"):
        check("B00", "gpg available for the backup drill", False, "gpg missing")
        return
    gh = Path("/etc/lilith-backup/gnupg")
    owner_home = WORK / "owner-offline-gnupg"   # stands for the owner's offline machine
    for d in (gh, owner_home):
        d.mkdir(mode=0o700, parents=True, exist_ok=True)   # gh: created by a4_install units
    os.chmod("/etc/lilith-backup", 0o700)

    def gen(home, uid):
        sh("gpg", "--batch", "--homedir", home, "--pinentry-mode", "loopback", "--passphrase", "", "--quick-gen-key",
           uid, "ed25519", "sign", "never")
        fpr = [l.split(":")[9] for l in sh("gpg", "--batch", "--homedir", home, "--with-colons", "--list-keys",
                                            uid).stdout.splitlines() if l.startswith("fpr:")][0]
        sh("gpg", "--batch", "--homedir", home, "--pinentry-mode", "loopback", "--passphrase", "", "--quick-add-key",
           fpr, "cv25519", "encr", "never")
        return fpr
    host_fpr = gen(gh, "a4acc-host-backup")
    owner_fpr = gen(owner_home, "a4acc-owner-offline")
    pub = sh("gpg", "--batch", "--homedir", owner_home, "--armor", "--export", owner_fpr).stdout
    sh("gpg", "--batch", "--homedir", gh, "--import", input=pub)
    ledger, ekey = WORK / "erasure.jsonl", WORK / "erasure.key"
    ekey.write_bytes(os.urandom(32).hex().encode())
    ledger.write_text("")
    cfg = {"out_dir": "/var/backups/lilith-core", "gnupg_home": str(gh), "host_key": host_fpr, "owner_key": owner_fpr,
           "stores": {"lilith": "/var/lib/lilith-core/lilith.db",
                      "learning": "/var/lib/lilith-learning/cognitive_memory.db"},
           "retention": {"daily": 14, "weekly": 8, "pre_change_days": 30},
           "erasure_ledger": str(ledger), "erasure_key": str(ekey)}
    write(Path("/etc/lilith-backup/backup.json"), json.dumps(cfg))
    ok = start("lilith-core-backup.service")
    backups = sorted(p for p in Path("/var/backups/lilith-core").iterdir() if p.is_dir() and not p.name.startswith("."))
    plain_left = [str(p) for p in Path("/var/backups/lilith-core").rglob("*.db")]
    check("B01", "backup unit: both stores backed up, encrypted to host and owner keys, manifest signed, no plaintext",
          ok and len(backups) == 1 and (backups[0] / "manifest.json.sig").exists() and not plain_left,
          [p.name for p in backups[0].iterdir()] if backups else "none")
    check("B02", "verify unit decrypts and checks the newest backup", start("lilith-core-backup-verify.service"))
    bid = backups[0].name if backups else ""
    tool = ["/usr/bin/python3", "-I", tree / "deploy/a4/a4_backup.py"]
    target = WORK / "restored.db"
    r = sh(*tool, "restore", "--config", "/etc/lilith-backup/backup.json", "--backup", bid, "--store", "lilith",
           "--to", target, "--owner", "lilith-core", check=False)
    conn = sqlite3.connect(target) if target.exists() else None
    apps = conn.execute("SELECT COUNT(*) FROM job_applications").fetchone()[0] if conn else -1
    if conn:
        conn.close()
    check("B03", "restore into a scratch path: hashes, integrity and counts verified", r.returncode == 0 and apps >= 2,
          f"applications={apps}")
    # FORGET restore guard: a COMPLETE erasure that tombstoned application 1 makes the restore refuse.
    tomb = __import__("hmac").new(ekey.read_bytes().strip(), b"career.application|1", hashlib.sha256).hexdigest()
    ledger.write_text(json.dumps({"erasure_id": "e1", "state": "COMPLETE", "through_event_id": 0,
                                  "tombstones": [tomb]}) + "\n")
    t2 = WORK / "restored2.db"
    r2 = sh(*tool, "restore", "--config", "/etc/lilith-backup/backup.json", "--backup", bid, "--store", "lilith",
            "--to", t2, "--owner", "lilith-core", check=False)
    ledger.write_text(json.dumps({"erasure_id": "e2", "state": "PENDING", "through_event_id": 0, "tombstones": []})
                      + "\n")
    r3 = sh(*tool, "restore", "--config", "/etc/lilith-backup/backup.json", "--backup", bid, "--store", "lilith",
            "--to", t2, "--owner", "lilith-core", check=False)
    check("B04", "restore refused when it would bring back an erased subject, or while an erasure is open",
          r2.returncode != 0 and "RESTORE_REFUSED" in r2.stdout and r3.returncode != 0 and not t2.exists(),
          f"{r2.stdout.strip()[-80:]} | {r3.stdout.strip()[-60:]}")
    # Disaster recovery: the owner's offline key alone decrypts.
    cipher = backups[0] / "lilith.db.gpg"
    dr = sh("gpg", "--batch", "--homedir", owner_home, "--output", WORK / "dr.db", "--decrypt", cipher, check=False)
    manifest = json.loads((backups[0] / "manifest.json").read_text())
    check("B05", "the owner's offline key alone decrypts (disaster recovery)", dr.returncode == 0 and
          sha_file(WORK / "dr.db") == manifest["stores"]["lilith"]["plain_sha256"])
    as_l = probe("lilith", {"backup dir": ("list", "/var/backups/lilith-core"),
                            "host key": ("list", str(gh))})
    check("B06", "backups and the host key are unreachable for the agent", all(v == "REFUSED" for v in as_l.values()),
          as_l)


def checks_rollback(tree: Path, moves, creds):
    sh("systemctl", "stop", "lilith-core-api.service")
    r = sh("/usr/bin/python3", "-I", tree / "deploy/a4/a4_db_move.py", "rollback", "--src", OLD_DATA / "lilith.db",
           "--dst", "/var/lib/lilith-core/lilith.db", "--stamp", "a4acc", "--restore-owner", "lilith", check=False)
    restored = OLD_DATA / "lilith.db"
    # The pre-A4 posture: the API as lilith from a lilith-owned code path, on the old database path.
    old_code = WORK / "old-api"
    old_code.mkdir()
    shutil.copyfile("/opt/lilith-core/current/core-api/app.py", old_code / "app.py")
    sh("chown", "-R", "lilith:lilith", old_code)
    os.chmod(WORK, 0o711)
    props = ["-p", "User=lilith", "-p", f"Environment=LILITH_DB_PATH={restored}", "-p",
             f"Environment=HERMES_HOME={H}", "-p", "Environment=LILITH_OS_READ_AUTH=open-acknowledged"]
    sh("systemd-run", "--unit", "a4acc-old-api", *props, DEV_API_VENV / "bin/python", "-m", "uvicorn",
       "--app-dir", old_code, "app:app", "--host", "127.0.0.1", "--port", str(OLD_API_PORT))
    up = wait_health(OLD_API_PORT)
    apps = http("GET", "/career/applications", port=OLD_API_PORT)[1] or []
    sh("systemctl", "stop", "a4acc-old-api", check=False)
    check("R01", "rollback drill: the preserved database returns to lilith and the pre-A4 API serves it",
          r.returncode == 0 and up and restored.stat().st_uid == pwd.getpwnam("lilith").pw_uid and len(apps) == 1,
          f"rc={r.returncode} applications={len(apps)} (the pre-move count)")


# ---------------------------------------------------------------------------------------------------------- cleanup

def cleanup():
    for home in (Path("/etc/lilith-backup/gnupg"), WORK / "owner-offline-gnupg"):
        if home.is_dir() and shutil.which("gpgconf"):
            sh("gpgconf", "--homedir", home, "--kill", "all", check=False)
    for unit in UNITS + ("a4acc-old-api.service",):
        sh("systemctl", "stop", unit, check=False)
        sh("systemctl", "reset-failed", unit, check=False)
    for unit in UNITS:
        p = Path("/etc/systemd/system", unit)
        if p.exists():
            p.unlink()
        shutil.rmtree(Path("/run/systemd/system", unit + ".d"), ignore_errors=True)
    for p in OWNED_PATHS:
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p, ignore_errors=True)
        elif p.exists() or p.is_symlink():
            p.unlink()
    gw = Path("/etc/systemd/system/hermes-gateway.service.d")
    if gw.is_dir() and not any(gw.iterdir()):
        gw.rmdir()
    sh("systemctl", "daemon-reload", check=False)
    for u in USERS:
        sh("userdel", u, check=False)
        sh("groupdel", u, check=False)
    shutil.rmtree(HOME, ignore_errors=True)
    shutil.rmtree(WORK, ignore_errors=True)
    left = [str(p) for p in OWNED_PATHS + [HOME, WORK] if p.exists()]
    left += [u for u in USERS if sh("getent", "passwd", u, check=False).returncode == 0]
    left += [u for u in UNITS if Path("/etc/systemd/system", u).exists()]
    return left


# -------------------------------------------------------------------------------------------------------------- run

def run(tree: Path, sha: str, out: Path, keep: bool):
    preflight()
    sentinel_before = dev_sentinel()
    since = time.strftime("%Y-%m-%d %H:%M:%S")
    summary = {"sha": sha, "started": since, "banner": "SYNTHETIC DEV ACCEPTANCE: throw-away identities, "
               "credentials and data; describes the DEV rehearsal, not production behaviour."}
    try:
        setup(tree)
        shutil.copyfile(tree / "deploy/dev/a4/fake_provider.py", WORK / "fake_provider.py")
        inst = install(tree, sha)
        creds = inst["creds"]
        m = inst["moves"]
        check("M01", "database and ledger moved to their identities, verified, originals preserved root 0400",
              all(Path(v["preserved"]).stat().st_mode & 0o777 == 0o400 for v in m.values()),
              {k: v["counts"] for k, v in m.items()})
        fork = as_user("lilith", "import sqlite3, sys\n"
                       "try:\n    sqlite3.connect(sys.argv[1] if len(sys.argv) > 1 else %r).execute('CREATE TABLE f (x)')\n"
                       "    print('FORKED')\nexcept Exception as e:\n    print('REFUSED', type(e).__name__)\n"
                       % str(OLD_DATA / "lilith.db"))
        check("M02", "a missed writer at the old path fails loudly instead of creating an empty store",
              fork.stdout.startswith("REFUSED") and (OLD_DATA / "lilith.db").is_dir(), fork.stdout.strip()[:80])
        api_pid = checks_core(creds, since)
        checks_auth(creds, since)
        checks_enforce(creds)
        api_pid = unit_prop("lilith-core-api.service", "MainPID")
        checks_career(creds, since)
        checks_learning(since)
        checks_isolation(api_pid)
        checks_planting(creds)
        checks_backup(tree, creds)
        checks_rollback(tree, m, creds)
    except Exception as exc:  # recorded, then cleanup still runs
        check("X00", "harness error", False, f"{type(exc).__name__}: {exc}")
    finally:
        left = [] if keep else cleanup()
        sentinel_after = dev_sentinel()
        check("S01", "running DEV services and their data unchanged", sentinel_before == sentinel_after,
              "" if sentinel_before == sentinel_after else "changed")
        if not keep:
            check("S02", "cleanup complete: no user, unit, path or credential left", not left, left)
        summary.update({"results": RESULTS, "passed": sum(r["pass"] for r in RESULTS), "total": len(RESULTS)})
        out.mkdir(mode=0o700, parents=True, exist_ok=True)
        (out / "results.json").write_text(json.dumps(summary, indent=1))
        os.chmod(out / "results.json", 0o600)
        print(f"A4 DEV ACCEPTANCE {summary['passed']}/{summary['total']} passed")
    return 0 if all(r["pass"] for r in RESULTS) else 1


def main(argv=None):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--tree", required=True, type=Path)
    r.add_argument("--sha", required=True)
    r.add_argument("--out", type=Path, default=Path("/root/a4acc-out"))
    r.add_argument("--keep", action="store_true", help="leave the install in place (debugging only)")
    sub.add_parser("cleanup")
    args = ap.parse_args(argv)
    if args.cmd == "cleanup":
        print(json.dumps({"left": cleanup()}))
        return 0
    return run(args.tree.resolve(), args.sha, args.out, args.keep)


if __name__ == "__main__":
    sys.exit(main())
