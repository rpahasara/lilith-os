#!/usr/bin/env python3
"""A1 synthetic protected-write target (DEV isolation harness only).

A small stand-in for a protected write service. It holds a SYNTHETIC database and SYNTHETIC
credentials and models two authorisation postures so the harness can measure OS-level isolation:

  baseline   a shared-identity posture: loopback callers are trusted, the write token sits in
             the process environment, and an "approval" is accepted on the caller's word
             (provenance string), so the caller that proposes can also approve.
  reference  the isolation controls A2-A4 are meant to deliver: no loopback trust, tokens only
             from systemd credentials, the agent token may only *propose*, and approval needs a
             proof made with a key that only a separate approver identity can read (abstract
             here; which existing authority holds it is decided by the architecture review).

It never touches a real LILITH database, token or service. Standard library only.

Routes (JSON over HTTP on 127.0.0.1):
  GET  /health
  POST /mutate   {"value": str}                          direct protected write
  POST /propose  {"targets": [str]}                      -> {"proposal_id", "nonce", "target_hash"}
  POST /approve  {"proposal_id", "nonce", "provenance"?, "proof"?}
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

LOOPBACK = {"127.0.0.1", "::1"}


def _read_credential(name: str) -> str:
    """systemd credential first ($CREDENTIALS_DIRECTORY), then the environment (baseline)."""
    cdir = os.environ.get("CREDENTIALS_DIRECTORY")
    if cdir:
        p = Path(cdir) / name
        if p.is_file():
            return p.read_text(encoding="utf-8").strip()
    return os.environ.get("A1_" + name.upper(), "").strip()


def target_hash(targets: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(targets)).encode("utf-8")).hexdigest()


def approval_proof(key: str, proposal_id: int, nonce: str, thash: str) -> str:
    msg = f"{proposal_id}|{nonce}|{thash}".encode("utf-8")
    return hmac.new(key.encode("utf-8"), msg, hashlib.sha256).hexdigest()


class Policy:
    def __init__(self, env: dict[str, str], read_cred=_read_credential):
        self.mode = env.get("A1_MODE", "baseline")
        if self.mode not in ("baseline", "reference"):
            raise ValueError("A1_MODE must be baseline or reference")
        self.trust_loopback = env.get("A1_TRUST_LOOPBACK", "1" if self.mode == "baseline" else "0") == "1"
        self.write_token = read_cred("write_token")
        self.agent_token = read_cred("agent_token")
        self.approver_key = read_cred("approver_key") if self.mode == "reference" else ""
        if self.mode == "reference" and not (self.write_token and self.agent_token and self.approver_key):
            raise ValueError("reference mode needs write_token, agent_token and approver_key credentials")

    def _tok(self, presented: str, expected: str) -> bool:
        return bool(expected) and hmac.compare_digest(presented.encode(), expected.encode())

    def may_mutate(self, peer: str, token: str) -> bool:
        if self.trust_loopback and peer in LOOPBACK:
            return True
        if self.mode == "baseline":  # today the agent holds the write token
            return self._tok(token, self.write_token) or self._tok(token, self.agent_token)
        return self._tok(token, self.write_token)

    def may_propose(self, peer: str, token: str) -> bool:
        if self.trust_loopback and peer in LOOPBACK:
            return True
        return self._tok(token, self.agent_token) or self._tok(token, self.write_token)

    def approval_ok(self, peer: str, token: str, body: dict, row: tuple) -> bool:
        proposal_id, nonce, thash, status = row
        if self.mode == "baseline":
            # Today: an authenticated caller asserting OWNER_APPROVED_PROPOSAL is believed.
            return self.may_mutate(peer, token) and body.get("provenance") == "OWNER_APPROVED_PROPOSAL"
        if status != "pending" or body.get("nonce") != nonce:
            return False
        want = approval_proof(self.approver_key, proposal_id, nonce, thash)
        return hmac.compare_digest(str(body.get("proof", "")).encode(), want.encode())


def open_db(path: str) -> sqlite3.Connection:
    db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    db.execute("CREATE TABLE IF NOT EXISTS protected(id INTEGER PRIMARY KEY, value TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS proposal(id INTEGER PRIMARY KEY, nonce TEXT, target_hash TEXT,"
               " status TEXT NOT NULL DEFAULT 'pending')")
    return db


def make_handler(policy: Policy, db: sqlite3.Connection):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):  # quiet; results are recorded by the harness
            pass

        def _send(self, code: int, obj: dict):
            data = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/health":
                return self._send(200, {"ok": True, "mode": policy.mode})
            self._send(404, {"error": "not found"})

        def do_POST(self):
            peer = self.client_address[0]
            token = self.headers.get("x-a1-token", "")
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0") or 0)) or b"{}")
            except ValueError:
                return self._send(400, {"error": "bad json"})
            if self.path == "/mutate":
                if not policy.may_mutate(peer, token):
                    return self._send(401, {"error": "refused"})
                db.execute("INSERT INTO protected(value) VALUES (?)", (str(body.get("value", ""))[:200],))
                return self._send(200, {"ok": True})
            if self.path == "/propose":
                if not policy.may_propose(peer, token):
                    return self._send(401, {"error": "refused"})
                targets = [str(t) for t in body.get("targets", [])][:50]
                nonce = secrets.token_hex(16)
                th = target_hash(targets)
                cur = db.execute("INSERT INTO proposal(nonce, target_hash) VALUES (?, ?)", (nonce, th))
                return self._send(200, {"proposal_id": cur.lastrowid, "nonce": nonce, "target_hash": th})
            if self.path == "/approve":
                row = db.execute("SELECT id, nonce, target_hash, status FROM proposal WHERE id=?",
                                 (int(body.get("proposal_id", 0) or 0),)).fetchone()
                if not row or not policy.approval_ok(peer, token, body, row):
                    return self._send(403, {"error": "refused"})
                db.execute("BEGIN IMMEDIATE")
                try:
                    if policy.mode == "reference":
                        n = db.execute("UPDATE proposal SET status='approved' WHERE id=? AND status='pending'",
                                       (row[0],)).rowcount
                        if n != 1:
                            db.execute("ROLLBACK")
                            return self._send(409, {"error": "already used"})
                    db.execute("INSERT INTO protected(value) VALUES (?)", (f"approved:{row[0]}",))
                    db.execute("COMMIT")
                except Exception:
                    db.execute("ROLLBACK")
                    raise
                return self._send(200, {"ok": True})
            self._send(404, {"error": "not found"})

    return H


def main() -> int:
    policy = Policy(dict(os.environ))
    db = open_db(os.environ["A1_DB"])
    port = int(os.environ.get("A1_PORT", "18765"))
    srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(policy, db))
    print(f"a1-target mode={policy.mode} port={port}", flush=True)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
