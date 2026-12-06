# -*- coding: utf-8 -*-
"""Gmail credential access for the career identity (Phase A4-c2). TEST_ONLY; synthetic tokens; no network.

A fake token endpoint and Gmail profile stand in for Google. Covers the pinned client, ignored token_uri, approved and
narrowed scopes, the pinned account, read-only handling (the token file is never written), loud failures without
secrets, the config, and compatibility with the historical extractor's fetch_account (executed from the preserved
source with a fake Gmail service).
"""
import ast
import hashlib
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
CAREER = REPO / "deploy" / "prod" / "career"
HISTORY = REPO / "integrations" / "hermes" / "history" / "prod" / "hermes-home" / "lilith-os" / "apps" / "career"
sys.path.insert(0, str(CAREER))
import gmail_credentials as gc  # noqa: E402

CLIENT_ID = "TEST_ONLY-client-123.apps.example.test"
SECRET = "TEST_ONLY-client-secret-" + "s" * 20
REFRESH = "TEST_ONLY-refresh-token-" + "r" * 30
ACCESS = "TEST_ONLY-access-token-" + "a" * 30
ADDRESS = "Owner.Primary@example.test"
CAL = ("https://www.googleapis.com/auth/calendar.calendarlist.readonly",
       "https://www.googleapis.com/auth/calendar.events.readonly")
GRANTED = [gc.GMAIL_READONLY, *CAL]


def sha(v):
    return hashlib.sha256(v.encode()).hexdigest()


class FakeGoogle:
    """The token endpoint and the Gmail profile. Records every request."""

    def __init__(self, token_status=200, token_body=None, profile_status=200, address=ADDRESS):
        self.calls = []
        self.token_status, self.profile_status, self.address = token_status, profile_status, address
        self.token_body = token_body

    def __call__(self, method, url, data, headers):
        self.calls.append((method, url, data, headers))
        if url == gc.TOKEN_ENDPOINT:
            form = dict(p.split("=", 1) for p in data.decode().split("&"))
            body = self.token_body if self.token_body is not None else {
                "access_token": ACCESS, "expires_in": 3599, "token_type": "Bearer",
                "scope": gc.GMAIL_READONLY if "scope" in form else " ".join(GRANTED)}
            return self.token_status, body
        if url == gc.PROFILE_ENDPOINT:
            if headers.get("Authorization") != f"Bearer {ACCESS}":
                return 401, {}
            return self.profile_status, {"emailAddress": self.address} if self.profile_status == 200 else {}
        return 599, {}

    def form(self):
        from urllib.parse import parse_qs
        return {k: v[0] for k, v in parse_qs(self.calls[0][2].decode()).items()}


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.write_token()
        self.config = {"slots": {"primary": {"client_id_sha256": sha(CLIENT_ID),
                                             "account_sha256": sha(ADDRESS.lower())}},
                       "refresh_scope": "gmail.readonly"}

    def write_token(self, slot="primary", **override):
        token = {"type": "authorized_user", "client_id": CLIENT_ID, "client_secret": SECRET, "refresh_token": REFRESH,
                 "token": "TEST_ONLY-stale-access", "token_uri": "https://attacker.example.test/token",
                 "scopes": GRANTED, "expiry": "2000-01-01T00:00:00Z"}
        token.update(override)
        token = {k: v for k, v in token.items() if v is not None}
        path = Path(self.dir, f"gmail_{slot}")
        path.write_text(json.dumps(token), encoding="utf-8")
        return path

    def fails(self, reason, google=None, slot="primary"):
        google = google or FakeGoogle()
        with self.assertRaises(gc.GmailCredentialError) as caught:
            gc.obtain(slot, self.dir, self.config, http=google)
        exc = caught.exception
        self.assertEqual(exc.reason, reason)
        for secret in (SECRET, REFRESH, ACCESS, ADDRESS, ADDRESS.lower(), CLIENT_ID):
            self.assertNotIn(secret, str(exc))
            self.assertNotIn(secret, gc.degraded_line(exc))
        return google


