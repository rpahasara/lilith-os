# -*- coding: utf-8 -*-
"""Career notification sender (Phase A4-c1b), end to end against the intake and notify handlers.

TEST_ONLY; synthetic data; throwaway DB; no network and no Discord. The intake client records stage changes through the
real intake handlers. The notify client's transport is routed into the notify handlers. Discord is a fake.
"""
import ast
import io
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
CAREER = REPO / "deploy" / "prod" / "career"
HISTORY = REPO / "integrations" / "hermes" / "history" / "prod" / "hermes-home" / "lilith-os" / "apps" / "career"
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(CAREER))
sys.path.insert(0, str(HERE))
import app  # noqa: E402
import career_notify_client as notify_mod  # noqa: E402
import career_notify_sender as sender  # noqa: E402
import career_watcher_api  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from test_career_intake import SCHEMA, TOKEN as INTAKE_TOKEN, dump, item  # noqa: E402

NOTIFY_TOKEN = "TEST_ONLY-career-notify-" + "n" * 32


def handler_call(method, url, body, headers, fail=None):
    """The notify client's transport, routed into the handlers in-process."""
    path = url.split("8765", 1)[1]
    if fail and fail(method, path):
        return 503, {"detail": "TEST_ONLY unavailable"}
    cred = headers.get(notify_mod.HEADER)
    try:
        if (method, path) == ("GET", "/career/notifications/pending"):
            return 200, app.career_notifications_pending(x_lilith_os_career_notify=cred)
        if (method, path) == ("POST", "/career/notifications/sent"):
            return 200, app.career_notifications_sent(body, x_lilith_os_career_notify=cred)
        return 404, {"detail": "Not Found"}
    except HTTPException as exc:
        return exc.status_code, {"detail": exc.detail}


class Discord:
    def __init__(self, fail_on=()):
        self.texts, self.fail_on = [], set(fail_on)

    def __call__(self, text):
        if any(f in text for f in self.fail_on):
            raise ConnectionError("TEST_ONLY discord down")
        self.texts.append(text)


