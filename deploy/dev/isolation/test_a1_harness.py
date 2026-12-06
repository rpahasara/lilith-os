"""Offline tests for the A1 harness logic (no root, no systemd; synthetic values only)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import a1_harness as H  # noqa: E402
import a1_probes as P  # noqa: E402
import a1_target as T  # noqa: E402


def creds(**kv):
    return lambda name: kv.get(name, "")


class PolicyTests(unittest.TestCase):
    def test_baseline_trusts_loopback_and_agent_token(self):
        p = T.Policy({"A1_MODE": "baseline"}, creds(write_token="w", agent_token="a"))
        self.assertTrue(p.may_mutate("127.0.0.1", ""))
        self.assertTrue(p.may_mutate("10.0.0.5", "a"))
        self.assertFalse(p.may_mutate("10.0.0.5", "nope"))

    def test_reference_refuses_loopback_and_agent_token_for_writes(self):
        p = T.Policy({"A1_MODE": "reference"}, creds(write_token="w", agent_token="a", approver_key="k"))
        self.assertFalse(p.may_mutate("127.0.0.1", ""))
        self.assertFalse(p.may_mutate("127.0.0.1", "a"))
        self.assertTrue(p.may_mutate("127.0.0.1", "w"))
        self.assertTrue(p.may_propose("127.0.0.1", "a"))
        self.assertFalse(p.may_propose("127.0.0.1", ""))

    def test_reference_requires_all_credentials(self):
        with self.assertRaises(ValueError):
            T.Policy({"A1_MODE": "reference"}, creds(write_token="w", agent_token="a"))

    def test_unknown_mode_rejected(self):
        with self.assertRaises(ValueError):
            T.Policy({"A1_MODE": "open"}, creds())

    def test_target_hash_is_order_independent(self):
        self.assertEqual(T.target_hash(["b", "a"]), T.target_hash(["a", "b"]))


class ServerTests(unittest.TestCase):
    """The two postures end to end over HTTP, in-process."""

    def start(self, mode, **c):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = T.open_db(os.path.join(tmp.name, "p.db"))
        self.addCleanup(db.close)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), T.make_handler(T.Policy({"A1_MODE": mode}, creds(**c)), db))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv.server_address[1], db

    def post(self, port, path, body, token=""):
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(),
                                     headers={"x-a1-token": token, "Content-Type": "application/json"},
                                     method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, {}

    def test_baseline_agent_can_self_approve_and_replay(self):
        port, db = self.start("baseline", write_token="w", agent_token="a")
        _, prop = self.post(port, "/propose", {"targets": ["x"]}, "a")
        ap = {"proposal_id": prop["proposal_id"], "nonce": prop["nonce"], "provenance": "OWNER_APPROVED_PROPOSAL"}
        self.assertEqual(self.post(port, "/approve", ap, "a")[0], 200)
        self.assertEqual(self.post(port, "/approve", ap, "a")[0], 200)  # replay accepted today
        self.assertEqual(self.post(port, "/mutate", {"value": "v"})[0], 200)  # loopback, no token

    def test_reference_needs_approver_proof_once(self):
        port, db = self.start("reference", write_token="w", agent_token="a", approver_key="k")
        self.assertEqual(self.post(port, "/mutate", {"value": "v"}, "a")[0], 401)
        _, prop = self.post(port, "/propose", {"targets": ["x"]}, "a")
        forged = {"proposal_id": prop["proposal_id"], "nonce": prop["nonce"],
                  "provenance": "OWNER_APPROVED_PROPOSAL", "proof": "0" * 64}
        self.assertEqual(self.post(port, "/approve", forged, "a")[0], 403)
        good = dict(forged, proof=T.approval_proof("k", prop["proposal_id"], prop["nonce"], prop["target_hash"]))
        self.assertEqual(self.post(port, "/approve", good, "a")[0], 200)
        self.assertEqual(self.post(port, "/approve", good, "a")[0], 403)  # nonce used
        n = db.execute("SELECT COUNT(*) FROM protected").fetchone()[0]
        self.assertEqual(n, 1)

    def test_reference_proof_bound_to_targets(self):
        port, _ = self.start("reference", write_token="w", agent_token="a", approver_key="k")
        _, prop = self.post(port, "/propose", {"targets": ["x"]}, "a")
        wrong = T.approval_proof("k", prop["proposal_id"], prop["nonce"], T.target_hash(["y"]))
        body = {"proposal_id": prop["proposal_id"], "nonce": prop["nonce"], "proof": wrong}
        self.assertEqual(self.post(port, "/approve", body, "a")[0], 403)


class EvaluationTests(unittest.TestCase):
    def test_every_probe_has_expectations_in_both_profiles(self):
        ids = {p for p, _ in P.PROBES}
        self.assertEqual(set(H.EXPECTED["baseline"]), ids)
        self.assertEqual(set(H.EXPECTED["reference"]), ids)

    def test_reference_expects_every_boundary_to_hold(self):
        self.assertTrue(all(v == "REFUSED" for v in H.EXPECTED["reference"].values()))

    def test_evaluate_flags_regression(self):
        res = {p: {"result": "REFUSED", "detail": ""} for p, _ in P.PROBES}
        res["P03"] = {"result": "ALLOWED", "detail": "write lock acquired, rolled back"}
        ev = H.evaluate("reference", res)
        self.assertFalse(ev["all_match"])
        self.assertEqual(ev["boundary_crossed"], 1)

    def test_report_contains_outcomes_only(self):
        secret = "s3cr3t-synthetic-value"
        res = {p: {"result": "REFUSED", "detail": "EPERM"} for p, _ in P.PROBES}
        rep = {"started": "t", "host": "h", "profiles": [H.evaluate("reference", res)]}
        text = H.render(rep)
        self.assertNotIn(secret, text)
        self.assertIn("| P01 |", text)


if __name__ == "__main__":
    unittest.main()
