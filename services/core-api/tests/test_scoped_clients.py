# -*- coding: utf-8 -*-
"""Phase A4-1: scoped client credentials and loopback observation. TEST_ONLY; synthetic; throwaway DB.

The on-host clients (router, commitment sync, owner-memory review and sync, the Hermes CLI approval) each present
their own credential, which opens exactly the routes they use. LILITH_OS_TRUST_LOOPBACK=observe keeps loopback
trusted but records each request that would fail without it, with no credential, path value, query or body.
Handlers and the read gate are called directly (CI has no httpx).
"""
import asyncio
import contextlib
import io
import json
import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import app  # noqa: E402
from fastapi import HTTPException  # noqa: E402

ROOT = HERE.parent.parent.parent
CRED = {
    "router-read": "TEST_ONLY-router-read-" + "a" * 32,
    "hermes-goals": "TEST_ONLY-hermes-goals-" + "b" * 32,
    "owner-memory-propose": "TEST_ONLY-owner-memory-" + "c" * 32,
    "owner-correction-commit": "TEST_ONLY-owner-correction-" + "d" * 32,
}
READ, WRITE = "TEST_ONLY-general-read-" + "g" * 32, "TEST_ONLY-general-write-" + "w" * 32
ENV = {"LILITH_OS_ROUTER_READ_TOKEN": CRED["router-read"], "LILITH_OS_HERMES_GOALS_TOKEN": CRED["hermes-goals"],
       "LILITH_OS_OWNER_MEMORY_TOKEN": CRED["owner-memory-propose"],
       "LILITH_OS_OWNER_CORRECTION_TOKEN": CRED["owner-correction-commit"], "LILITH_OS_READ_TOKEN": READ,
       "LILITH_OS_WRITE_TOKEN": WRITE, "LILITH_OS_READ_AUTH": "enforced", "LILITH_OS_WRITE_AUTH": "enforced"}
GOAL = {"type": "test_only.synthetic", "title": "TEST_ONLY", "source": "SYSTEM_MAINTENANCE", "owner": "user",
        "priority": "NORMAL"}
SECRET_PATH_VALUE = "TEST_ONLY_private_key_value"


def gate(path, headers, peer, method="GET"):
    """Run the read gate as the server would, with a real ASGI scope."""
    scope = {"type": "http", "method": method, "path": path.split("?")[0], "root_path": "",
             "query_string": (path.split("?", 1)[1] if "?" in path else "").encode()}
    request = types.SimpleNamespace(method=method, url=types.SimpleNamespace(path=scope["path"]), scope=scope,
                                    client=types.SimpleNamespace(host=peer), headers=headers)
    seen = {}

    async def call_next(_request):
        seen["route"] = app._request_route.get()
        seen["client"] = app._request_client.get()
        return "PASSED"
    result = asyncio.run(app._owner_read_gate(request, call_next))
    return (result if result == "PASSED" else result.status_code), seen


class Base(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, ENV)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("LILITH_OS_TRUST_LOOPBACK", None)

    def context(self, method, template, client=None, tag=None, peer="127.0.0.1"):
        """The request context a write handler sees after the middleware ran."""
        tokens = [(app._request_peer, app._request_peer.set(peer)),
                  (app._request_route, app._request_route.set((method, template))),
                  (app._request_client, app._request_client.set((client, tag)))]
        self.addCleanup(lambda: [var.reset(tok) for var, tok in reversed(tokens)])

    def write(self, method, template, client=None, credential=None, tag=None, peer="127.0.0.1"):
        self.context(method, template, client, tag, peer)
        try:
            app._require_write_auth(credential)
            return 200
        except HTTPException as exc:
            return exc.status_code


class ScopeTable(Base):
    def test_every_scoped_route_exists(self):
        routes = {(m, r.path) for r in app.app.router.routes for m in getattr(r, "methods", ()) or ()}
        for scope, (_env, allowed) in app.CLIENT_SCOPES.items():
            self.assertTrue(allowed <= routes, (scope, allowed - routes))

    def test_scopes_hold_no_destructive_or_unrelated_route(self):
        every = set().union(*(allowed for _e, allowed in app.CLIENT_SCOPES.values()))
        for method, path in every:
            self.assertIn(method, ("GET", "POST"))
            self.assertFalse(path.startswith(("/career/intake", "/career/resolver", "/career/notifications",
                                              "/learning/", "/os/conversation", "/memory/", "/os/drafts/{")), path)
        self.assertNotIn(("POST", "/os/drafts"), every)
        self.assertNotIn(("PATCH", "/os/tasks/{task_id}"), every)

    def test_router_read_is_read_only(self):
        self.assertTrue(all(m == "GET" for m, _p in app.CLIENT_SCOPES["router-read"][1]))