class Base(unittest.TestCase):
    def setUp(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.db = Path(path)
        self.addCleanup(lambda: self.db.exists() and self.db.unlink())
        import sqlite3
        conn = sqlite3.connect(path)
        conn.executescript(SCHEMA)
        conn.close()
        patch_db = mock.patch.object(app, "DB", self.db)
        patch_db.start()
        self.addCleanup(patch_db.stop)
        patch_env = mock.patch.dict(os.environ, {"LILITH_OS_CAREER_INTAKE_TOKEN": INTAKE_TOKEN,
                                                 "LILITH_OS_CAREER_NOTIFY_TOKEN": NOTIFY_TOKEN})
        patch_env.start()
        self.addCleanup(patch_env.stop)
        for name in ("LILITH_WORLD_ERASURE_LEDGER", "LILITH_WORLD_ERASURE_KEY"):
            os.environ.pop(name, None)
        self.lines = []

    def client(self, fail=None, token=NOTIFY_TOKEN):
        return notify_mod.CareerNotifyClient(token=token, api="http://127.0.0.1:8765",
                                             call=lambda m, u, b, h: handler_call(m, u, b, h, fail))

    def record(self, *items):
        return app.career_intake({"items": list(items)}, x_lilith_os_career_intake=INTAKE_TOKEN)["stage_changes"]

    def flags(self):
        return {r["id"]: json.loads(r["metadata_json"]) for r in dump(self.db)["os_audit_log"]}

    def run_sender(self, discord, fail=None):
        return sender.run(self.client(fail), discord, out=self.lines.append)


class Delivery(Base):
    def test_pending_notifications_are_sent_once_and_marked(self):
        c1, c2 = self.record(item("m1", stage="interview"),
                             item("m2", stage="offer", company="Synthetic Org B", email="b@b.example.test"))
        discord = Discord()
        self.assertEqual(self.run_sender(discord), {"sent": 2, "failed": 0})
        self.assertEqual(len(discord.texts), 2)
        self.assertIn("**Synthetic Org A — TEST_ONLY Engineer**", discord.texts[0])
        self.assertIn("`new` → **interview**", discord.texts[0])
        for c in (c1, c2):
            self.assertEqual(self.flags()[c["audit_id"]]["notification_sent"], 1)
        self.assertEqual(self.run_sender(discord), {"sent": 0, "failed": 0})  # nothing twice
        self.assertEqual(len(discord.texts), 2)

    def test_a_discord_failure_stays_pending_and_is_retried_next_run(self):
        c1, c2 = self.record(item("m1", stage="interview"),
                             item("m2", stage="offer", company="Synthetic Org B", email="b@b.example.test"))
        self.assertEqual(self.run_sender(Discord(fail_on={"Org B"})), {"sent": 1, "failed": 1})
        self.assertEqual(self.flags()[c1["audit_id"]]["notification_sent"], 1)
        self.assertNotIn("notification_sent", self.flags()[c2["audit_id"]])
        self.assertTrue(any("CAREER NOTIFY DISCORD ERROR" in line for line in self.lines))
        retry = Discord()
        self.assertEqual(self.run_sender(retry), {"sent": 1, "failed": 0})
        self.assertEqual(len(retry.texts), 1)
        self.assertIn("Synthetic Org B", retry.texts[0])

    def test_a_failure_is_attempted_once_per_run(self):
        self.record(item("m1", stage="interview"))
        calls = []

        def send(text):
            calls.append(text)
            raise ConnectionError("TEST_ONLY discord down")
        self.assertEqual(sender.run(self.client(), send, out=self.lines.append), {"sent": 0, "failed": 1})
        self.assertEqual(len(calls), 1)

    def test_a_refusing_or_unreachable_api_marks_nothing(self):
        self.record(item("m1", stage="interview"))
        discord = Discord()
        with self.assertRaises(notify_mod.NotifyError):
            self.run_sender(discord, fail=lambda m, p: m == "GET")
        self.assertEqual(discord.texts, [])
        with self.assertRaises(notify_mod.NotifyError):
            self.run_sender(discord, fail=lambda m, p: m == "POST")
        self.assertEqual(len(discord.texts), 1)  # sent, then marking failed: the run stops
        (audit_id,) = self.flags()
        self.assertNotIn("notification_sent", self.flags()[audit_id])
        again = Discord()
        self.assertEqual(self.run_sender(again), {"sent": 1, "failed": 0})  # sent once more, then marked
        self.assertEqual(len(again.texts), 1)

    def test_a_backlog_beyond_one_page_is_delivered_in_rounds(self):
        n = app.CAREER_NOTIFY_MAX * 2 + 7
        self.record(*[item(f"m{i}", stage="interview", company=f"Synthetic Org {i}", email=f"r{i}@x.example.test")
                      for i in range(n)])
        discord = Discord()
        self.assertEqual(self.run_sender(discord), {"sent": n, "failed": 0})
        self.assertEqual(len(set(discord.texts)), n)

    def test_the_wrong_credential_is_refused_and_never_echoed(self):
        self.record(item("m1", stage="interview"))
        for token in (INTAKE_TOKEN, "TEST_ONLY-wrong-secret-" + "z" * 30):
            with self.assertRaises(notify_mod.NotifyError) as caught:
                sender.run(self.client(token=token), Discord(), out=self.lines.append)
            self.assertNotIn(token, str(caught.exception))
            self.assertIn("401", str(caught.exception))

    def test_an_unexpected_response_shape_is_refused(self):
        bad = notify_mod.CareerNotifyClient(token=NOTIFY_TOKEN, api="http://127.0.0.1:8765",
                                            call=lambda m, u, b, h: (200, {"notifications": [{"audit_id": 1}]}))
        with self.assertRaises(notify_mod.NotifyError):
            bad.pending()


class MessageText(Base):
    def historical_message(self, previous, company, role, change):
        """Evaluate the message expression of the historical career_watcher.notify_stage_changes."""
        tree = ast.parse((HISTORY / "career_watcher.py").read_text(encoding="utf-8"))
        fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "notify_stage_changes")
        assign = next(n for n in ast.walk(fn) if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "message")
        code = compile(ast.Expression(assign.value), "career_watcher.py", "eval")
        return eval(code, {}, {"previous": previous, "company": company, "role": role, "change": change})

    def test_the_text_equals_the_historical_watcher(self):
        cases = [(None, "interview", 0.96), ("screening", "offer", 0.5), ("applied", "rejected", 1.0)]
        for previous, new, conf in cases:
            n = {"audit_id": 1, "application_id": 2, "company": "Synthetic Org A", "role": "TEST_ONLY Engineer",
                 "previous_stage": previous, "new_stage": new, "confidence": conf, "created_at": "x"}
            expected = self.historical_message(previous or "new", n["company"], n["role"],
                                               {"new_stage": new, "confidence": conf})
            self.assertEqual(sender.format_message(n), expected)