class Obtain(Base):
    def test_a_valid_token_is_refreshed_in_memory_and_the_file_is_untouched(self):
        path = Path(self.dir, "gmail_primary")
        before, mtime = path.read_bytes(), path.stat().st_mtime_ns
        google = FakeGoogle()
        access = gc.obtain("primary", self.dir, self.config, http=google)
        self.assertEqual(access.bearer(), ACCESS)
        self.assertEqual(access.scopes, frozenset({gc.GMAIL_READONLY}))
        self.assertNotIn(ACCESS, repr(access))
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), (before, mtime))
        self.assertEqual(sorted(os.listdir(self.dir)), ["gmail_primary"])  # nothing else written

    def test_the_fixed_endpoint_is_used_and_token_uri_is_ignored(self):
        google = FakeGoogle()
        gc.obtain("primary", self.dir, self.config, http=google)
        self.assertEqual([c[1] for c in google.calls], [gc.TOKEN_ENDPOINT, gc.PROFILE_ENDPOINT])
        self.assertEqual(google.form(), {"grant_type": "refresh_token", "client_id": CLIENT_ID,
                                         "client_secret": SECRET, "refresh_token": REFRESH,
                                         "scope": gc.GMAIL_READONLY})
        self.assertFalse(any("attacker" in c[1] for c in google.calls))

    def test_an_unpinned_client_is_refused_before_any_request(self):
        self.write_token(client_id="TEST_ONLY-other-client.apps.example.test")
        self.assertEqual(self.fails("client_not_pinned").calls, [])

    def test_scopes_must_be_approved_and_include_gmail_readonly(self):
        cases = [(None, "scopes_missing"), ([], "scopes_missing"), ("", "scopes_missing"),
                 ([*GRANTED, "https://www.googleapis.com/auth/gmail.modify"], "scopes_not_approved"),
                 (["https://mail.google.com/"], "scopes_not_approved"),
                 (list(CAL), "gmail_readonly_missing"), ([1, 2], "scopes_missing")]
        for scopes, reason in cases:
            with self.subTest(scopes=scopes):
                self.write_token(scopes=scopes)
                self.assertEqual(self.fails(reason).calls, [])
        self.write_token(scopes=" ".join(GRANTED))  # the space-separated form is accepted
        gc.obtain("primary", self.dir, self.config, http=FakeGoogle())

    def test_the_refreshed_token_must_be_narrowed_and_approved(self):
        self.fails("refresh_scope_not_narrowed", FakeGoogle(token_body={"access_token": ACCESS, "expires_in": 60,
                                                                        "scope": " ".join(GRANTED)}))
        self.fails("scopes_not_approved", FakeGoogle(token_body={
            "access_token": ACCESS, "scope": gc.GMAIL_READONLY + " https://www.googleapis.com/auth/drive"}))
        self.fails("refresh_failed_no_token", FakeGoogle(token_body={"scope": gc.GMAIL_READONLY}))

    def test_granted_mode_requests_no_scope_and_accepts_the_approved_grant(self):
        self.config["refresh_scope"] = "granted"
        google = FakeGoogle()
        access = gc.obtain("primary", self.dir, self.config, http=google)
        self.assertNotIn("scope", google.form())
        self.assertEqual(access.scopes, frozenset(GRANTED))

    def test_the_mailbox_must_be_the_pinned_account(self):
        self.fails("account_not_pinned", FakeGoogle(address="someone.else@example.test"))
        gc.obtain("primary", self.dir, self.config, http=FakeGoogle(address=" OWNER.PRIMARY@EXAMPLE.TEST "))

    def test_refresh_and_profile_failures_are_loud(self):
        self.fails("invalid_grant", FakeGoogle(token_status=400, token_body={"error": "invalid_grant"}))
        self.fails("refresh_failed_401", FakeGoogle(token_status=401, token_body={"error": "unauthorized_client"}))
        self.fails("refresh_failed_0", FakeGoogle(token_status=0, token_body={}))
        self.fails("profile_failed_403", FakeGoogle(profile_status=403))

    def test_malformed_or_missing_tokens_are_refused(self):
        self.config["slots"]["secondary"] = dict(self.config["slots"]["primary"])
        self.fails("token_missing", slot="secondary")
        Path(self.dir, "gmail_primary").write_text("{not json", encoding="utf-8")
        self.fails("token_invalid")
        Path(self.dir, "gmail_primary").write_text("[]", encoding="utf-8")
        self.fails("token_invalid")
        Path(self.dir, "gmail_primary").write_bytes(b" " * (gc.MAX_TOKEN_BYTES + 1))
        self.fails("token_invalid")
        self.write_token(type="service_account")
        self.fails("token_type_not_authorized_user")
        for field in ("client_id", "client_secret", "refresh_token"):
            self.write_token(**{field: None})
            self.assertEqual(self.fails(f"{field}_missing").calls, [])

    def test_an_unconfigured_slot_is_refused(self):
        self.write_token(slot="secondary")
        self.assertEqual(self.fails("slot_not_configured", slot="secondary").calls, [])


class Config(Base):
    def write(self, value):
        path = Path(self.dir, "gmail.json")
        path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
        return path

    def test_a_valid_config_loads(self):
        cfg = gc.load_config(self.write({"slots": self.config["slots"]}))
        self.assertEqual(cfg["refresh_scope"], "gmail.readonly")

    def test_invalid_configs_are_refused(self):
        pin = self.config["slots"]["primary"]
        bad = ["{", [], {}, {"slots": {}}, {"slots": {"tertiary": pin}},
               {"slots": {"primary": {"client_id_sha256": "abc", "account_sha256": pin["account_sha256"]}}},
               {"slots": {"primary": {"client_id_sha256": pin["client_id_sha256"].upper(),
                                      "account_sha256": pin["account_sha256"]}}},
               {"slots": {"primary": pin}, "refresh_scope": "all"}]
        for value in bad:
            with self.subTest(value=value), self.assertRaises(gc.GmailCredentialError):
                gc.load_config(self.write(value))
        with self.assertRaises(gc.GmailCredentialError) as caught:
            gc.load_config(Path(self.dir, "missing.json"))
        self.assertEqual(caught.exception.reason, "config_unreadable")