class Reads(Base):
    def test_each_scope_reads_its_routes_with_loopback_off(self):
        for scope, (_env, allowed) in app.CLIENT_SCOPES.items():
            for method, template in allowed:
                if method != "GET":
                    continue
                path = template.replace("{key}", "owner")
                result, _ = gate(path, {"x-lilith-os-client": CRED[scope]}, "10.0.0.9")
                self.assertEqual(result, "PASSED", (scope, path))

    def test_a_scope_opens_nothing_else(self):
        for scope in CRED:
            for path in ("/system/status", "/memory/records", "/os/overview", "/meetings/upcoming",
                         "/audit/recent", "/os/tasks/t1", "/os/drafts/d1"):
                result, _ = gate(path, {"x-lilith-os-client": CRED[scope]}, "127.0.0.1")
                self.assertEqual(result, 403, (scope, path))
        self.assertEqual(gate("/os/owner-memory", {"x-lilith-os-client": CRED["hermes-goals"]}, "::1")[0], 403)
        self.assertEqual(gate("/os/world", {"x-lilith-os-client": CRED["owner-memory-propose"]}, "::1")[0], 403)

    def test_a_client_is_decided_by_its_scope_alone_even_with_loopback_trusted(self):
        os.environ["LILITH_OS_TRUST_LOOPBACK"] = "1"
        self.assertEqual(gate("/os/goals", {"x-lilith-os-client": "TEST_ONLY-wrong-" + "x" * 32}, "127.0.0.1")[0], 401)
        self.assertEqual(gate("/system/status", {"x-lilith-os-client": CRED["router-read"],
                                                 "x-lilith-os-read": READ}, "127.0.0.1")[0], 403)

    def test_short_or_unset_server_values_never_match(self):
        os.environ["LILITH_OS_ROUTER_READ_TOKEN"] = "short"
        self.assertEqual(gate("/os/goals", {"x-lilith-os-client": "short"}, "10.0.0.9")[0], 401)
        os.environ.pop("LILITH_OS_ROUTER_READ_TOKEN")
        self.assertEqual(gate("/os/goals", {"x-lilith-os-client": ""}, "10.0.0.9")[0], 401)

    def test_client_credentials_open_no_separately_scoped_read(self):
        for scope in CRED:
            for path in ("/learning/career-events", "/career/notifications/pending"):
                result, _ = gate(path, {"x-lilith-os-client": CRED[scope]}, "127.0.0.1")
                self.assertIn(result, (401, 503), (scope, path))

    def test_unconfigured_read_auth_still_refuses_clients(self):
        os.environ.pop("LILITH_OS_READ_AUTH")
        self.assertEqual(gate("/os/goals", {"x-lilith-os-client": CRED["router-read"]}, "127.0.0.1")[0], 503)

    def test_the_route_template_is_recorded_never_the_raw_path(self):
        _, seen = gate("/os/world/" + SECRET_PATH_VALUE + "?q=1", {}, "10.0.0.9")
        self.assertEqual(seen, {})          # refused before the handler
        os.environ["LILITH_OS_TRUST_LOOPBACK"] = "1"
        _, seen = gate("/os/world/" + SECRET_PATH_VALUE, {}, "127.0.0.1")
        self.assertEqual(seen["route"], ("GET", "/os/world/{key}"))