class Watcher(Base):
    def test_the_watcher_sends_nothing_and_marks_nothing(self):
        self.record(item("m1", stage="interview"))
        change = {"audit_id": 1, "application_id": 1, "company": "Synthetic Org A", "role": "TEST_ONLY Engineer",
                  "previous_stage": None, "new_stage": "interview", "source": "python", "confidence": 0.9}
        output = "CAREER_STAGE_CHANGE_JSON " + json.dumps(change) + "\nCAREER INGEST OK career=0"
        trap = types.ModuleType("discord_notifier")
        trap.send_discord = mock.Mock(side_effect=AssertionError("the watcher must not send"))
        with mock.patch.dict(sys.modules, {"discord_notifier": trap}), \
                mock.patch.object(career_watcher_api, "run", return_value=output), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
            career_watcher_api.main()
        trap.send_discord.assert_not_called()
        self.assertIn("CAREER NOTIFY stage_changes=1 delivery=career_notify_sender", stdout.getvalue())
        self.assertTrue(self.flags()[1]["notification_pending"])

    @staticmethod
    def code_of(name):
        """Imported modules, names and string constants of a script, its docstrings left out."""
        tree = ast.parse((CAREER / name).read_text(encoding="utf-8"))
        docs = {id(n.body[0].value) for n in ast.walk(tree)
                if isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef)) and n.body
                and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
        imports, words = set(), set()
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                imports |= {a.name for a in n.names}
            elif isinstance(n, ast.ImportFrom):
                imports.add(n.module)
            elif isinstance(n, ast.Name):
                words.add(n.id)
            elif isinstance(n, ast.Attribute):
                words.add(n.attr)
            elif isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs:
                words.add(n.value)
        return imports, " ".join(sorted(words)).lower()

    def test_the_watcher_holds_no_discord_or_notify_credential(self):
        imports, code = self.code_of("career_watcher_api.py")
        self.assertEqual(imports & {"discord_notifier", "career_notify_client", "career_intake_client"}, set())
        for needle in ("send_discord", "discord_bot", "productivity", ".hermes/automation", "notify_token"):
            self.assertNotIn(needle, code, needle)

    def test_the_sender_holds_only_the_notify_credential(self):
        allowed = {"career_notify_client.py": {"__future__", "json", "os", "urllib.error", "urllib.request", "pathlib"},
                   "career_notify_sender.py": {"__future__", "sys", "datetime", "pathlib", "career_notify_client",
                                               "discord_notifier"}}
        for name, modules in allowed.items():
            imports, code = self.code_of(name)
            self.assertEqual(imports, modules, name)
            for needle in ("sqlite", "lilith.db", "career_intake", "career-intake", "career_resolver",
                           "career-resolver", "google", "gmail", "hermes", "x-lilith-os-write", "x-lilith-os-read"):
                self.assertNotIn(needle, code.replace(".hermes/automation/productivity", ""), f"{name}: {needle}")


class Client(Base):
    def test_token_comes_from_the_credential_directory_first(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "career_notify_token").write_text("from-credential-dir\n", encoding="utf-8")
            self.assertEqual(notify_mod.load_token({notify_mod.CRED_DIR_VAR: d, "LILITH_CAREER_NOTIFY_TOKEN": "env"}),
                             "from-credential-dir")
        self.assertEqual(notify_mod.load_token({"LILITH_CAREER_NOTIFY_TOKEN": "env"}), "env")
        with self.assertRaises(notify_mod.NotifyError):
            notify_mod.load_token({})

    def test_an_empty_mark_makes_no_call(self):
        c = notify_mod.CareerNotifyClient(token=NOTIFY_TOKEN, call=mock.Mock(side_effect=AssertionError))
        self.assertEqual(c.sent([]), 0)


if __name__ == "__main__":
    unittest.main()