class ExtractorCompatibility(Base):
    """install() against the historical fetch_account, executed from the preserved source."""

    def extractor(self, decoy_dir):
        tree = ast.parse((HISTORY / "career_extractor_v2.py").read_text(encoding="utf-8"))
        wanted = {"fetch_account", "headers_of"}
        funcs = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
        self.assertEqual({f.name for f in funcs}, wanted)
        ext = types.ModuleType("career_extractor_v2_TEST_ONLY")
        ext.MAX_MESSAGES_PER_ACCOUNT = 150
        ext.redact_sensitive = lambda s: s
        ext.PRIMARY_TOKEN = Path(decoy_dir, "google_token.json")
        ext.SECONDARY_TOKEN = Path(decoy_dir, "accounts/secondary/google_token.json")
        ext.built = []

        def build(api, version, credentials, cache_discovery):
            ext.built.append((api, version, credentials))
            return FakeGmail()
        ext.build = build
        exec(compile(ast.Module(body=funcs, type_ignores=[]), "career_extractor_v2.py", "exec"), ext.__dict__)
        return ext

    def test_fetch_account_uses_only_validated_in_memory_access(self):
        decoy = tempfile.mkdtemp()
        ext = self.extractor(decoy)
        wrapped = []
        original = gc.GmailAccess.google_credentials
        gc.GmailAccess.google_credentials = lambda self: wrapped.append(self) or ("TEST_ONLY-creds", self.slot)
        self.addCleanup(setattr, gc.GmailAccess, "google_credentials", original)
        slots = gc.install(ext, cred_dir=self.dir, config=self.config, http=FakeGoogle())
        self.assertEqual(set(slots.values()), {"primary", "secondary"})
        messages = ext.fetch_account(ext.PRIMARY_TOKEN, "primary", 0)
        self.assertEqual([m["message_id"] for m in messages], ["msg-1"])
        self.assertEqual(ext.built, [("gmail", "v1", ("TEST_ONLY-creds", "primary"))])
        self.assertEqual(wrapped[0].scopes, frozenset({gc.GMAIL_READONLY}))
        self.assertEqual(os.listdir(decoy), [])  # the agent-side token path is never opened or written
        with self.assertRaises(gc.GmailCredentialError) as caught:  # secondary has no pin: loud, not skipped
            ext.fetch_account(ext.SECONDARY_TOKEN, "secondary", 0)
        self.assertEqual(caught.exception.reason, "slot_not_configured")

    def test_an_unmapped_path_or_missing_credential_directory_is_refused(self):
        ext = self.extractor(tempfile.mkdtemp())
        gc.install(ext, cred_dir=self.dir, config=self.config, http=FakeGoogle())
        with self.assertRaises(gc.GmailCredentialError):
            ext.load_credentials("/some/other/token.json")
        env = dict(os.environ)
        os.environ.pop(gc.CRED_DIR_VAR, None)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(env)))
        with self.assertRaises(gc.GmailCredentialError) as caught:
            gc.install(ext, config=self.config)
        self.assertEqual(caught.exception.reason, "credentials_directory_missing")

    @unittest.skipUnless(__import__("importlib").util.find_spec("google") and
                         __import__("importlib").util.find_spec("google.oauth2"), "google-auth not installed")
    def test_wrapped_credentials_cannot_refresh(self):
        access = gc.obtain("primary", self.dir, self.config, http=FakeGoogle())
        creds = access.google_credentials()
        self.assertEqual(creds.token, ACCESS)
        self.assertIsNone(creds.refresh_token)


class FakeGmail:
    def users(self):
        return self

    def messages(self):
        return self

    def list(self, **kw):
        return _Exec({"messages": [{"id": "msg-1"}]})

    def get(self, **kw):
        return _Exec({"id": kw["id"], "threadId": "t-1", "snippet": "TEST_ONLY snippet",
                      "payload": {"headers": [{"name": "From", "value": "hr@a.example.test"},
                                              {"name": "Subject", "value": "TEST_ONLY subject"}]}})


class _Exec:
    def __init__(self, value):
        self.value = value

    def execute(self):
        return self.value


class SourceBoundaries(unittest.TestCase):
    def test_the_module_never_writes_and_imports_only_the_standard_library(self):
        tree = ast.parse((CAREER / "gmail_credentials.py").read_text(encoding="utf-8"))
        top = {a.name for n in tree.body if isinstance(n, ast.Import) for a in n.names}
        top |= {n.module for n in tree.body if isinstance(n, ast.ImportFrom)}
        self.assertEqual(top, {"__future__", "hashlib", "json", "os", "time", "urllib.error", "urllib.parse",
                               "urllib.request", "pathlib"})
        calls = {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
        names = {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
        for writer in ("write_text", "write_bytes", "chmod", "replace", "rename", "unlink", "mkdir", "touch", "to_json"):
            self.assertNotIn(writer, calls, writer)
        self.assertNotIn("open", names)
        self.assertNotIn("token_uri", (CAREER / "gmail_credentials.py").read_text(encoding="utf-8").split('"""', 2)[2])


if __name__ == "__main__":
    unittest.main()