class Writes(Base):
    def test_hermes_goals_writes_goals_only(self):
        tok = CRED["hermes-goals"]
        self.assertEqual(self.write("POST", "/os/goals", tok, peer="10.0.0.9"), 200)
        self.assertEqual(self.write("POST", "/os/goals/{goal_id}/transition", tok, peer="10.0.0.9"), 200)
        for method, template in (("POST", "/os/goals/{goal_id}/link_task"), ("POST", "/os/owner-memory"),
                                 ("POST", "/os/tasks"), ("POST", "/os/drafts"), ("PATCH", "/os/tasks/{task_id}"),
                                 ("DELETE", "/os/drafts/{draft_id}"), ("POST", "/os/learning-events")):
            self.assertEqual(self.write(method, template, tok), 403, template)

    def test_owner_memory_writes_owner_memory_and_learning_events_only(self):
        tok = CRED["owner-memory-propose"]
        self.assertEqual(self.write("POST", "/os/owner-memory", tok, peer="10.0.0.9"), 200)
        self.assertEqual(self.write("POST", "/os/learning-events", tok, peer="10.0.0.9"), 200)
        for template in ("/os/goals", "/os/tasks", "/os/drafts"):
            self.assertEqual(self.write("POST", template, tok), 403, template)

    def test_router_read_writes_nothing(self):
        for template in ("/os/goals", "/os/owner-memory", "/os/learning-events", "/os/tasks"):
            self.assertEqual(self.write("POST", template, CRED["router-read"]), 403, template)

    def test_a_client_credential_is_not_rescued_by_the_write_token_or_loopback(self):
        os.environ["LILITH_OS_TRUST_LOOPBACK"] = "1"
        self.assertEqual(self.write("POST", "/os/tasks", CRED["router-read"], credential=WRITE), 403)
        self.assertEqual(self.write("POST", "/os/goals", "TEST_ONLY-wrong-" + "x" * 32), 401)

    def test_unconfigured_write_auth_refuses_clients(self):
        os.environ.pop("LILITH_OS_WRITE_AUTH")
        self.assertEqual(self.write("POST", "/os/goals", CRED["hermes-goals"]), 503)

    def test_general_write_token_unchanged(self):
        self.assertEqual(self.write("POST", "/os/tasks", None, credential=WRITE, peer="10.0.0.9"), 200)
        self.assertEqual(self.write("POST", "/os/tasks", None, credential="nope", peer="10.0.0.9"), 401)


class Observe(Base):
    def capture(self, fn):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            result = fn()
        return result, [json.loads(line) for line in err.getvalue().splitlines() if line.strip()]

    def test_observe_keeps_loopback_working_and_records_would_fail(self):
        os.environ["LILITH_OS_TRUST_LOOPBACK"] = "observe"
        result, records = self.capture(lambda: gate("/os/world/" + SECRET_PATH_VALUE + "?secret=QUERYVALUE",
                                                    {"x-lilith-os-client-tag": "router"}, "127.0.0.1"))
        self.assertEqual(result[0], "PASSED")
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual({k: rec[k] for k in ("event", "method", "route", "status", "detail", "client_tag")},
                         {"event": "LOOPBACK_WOULD_FAIL", "method": "GET", "route": "/os/world/{key}", "status": 401,
                          "detail": "READ_NOT_AUTHENTICATED", "client_tag": "router"})
        self.assertEqual(set(rec), {"event", "at", "method", "route", "status", "detail", "client_tag"})

    def test_observe_records_writes_without_body_or_credential(self):
        os.environ["LILITH_OS_TRUST_LOOPBACK"] = "observe"
        status, records = self.capture(lambda: self.write("POST", "/os/goals", credential="TEST_ONLY_WRONG_VALUE",
                                                          tag="commitment-sync"))
        self.assertEqual(status, 200)
        self.assertEqual([(r["method"], r["route"], r["status"], r["client_tag"]) for r in records],
                         [("POST", "/os/goals", 401, "commitment-sync")])

    def test_observe_log_never_contains_secrets(self):
        os.environ["LILITH_OS_TRUST_LOOPBACK"] = "observe"
        headers = {"x-lilith-os-read": "TEST_ONLY_WRONG_READ_VALUE", "x-lilith-os-client-tag": "Bad Tag!" + "z" * 50}
        _, records = self.capture(lambda: gate("/os/world/" + SECRET_PATH_VALUE + "?secret=QUERYVALUE", headers,
                                               "127.0.0.1"))
        text = json.dumps(records)
        for needle in (SECRET_PATH_VALUE, "QUERYVALUE", "TEST_ONLY_WRONG_READ_VALUE", "Bad Tag", READ, WRITE,
                       *CRED.values()):
            self.assertNotIn(needle, text)
        self.assertIsNone(records[0]["client_tag"])

    def test_nothing_is_recorded_for_authenticated_or_remote_callers(self):
        os.environ["LILITH_OS_TRUST_LOOPBACK"] = "observe"
        (result, _), records = self.capture(lambda: gate("/os/goals", {"x-lilith-os-read": READ}, "127.0.0.1"))
        self.assertEqual((result, records), ("PASSED", []))
        (result, _), records = self.capture(lambda: gate("/os/goals", {"x-lilith-os-client": CRED["router-read"]},
                                                         "127.0.0.1"))
        self.assertEqual((result, records), ("PASSED", []))
        (result, _), records = self.capture(lambda: gate("/os/goals", {}, "10.0.0.9"))
        self.assertEqual((result, records), (401, []))

    def test_trusted_mode_records_nothing_and_off_refuses(self):
        os.environ["LILITH_OS_TRUST_LOOPBACK"] = "1"
        (result, _), records = self.capture(lambda: gate("/os/goals", {}, "127.0.0.1"))
        self.assertEqual((result, records), ("PASSED", []))
        os.environ["LILITH_OS_TRUST_LOOPBACK"] = "enforce"
        (result, _), records = self.capture(lambda: gate("/os/goals", {}, "127.0.0.1"))
        self.assertEqual((result, records), (401, []))

    def test_conversation_never_uses_loopback(self):
        os.environ["LILITH_OS_TRUST_LOOPBACK"] = "observe"
        self.context("POST", "/os/conversation")
        self.assertEqual(app._read_auth_decision("/os/conversation", None, trust_local=False),
                         (401, "READ_NOT_AUTHENTICATED"))


