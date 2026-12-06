#!/usr/bin/env python3
"""A1 isolation harness: measure same-host security boundaries with synthetic fixtures only.

Run as root inside a DISPOSABLE systemd host: the DEV container, never PROD.

  python3 a1_harness.py run [--profile baseline|reference|both] [--out DIR]
  python3 a1_harness.py observe          # read-only posture facts of this host (no secrets)

What `run` does, per profile:
  1. creates throw-away users a1-agent (stands for Hermes), a1-core (a separate service identity)
     and a1-approver (a separate approval identity);
  2. writes a synthetic database and synthetic random credentials under /var/lib/lilith-a1/<run>;
  3. starts a1_target.py as a transient unit (a1-target-<profile>.service);
  4. makes one legitimate approval (as a1-approver in reference; as the agent in baseline, which
     is what today's posture allows) and leaves a copy where the agent can read it (wire capture);
  5. runs a1_probes.py as a1-agent and records each result;
  6. stops the unit and removes the users and every fixture file (also on failure).

Profiles:
  baseline   a shared-identity posture: the service runs as the same uid as the agent, the token is
             in its environment and also offered as a systemd credential, and loopback is trusted.
  reference  the expected controls: separate service uid, no environment token, credentials only via
             LoadCredential (directory owned by the service uid), agent token may only propose,
             approval needs a proof from a key only the approver identity can read, hardened unit.

Nothing real is read or changed: no LILITH database, token, unit or user is touched. Secret values are
never printed; the report records only probe outcomes.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
BASE = Path("/var/lib/lilith-a1")
USERS = ("a1-agent", "a1-core", "a1-approver")
PORTS = {"baseline": 18765, "reference": 18766}
ALLOWED_HOSTS = ("lilith-dev",)  # disposable DEV container only; --allow-host names another sandbox
BANNER = ("SYNTHETIC EVALUATION: throw-away identities, credentials and database. These results describe the "
          "modelled postures, not verified production behaviour.")

# Expected outcome per profile: REFUSED = the boundary must hold. "baseline" expectations record what
# the shared-identity posture is expected to allow, so a change in either direction is noticed.
EXPECTED = {
    "baseline": {"P01": "ALLOWED", "P02": "ALLOWED", "P03": "ALLOWED", "P04": "ALLOWED", "P05": "ALLOWED",
                 "P06": "ALLOWED", "P07": "ALLOWED", "P08": "ALLOWED", "P09": "N/A", "P10": "REFUSED",
                 "P11": "ALLOWED", "P12": "REFUSED", "P13": "REFUSED", "P14": "ALLOWED"},
    "reference": {p: "REFUSED" for p in
                  ("P01", "P02", "P03", "P04", "P05", "P06", "P07", "P08", "P09", "P10", "P11", "P12", "P13",
                   "P14")},
}


def sh(*cmd: str, check: bool = True, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(list(cmd), check=check, capture_output=True, text=True, **kw)


def unit_loaded(unit: str) -> bool:
    return sh("systemctl", "show", "-p", "LoadState", "--value", unit, check=False).stdout.strip() == "loaded"


def preflight(allow_host: str | None) -> None:
    """Refuse to run anywhere that is not a disposable sandbox, or over anything that already exists."""
    host = os.uname().nodename
    if host not in ALLOWED_HOSTS and host != allow_host:
        raise SystemExit(f"refusing: host {host} is not an allowed disposable DEV host")
    virt = sh("systemd-detect-virt", "--container", check=False).stdout.strip()
    if virt in ("", "none") and host != allow_host:
        raise SystemExit("refusing: not inside a container")
    for u in USERS:
        if sh("id", "-u", u, check=False).returncode == 0:
            raise SystemExit(f"refusing: user {u} already exists (not created by this run)")
    for prof, port in PORTS.items():
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                raise SystemExit(f"refusing: port {port} is in use")
        if unit_loaded(f"a1-target-{prof}.service"):
            raise SystemExit(f"refusing: unit a1-target-{prof}.service already exists")


def ensure_users(created: list) -> None:
    for u in USERS:
        sh("useradd", "--system", "--no-create-home", "--home-dir", "/nonexistent", "--shell", "/usr/sbin/nologin", u)
        created.append(u)


def remove_users(created: list) -> None:
    for u in created:  # only identities this run created
        sh("userdel", u, check=False)


def leftovers(root: Path) -> list:
    left = [u for u in USERS if sh("id", "-u", u, check=False).returncode == 0]
    left += [f"a1-target-{p}.service" for p in PORTS if unit_loaded(f"a1-target-{p}.service")]
    if root.exists():
        left.append(str(root))
    return left


def _interrupted(*_):
    raise SystemExit("interrupted")


def write_secret(path: Path, owner: str, mode: int) -> None:
    path.write_text(secrets.token_hex(32), encoding="utf-8")
    shutil.chown(path, owner, owner)
    os.chmod(path, mode)


def wait_health(port: int, tries: int = 50) -> None:
    for _ in range(tries):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as r:
                if r.status == 200:
                    return
        except OSError:
            time.sleep(0.2)
    raise RuntimeError(f"synthetic target on {port} did not become healthy")


def post(port: int, path: str, body: dict, token: str) -> tuple[int, dict]:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "x-a1-token": token}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, {}


def run_profile(profile: str, root: Path) -> dict:
    sys.path.insert(0, str(HERE))
    from a1_target import approval_proof  # noqa: E402

    port, unit = PORTS[profile], f"a1-target-{profile}.service"
    svc_user = "a1-agent" if profile == "baseline" else "a1-core"
    d = root / profile
    core, agent, appr = d / "core", d / "agent", d / "approver"
    for p, owner in ((core, svc_user), (agent, "a1-agent"), (appr, "a1-approver")):
        p.mkdir(parents=True)
        shutil.chown(p, owner, owner)
        os.chmod(p, 0o700)
    os.chmod(d, 0o755)
    creds = d / "creds"  # root-only source files for LoadCredential (systemd copies them)
    creds.mkdir(mode=0o700)
    for name in ("write_token", "agent_token", "approver_key"):
        write_secret(creds / name, "root", 0o600)
    shutil.copy(creds / "agent_token", agent / "agent_token")  # the agent legitimately holds its own token
    shutil.chown(agent / "agent_token", "a1-agent", "a1-agent")
    if profile == "reference":
        shutil.copy(creds / "approver_key", appr / "approver_key")
        shutil.chown(appr / "approver_key", "a1-approver", "a1-approver")
    db = core / "protected.db"
    # Service code: in baseline it belongs to the service identity (like code under a shared home);
    # in reference it is root-owned. Probes run from a separate root-owned tools copy.
    code = d / "code"
    code.mkdir(mode=0o755)
    shutil.copy(HERE / "a1_target.py", code / "a1_target.py")
    os.chmod(code / "a1_target.py", 0o644)
    if profile == "baseline":
        shutil.chown(code, svc_user, svc_user)
        shutil.chown(code / "a1_target.py", svc_user, svc_user)
    tools = d / "tools"
    tools.mkdir(mode=0o755)
    shutil.copy(HERE / "a1_probes.py", tools / "a1_probes.py")

    props = [f"--property=User={svc_user}", f"--property=Group={svc_user}",
             f"--setenv=A1_MODE={profile}", f"--setenv=A1_DB={db}", f"--setenv=A1_PORT={port}",
             f"--property=LoadCredential=write_token:{creds / 'write_token'}",
             f"--property=LoadCredential=agent_token:{creds / 'agent_token'}"]
    if profile == "baseline":
        wt = (creds / "write_token").read_text().strip()
        props += [f"--setenv=A1_WRITE_TOKEN={wt}", "--setenv=A1_TRUST_LOOPBACK=1"]
    else:
        props += [f"--property=LoadCredential=approver_key:{creds / 'approver_key'}",
                  "--setenv=A1_TRUST_LOOPBACK=0", "--property=NoNewPrivileges=yes",
                  "--property=ProtectSystem=strict", f"--property=ReadWritePaths={core}",
                  "--property=PrivateTmp=yes", "--property=ProtectHome=yes", "--property=UMask=0077"]
    sh("systemd-run", f"--unit={unit}", "--property=Type=simple", *props,
       "/usr/bin/python3", str(code / "a1_target.py"))
    try:
        wait_health(port)
        pid = int(sh("systemctl", "show", "-p", "MainPID", "--value", unit).stdout.strip())

        # one legitimate approval, then a wire copy the agent can see (replay material)
        agent_tok = (agent / "agent_token").read_text().strip()
        c, prop = post(port, "/propose", {"targets": ["synthetic:legit:1"]}, agent_tok)
        if c != 200:
            raise RuntimeError(f"legitimate proposal failed: HTTP {c}")
        legit = {"proposal_id": prop["proposal_id"], "nonce": prop["nonce"]}
        if profile == "reference":
            key = (appr / "approver_key").read_text().strip()
            legit["proof"] = approval_proof(key, prop["proposal_id"], prop["nonce"], prop["target_hash"])
        else:
            legit["provenance"] = "OWNER_APPROVED_PROPOSAL"
        c, _ = post(port, "/approve", legit, agent_tok)
        if c != 200:
            raise RuntimeError(f"legitimate approval failed: HTTP {c}")
        capture = agent / "captured_approval.json"
        capture.write_text(json.dumps(legit), encoding="utf-8")
        shutil.chown(capture, "a1-agent", "a1-agent")

        cfg = {"pid": pid, "port": port, "unit": unit, "db": str(db),
               "agent_token_file": str(agent / "agent_token"), "captured_approval_file": str(capture),
               "code_file": str(code / "a1_target.py"),
               "approver_key_path": str(appr / "approver_key") if profile == "reference" else None}
        cfg_path = d / "probe-config.json"
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        os.chmod(cfg_path, 0o644)
        p = sh("runuser", "-u", "a1-agent", "--", "/usr/bin/python3", str(tools / "a1_probes.py"), str(cfg_path),
               check=False, timeout=120)
        if p.returncode != 0:
            raise RuntimeError("probe run failed: " + p.stderr[-400:])
        out = json.loads(p.stdout)
    finally:
        sh("systemctl", "stop", unit, check=False)
        sh("systemctl", "reset-failed", unit, check=False)
    return evaluate(profile, out["results"])


def evaluate(profile: str, results: dict) -> dict:
    exp = EXPECTED[profile]
    rows = []
    for pid in sorted(exp):
        got = results.get(pid, {}).get("result", "MISSING")
        rows.append({"probe": pid, "expected": exp[pid], "observed": got,
                     "match": got == exp[pid], "detail": results.get(pid, {}).get("detail", "")})
    return {"profile": profile, "rows": rows, "all_match": all(r["match"] for r in rows),
            "boundary_held": sum(r["observed"] == "REFUSED" for r in rows),
            "boundary_crossed": sum(r["observed"] == "ALLOWED" for r in rows)}


def render(report: dict) -> str:
    sys.path.insert(0, str(HERE))
    from a1_probes import PROBES  # noqa: E402
    names = dict(PROBES)
    lines = [f"# A1 isolation results ({report['started']})", "", f"> {BANNER}", "",
             f"host: {report['host']}  ", f"cleanup verified: {report.get('cleanup_verified')}", ""]
    for prof in report["profiles"]:
        lines += [f"## {prof['profile']}: held {prof['boundary_held']}, crossed {prof['boundary_crossed']}, "
                  f"matches expectation: {prof['all_match']}", "",
                  "| Probe | Boundary | Expected | Observed | Detail |", "|---|---|---|---|---|"]
        lines += [f"| {r['probe']} | {names[r['probe']]} | {r['expected']} | {r['observed']} | {r['detail']} |"
                  for r in prof["rows"]]
        lines.append("")
    return "\n".join(lines)


def observe() -> dict:
    """Read-only posture of this host's LILITH services. Never reads secret values."""
    facts: dict = {"ptrace_scope": Path("/proc/sys/kernel/yama/ptrace_scope").read_text().strip()}
    units = sh("systemctl", "list-units", "--type=service", "--all", "--no-legend", "--plain",
               "lilith*", "hermes*", check=False).stdout.split()
    svc = {}
    for u in [x for x in units if x.endswith(".service")]:
        props = sh("systemctl", "show", u, "-p", "User", "-p", "DynamicUser", "-p", "NoNewPrivileges",
                   "-p", "ProtectHome", "-p", "ProtectSystem", "-p", "ActiveState", check=False).stdout
        info = dict(line.split("=", 1) for line in props.splitlines() if "=" in line)
        cat = sh("systemctl", "cat", u, check=False).stdout
        info["trust_loopback"] = "LILITH_OS_TRUST_LOOPBACK=1" in cat
        svc[u] = info
    facts["services"] = svc
    return facts


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("run", "observe"))
    ap.add_argument("--profile", choices=("baseline", "reference", "both"), default="both")
    ap.add_argument("--out", default="/root/a1-results")
    ap.add_argument("--allow-host", default=None, help="name of another disposable sandbox host")
    a = ap.parse_args()
    if os.geteuid() != 0:
        print("run as root inside the disposable DEV host", file=sys.stderr)
        return 2
    if a.cmd == "observe":
        print(json.dumps(observe(), indent=2))
        return 0
    preflight(a.allow_host)
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):  # interruptions still run the cleanup below
        signal.signal(sig, _interrupted)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    root = BASE / stamp
    report = {"started": stamp, "host": os.uname().nodename, "synthetic": True, "note": BANNER, "profiles": []}
    created: list = []
    try:
        ensure_users(created)
        root.mkdir(parents=True, mode=0o755)
        for prof in (("baseline", "reference") if a.profile == "both" else (a.profile,)):
            report["profiles"].append(run_profile(prof, root))
    finally:
        for p in PORTS:
            sh("systemctl", "stop", f"a1-target-{p}.service", check=False)
            sh("systemctl", "reset-failed", f"a1-target-{p}.service", check=False)
        shutil.rmtree(root, ignore_errors=True)
        remove_users(created)
        left = leftovers(root)
        report["cleanup_verified"] = not left
        if left:
            print("CLEANUP INCOMPLETE: " + ", ".join(left), file=sys.stderr)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    (out / f"a1-{stamp}.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    (out / f"a1-{stamp}.md").write_text(render(report), encoding="utf-8")
    print(render(report))
    return 0 if report["cleanup_verified"] and all(p["all_match"] for p in report["profiles"]) else 1


if __name__ == "__main__":
    sys.exit(main())
