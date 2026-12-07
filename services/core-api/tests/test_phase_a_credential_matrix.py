# -*- coding: utf-8 -*-
"""Phase A credential matrix (A2 + A2b + A3 together). TEST_ONLY; synthetic; throwaway DBs.

Every scoped route is tried with every credential, under the production posture (write and read auth enforced,
loopback trust ON, caller on loopback) and with loopback off. A scoped route must accept only its own credential,
and the scoped credentials must open nothing else. The existing loopback consumers (router world context, Goals,
owner memory) must keep working exactly as before. Handlers and the read gate are called directly (no httpx in CI).
"""
import asyncio
import json
import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
import app  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from test_career_intake import item, new_db  # noqa: E402

CRED = {
    "intake": "TEST_ONLY-career-intake-" + "c" * 32,
    "resolver": "TEST_ONLY-career-resolver-" + "r" * 32,
    "learning": "TEST_ONLY-learning-read-" + "l" * 32,
    "read": "TEST_ONLY-general-read-" + "g" * 32,
    "write": "TEST_ONLY-general-write-" + "w" * 32,
}
ENV = {"LILITH_OS_CAREER_INTAKE_TOKEN": CRED["intake"], "LILITH_OS_CAREER_RESOLVER_TOKEN": CRED["resolver"],
       "LILITH_OS_LEARNING_READ_TOKEN": CRED["learning"], "LILITH_OS_READ_TOKEN": CRED["read"],
       "LILITH_OS_WRITE_TOKEN": CRED["write"], "LILITH_OS_READ_AUTH": "enforced", "LILITH_OS_WRITE_AUTH": "enforced"}

# Scoped POST routes: (handler, header keyword, owning credential, minimal body).
SCOPED_POSTS = {
    "/career/intake": (app.career_intake, "x_lilith_os_career_intake", "intake", {"items": [item("m-matrix")]}),
    "/career/intake/seen": (app.career_intake_seen, "x_lilith_os_career_intake", "intake", {"message_ids": ["m"]}),
    "/career/intake/notified": (app.career_intake_notified, "x_lilith_os_career_intake", "intake", {"audit_ids": [1]}),
    "/career/resolver/snapshot": (app.career_resolver_snapshot, "x_lilith_os_career_resolver", "resolver", {}),
    "/career/resolver/merge": (app.career_resolver_merge, "x_lilith_os_career_resolver", "resolver",
                               {"merges": [{"keep_id": 1, "remove_id": 2, "source": "python", "confidence": 0.99,
                                            "reason": "TEST_ONLY", "keep_revision": "0" * 64,
                                            "remove_revision": "0" * 64}]}),
}
SCOPED_GETS = {"/learning/career-events": "learning", "/learning/commitments": "learning"}
SCOPED_HEADERS = {"intake": "x-lilith-os-career-intake", "resolver": "x-lilith-os-career-resolver",
                  "learning": "x-lilith-os-learning-read", "read": "x-lilith-os-read", "write": "x-lilith-os-write"}
# GET routes the existing loopback consumers call without a token (router world context, appraisal, commitments,
# timeline, social preferences, commitment sync, owner-memory review).
LOOPBACK_CONSUMER_GETS = ("/os/world", "/os/goals", "/os/goals/focus", "/os/tasks", "/os/drafts",
                          "/career/applications", "/os/owner-memory", "/os/learning-events")


def gate(path, headers, peer):
    request = types.SimpleNamespace(method="GET", url=types.SimpleNamespace(path=path),
                                    client=types.SimpleNamespace(host=peer), headers=headers)

    async def call_next(_request):
        return "PASSED"
    result = asyncio.run(app._owner_read_gate(request, call_next))
    return result if result == "PASSED" else result.status_code


class Matrix(unittest.TestCase):
    def setUp(self):
        self.db = new_db()
        self.addCleanup(lambda: self.db.exists() and self.db.unlink())
        for patcher in (mock.patch.object(app, "DB", self.db), mock.patch.dict(os.environ, ENV)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def posture(self, loopback):
        if loopback:
            os.environ["LILITH_OS_TRUST_LOOPBACK"] = "1"
        else:
            os.environ.pop("LILITH_OS_TRUST_LOOPBACK", None)
        token = app._request_peer.set("127.0.0.1" if loopback else "10.0.0.9")
        self.addCleanup(app._request_peer.reset, token)
        return "127.0.0.1" if loopback else "10.0.0.9"

    def call(self, handler, kw, cred, body):
        try:
            handler(json.loads(json.dumps(body)), **{kw: cred})
            return "OK"
        except HTTPException as exc:
            return exc.status_code

    def test_routes_under_test_exist(self):
        paths = {getattr(r, "path", None) for r in app.app.routes}
        for path in list(SCOPED_POSTS) + list(SCOPED_GETS) + list(LOOPBACK_CONSUMER_GETS):
            self.assertIn(path, paths)

    def test_scoped_posts_accept_only_their_own_credential(self):
        for loopback in (True, False):
            self.posture(loopback)
            for path, (handler, kw, owner, body) in SCOPED_POSTS.items():
                for name, cred in list(CRED.items()) + [("none", None)]:
                    got = self.call(handler, kw, cred, body)
                    if name == owner:
                        self.assertNotIn(got, (401, 503), (path, name, loopback))
                    else:
                        self.assertEqual(got, 401, (path, name, loopback))

    def test_scoped_gets_accept_only_the_learning_credential_at_the_gate(self):
        for loopback in (True, False):
            peer = self.posture(loopback)
            for path, owner in SCOPED_GETS.items():
                for name, cred in CRED.items():
                    got = gate(path, {SCOPED_HEADERS[name]: cred}, peer)
                    self.assertEqual(got, "PASSED" if name == owner else 401, (path, name, loopback))
                self.assertEqual(gate(path, {}, peer), 401, (path, "none", loopback))

    def test_scoped_credentials_open_no_general_route(self):
        peer = self.posture(False)
        for name in ("intake", "resolver", "learning"):
            for path in LOOPBACK_CONSUMER_GETS:
                self.assertEqual(gate(path, {"x-lilith-os-read": CRED[name]}, peer), 401, (path, name))
                self.assertEqual(gate(path, {SCOPED_HEADERS[name]: CRED[name]}, peer), 401, (path, name))
            self.assertEqual(self.call(app.create_task, "x_lilith_os_write", CRED[name], {}), 401, name)

    def test_existing_loopback_consumers_keep_working(self):
        peer = self.posture(True)
        for path in LOOPBACK_CONSUMER_GETS:
            self.assertEqual(gate(path, {}, peer), "PASSED", path)
        app._require_write_auth(None)  # loopback writes (proposals, Goals, owner memory) are unchanged
        peer = self.posture(False)
        for path in LOOPBACK_CONSUMER_GETS:
            self.assertEqual(gate(path, {"x-lilith-os-read": CRED["read"]}, peer), "PASSED", path)
            self.assertEqual(gate(path, {}, peer), 401, path)
        self.assertEqual(gate("/health", {}, peer), "PASSED")


if __name__ == "__main__":
    unittest.main()