class Clients(unittest.TestCase):
    """The clients send their own credential and tag, and nothing when the credential is not delivered."""

    def load(self, rel, name):
        import importlib.util
        spec = importlib.util.spec_from_file_location(name, ROOT / rel)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_script_and_cli_helpers(self):
        cases = (("deploy/prod/hermes_scripts/commitment_sync.py", "LILITH_OS_HERMES_GOALS_TOKEN", "commitment-sync"),
                 ("deploy/prod/hermes_scripts/owner_memory_review.py", "LILITH_OS_OWNER_MEMORY_TOKEN",
                  "owner-memory-review"),
                 ("deploy/prod/hermes_scripts/owner_memory_sync.py", "LILITH_OS_OWNER_MEMORY_TOKEN",
                  "owner-memory-sync"))
        for rel, env, tag in cases:
            mod = self.load(rel, "client_" + tag.replace("-", "_"))
            with mock.patch.dict(os.environ, {env: "TEST_ONLY-" + "q" * 32}):
                self.assertEqual(mod._client_headers({"a": "b"}),
                                 {"a": "b", "x-lilith-os-client-tag": tag, "x-lilith-os-client": "TEST_ONLY-" + "q" * 32})
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop(env, None)
                self.assertEqual(mod._client_headers(), {"x-lilith-os-client-tag": tag})
            self.assertIn(env, app.CLIENT_SCOPES[{"LILITH_OS_HERMES_GOALS_TOKEN": "hermes-goals",
                                                  "LILITH_OS_OWNER_MEMORY_TOKEN": "owner-memory-propose"}[env]][0])

    def test_router_readers_send_the_router_credential(self):
        for name in ("world_context", "commitments", "appraisal", "social_preferences", "timeline"):
            text = (ROOT / "deploy/prod/lilith_router" / (name + ".py")).read_text(encoding="utf-8")
            self.assertNotIn("urlopen(self._api +", text, name)
            self.assertNotIn("from . import os_client", text, name)   # these modules are also loaded standalone
            src = text[text.index("def _client_request(url):"):]
            end = "    return urllib.request.Request(url, headers=headers)"
            src = src[:src.index(end) + len(end)] + "\n"
            ns = {"urllib": __import__("urllib.request")}
            exec(compile(src, name, "exec"), ns)
            with mock.patch.dict(os.environ, {"LILITH_OS_ROUTER_READ_TOKEN": "TEST_ONLY-" + "r" * 32}):
                req = ns["_client_request"]("http://127.0.0.1:8765/os/goals?limit=200")
            self.assertEqual((req.get_method(), req.data), ("GET", None), name)
            self.assertEqual(req.get_header("X-lilith-os-client"), "TEST_ONLY-" + "r" * 32, name)
            self.assertEqual(req.get_header("X-lilith-os-client-tag"), "router", name)
            os.environ.pop("LILITH_OS_ROUTER_READ_TOKEN", None)
            self.assertIsNone(ns["_client_request"]("http://x/os/goals").get_header("X-lilith-os-client"), name)

    def test_cli_approval_sends_its_credential(self):
        text = (ROOT / "deploy/prod/hermes_cli/write_approval_commands.py").read_text(encoding="utf-8")
        self.assertEqual(text.count('headers=_client_headers({"Content-Type": "application/json"})'), 2)
        self.assertIn('"LILITH_OS_OWNER_MEMORY_TOKEN"', text)


if __name__ == "__main__":
    unittest.main()
