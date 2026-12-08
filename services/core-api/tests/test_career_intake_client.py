# -*- coding: utf-8 -*-
"""Career intake client, ingestion and watcher (Phase A2), end to end against the intake handlers.

TEST_ONLY; synthetic messages; throwaway DB; no network, no Gmail, no model, no Discord. The client's transport is
routed straight into the Core API handlers, so this exercises the real validation and transaction code.
"""
import os
import sys
import tempfile
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
CAREER = REPO / "deploy" / "prod" / "career"
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(CAREER))
sys.path.insert(0, str(HERE))
import app  # noqa: E402
import career_ingest_api  # noqa: E402
import career_intake_client as client_mod  # noqa: E402
import career_watcher_api  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from test_career_intake import SCHEMA, TOKEN, dump  # noqa: E402

ROUTES = {"/career/intake": app.career_intake, "/career/intake/seen": app.career_intake_seen,
          "/career/intake/notified": app.career_intake_notified}


def handler_post(url, body, headers, fail=None):
    """The client's transport, routed into the handlers in-process."""
    path = url.split("8765", 1)[1]
    if fail and fail(path):
        return 503, {"detail": "TEST_ONLY unavailable"}
    try:
        return 200, ROUTES[path](body, x_lilith_os_career_intake=headers.get(client_mod.HEADER))
    except HTTPException as exc:
        return exc.status_code, {"detail": exc.detail}


RECEIVED_KEY = "_test_gmail_received_epoch"


def message(mid, account="primary", subject="TEST_ONLY interview invitation", sender="Synthetic Recruiter <hr@a.example.test>",
            received=None):
    # RECEIVED_KEY is the fake Gmail's own receipt time (internalDate); it is not part of the extractor's message.
    # None: no receipt time, served by every fetch (tests that do not exercise the window, and their importers).
    return {"account": account, "message_id": mid, "thread_id": f"t-{mid}", "sender": sender,
            "recipient": "owner@example.test", "subject": subject, "snippet": f"TEST_ONLY snippet {mid}", "date": "",
            RECEIVED_KEY: received}


def fake_extractor(mail, classify=None):
    """The extractor's fetch/classify/counterparty/cursor surface, synthetic. fetch_account serves what Gmail's
    `after:<since>` query serves: only messages received after `since` (a message with no receipt time is always
    served)."""
    ext = types.SimpleNamespace(LOOKBACK_DAYS=60, INGEST_OVERLAP_SECONDS=600, PRIMARY_TOKEN="p", SECONDARY_TOKEN="s")
    ext.state = {"accounts": {}}
    ext.saved = []
    ext.classified = []
    ext.windows = {}

    def fetch_account(_token, account, since):
        ext.windows[account] = since
        return [m for m in mail if m["account"] == account and (m[RECEIVED_KEY] is None or m[RECEIVED_KEY] > since)]

    def default_classify(m):
        ext.classified.append(m["message_id"])
        if "newsletter" in m["subject"]:
            return {"decision": "ignore", "source": "python_noise", "model_calls": 0}
        return {"decision": "career", "company": "Synthetic Org A", "domain": "a.example.test",
                "role": "TEST_ONLY Engineer", "stage": "interview", "recruiter_name": "Synthetic Recruiter",
                "confidence": 0.96, "source": "python", "model_calls": 0}
    ext.fetch_account = fetch_account
    ext.classify = classify or default_classify
    ext.counterparty = lambda m: {"direction": "incoming", "email": "hr@a.example.test", "name": "Synthetic Recruiter"}
    ext.load_ingest_state = lambda: {"accounts": {k: dict(v) for k, v in ext.state["accounts"].items()}}

    def save(state):
        ext.saved.append(state)
        ext.state = state
    ext.save_ingest_state = save
    return ext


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
        patch_env = mock.patch.dict(os.environ, {"LILITH_OS_CAREER_INTAKE_TOKEN": TOKEN})
        patch_env.start()
        self.addCleanup(patch_env.stop)
        self.lines = []

    def client(self, fail=None, token=TOKEN):
        return client_mod.CareerIntakeClient(token=token, api="http://127.0.0.1:8765",
                                             post=lambda u, b, h: handler_post(u, b, h, fail))


class Ingestion(Base):
    NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)

    def test_first_run_records_and_then_advances_the_cursor(self):
        ext = fake_extractor([message("m1"), message("m2", subject="TEST_ONLY newsletter"),
                              message("m3", account="secondary")])
        result = career_ingest_api.run(ext, self.client(), now=self.NOW, out=self.lines.append)
        self.assertEqual(result["counts"]["career"], 2)
        self.assertEqual(result["counts"]["ignored"], 1)
        self.assertEqual(len(ext.saved), 1)
        self.assertEqual(ext.state["accounts"]["primary"]["last_scan_epoch"], int(self.NOW.timestamp()))
        d = dump(self.db)
        self.assertEqual(sorted(a["source_message_id"] for a in d["career_activities"]), ["m1", "m3"])
        self.assertTrue(any(line.startswith("CAREER_STAGE_CHANGE application_id=") for line in self.lines))
        self.assertTrue(self.lines[-1].startswith("CAREER INTELLIGENCE V2 OK scanned=3 career=2 ignored=1"))
        self.assertEqual(len(career_watcher_api.parse_changes("\n".join(self.lines))), 1)

    def test_second_run_skips_recorded_messages_before_classifying(self):
        mail = [message("m1"), message("m2")]
        ext = fake_extractor(mail)
        career_ingest_api.run(ext, self.client(), now=self.NOW, out=self.lines.append)
        ext.classified.clear()
        result = career_ingest_api.run(ext, self.client(), now=self.NOW, out=self.lines.append)
        self.assertEqual(ext.classified, [])
        self.assertEqual((result["counts"]["career"], result["counts"]["duplicates"]), (0, 2))
        self.assertEqual(ext.windows["primary"], int(self.NOW.timestamp()) - 600)  # overlap re-read, as before

    def test_a_failed_submit_keeps_the_cursor_and_the_retry_records_once(self):
        ext = fake_extractor([message("m1"), message("m2")])
        with self.assertRaises(client_mod.IntakeError):
            career_ingest_api.run(ext, self.client(fail=lambda p: p == "/career/intake"), now=self.NOW,
                                  out=self.lines.append)
        self.assertEqual(ext.saved, [])
        self.assertEqual(dump(self.db)["career_activities"], [])
        career_ingest_api.run(ext, self.client(), now=self.NOW, out=self.lines.append)
        self.assertEqual(len(dump(self.db)["career_activities"]), 2)

    def test_an_unreachable_or_refusing_api_stops_before_classification(self):
        ext = fake_extractor([message("m1")])
        with self.assertRaises(client_mod.IntakeError):
            career_ingest_api.run(ext, self.client(token="wrong-" + "x" * 40), now=self.NOW, out=self.lines.append)
        self.assertEqual((ext.classified, ext.saved), ([], []))

    def failing_extractor(self, mail, failing):
        """The isolated classifier's failure counter (ext.subprocess.failures), failing for the named ids."""
        ext = fake_extractor(mail)
        ext.subprocess = types.SimpleNamespace(failures=0)
        base = ext.classify

        def classify(m):
            if m["message_id"] in failing:               # what the extractor returns when the model call fails
                ext.classified.append(m["message_id"])
                ext.subprocess.failures += 1
                return {"decision": "ignore", "source": "lilith_ignore", "model_calls": 1}
            return base(m)
        ext.classify = classify
        return ext

    def test_a_failed_classification_is_retrieved_by_a_later_run_and_recorded_once(self):
        now, h = int(self.NOW.timestamp()), 3600
        previous = now - h                                       # the cursor the last successful run left
        mail = [message("m1", received=previous + 600), message("m2", received=previous + 1200),
                message("m3", account="secondary", received=previous + 300)]
        ext = self.failing_extractor(mail, {"m2"})
        ext.state = {"accounts": {"primary": {"last_scan_epoch": previous},
                                  "secondary": {"last_scan_epoch": previous}}}
        result = career_ingest_api.run(ext, self.client(), now=self.NOW, out=self.lines.append)
        self.assertEqual(ext.windows, {"primary": previous - 600, "secondary": previous - 600})
        self.assertEqual((result["counts"]["career"], result["counts"]["ignored"],
                          result["counts"]["classifier_failed"]), (2, 0, 1))
        self.assertTrue(self.lines[-1].endswith("classifier_failed=1"))
        self.assertEqual(sorted(a["source_message_id"] for a in dump(self.db)["career_activities"]), ["m1", "m3"])
        self.assertEqual(ext.state["accounts"]["primary"]["last_scan_epoch"], previous)   # held: m2 still to read
        self.assertEqual(ext.state["accounts"]["secondary"]["last_scan_epoch"], now)      # nothing failed there
        # Control: had the cursor advanced to now, the next run's window would no longer contain m2.
        self.assertLessEqual(mail[1][RECEIVED_KEY], now - 600)

        # One hour later the provider answers again, and one new message has arrived.
        later = now + h
        mail.append(message("m4", received=now + 1800))
        ext2 = fake_extractor(mail)
        ext2.state = ext.state
        result = career_ingest_api.run(ext2, self.client(), now=datetime.fromtimestamp(later, timezone.utc),
                                       out=self.lines.append)
        self.assertEqual(ext2.windows, {"primary": previous - 600, "secondary": now - 600})
        self.assertEqual(ext2.classified, ["m2", "m4"])          # m1 recorded: skipped before any model call
        self.assertEqual((result["counts"]["career"], result["counts"]["duplicates"]), (2, 1))
        activities = [a["source_message_id"] for a in dump(self.db)["career_activities"]]
        self.assertEqual(sorted(activities), ["m1", "m2", "m3", "m4"])                    # each exactly once
        self.assertEqual(ext2.state["accounts"]["primary"]["last_scan_epoch"], later)

    def test_a_failure_keeps_the_previous_cursor_whatever_the_date_header_says(self):
        previous = int(self.NOW.timestamp()) - 3600
        for date in ("not a date", "Mon, 01 Jan 2018 00:00:00 +0000", "Fri, 01 Jan 2100 00:00:00 +0000", ""):
            with self.subTest(date=date):
                ext = self.failing_extractor([dict(message("m1"), date=date)], {"m1"})
                ext.state = {"accounts": {"primary": {"last_scan_epoch": previous}}}
                career_ingest_api.run(ext, self.client(), now=self.NOW, out=self.lines.append)
                self.assertEqual(ext.state["accounts"]["primary"]["last_scan_epoch"], previous)

    def test_a_failure_on_the_first_run_keeps_the_lookback_window(self):
        ext = self.failing_extractor([message("m1")], {"m1"})
        career_ingest_api.run(ext, self.client(), now=self.NOW, out=self.lines.append)
        self.assertEqual(ext.state["accounts"]["primary"]["last_scan_epoch"], ext.windows["primary"])

    def test_a_full_fetch_keeps_the_cursor_and_is_reported(self):
        now, previous = int(self.NOW.timestamp()), int(self.NOW.timestamp()) - 3 * 86400
        older = message("m-old", received=previous + 60)       # unread: beyond what one fetch returns
        newest = [message(f"m{i}", received=now - 60 * i) for i in range(1, 4)]
        mail = [older, *newest, message("s1", account="secondary")]
        ext = fake_extractor(mail)
        ext.MAX_MESSAGES_PER_ACCOUNT = 3
        base = ext.fetch_account

        def fetch(token, account, since):          # Gmail: newest first, at most the limit (primary is over it)
            got = base(token, account, since)
            return got[-3:] if account == "primary" else got
        ext.fetch_account = fetch
        ext.state = {"accounts": {"primary": {"last_scan_epoch": previous}}}
        result = career_ingest_api.run(ext, self.client(), now=self.NOW, out=self.lines.append)
        self.assertEqual(result["fetch_limit_reached"], ["primary"])
        self.assertEqual(ext.state["accounts"]["primary"]["last_scan_epoch"], previous)   # never past m-old
        self.assertEqual(ext.state["accounts"]["secondary"]["last_scan_epoch"], now)
        self.assertEqual(sorted(a["source_message_id"] for a in dump(self.db)["career_activities"]),
                         ["m1", "m2", "m3", "s1"])               # what was read is recorded, once
        self.assertEqual(self.lines[-1], f"CAREER FETCH LIMIT REACHED account=primary fetched=3 limit=3 "
                                         f"cursor_kept={previous}")
        self.assertIn("fetch_limit_reached=primary", career_ingest_api.degraded_line(result))

    def test_degraded_line_only_when_work_was_left(self):
        clean = career_ingest_api.run(fake_extractor([message("m1")]), self.client(), now=self.NOW,
                                      out=self.lines.append)
        self.assertIsNone(career_ingest_api.degraded_line(clean))
        failed = career_ingest_api.run(self.failing_extractor([message("m2")], {"m2"}), self.client(), now=self.NOW,
                                       out=self.lines.append)
        self.assertEqual(career_ingest_api.degraded_line(failed),
                         "CAREER INGEST DEGRADED classifier_failed=1 fetch_limit_reached=none "
                         "(cursor kept; read again next run)")

    def test_below_the_limit_the_cursor_advances(self):
        ext = fake_extractor([message("m1"), message("m2")])
        ext.MAX_MESSAGES_PER_ACCOUNT = 3
        result = career_ingest_api.run(ext, self.client(), now=self.NOW, out=self.lines.append)
        self.assertEqual(result["fetch_limit_reached"], [])
        self.assertEqual(ext.state["accounts"]["primary"]["last_scan_epoch"], int(self.NOW.timestamp()))

    def test_a_model_ignore_decision_still_advances_the_cursor(self):
        ext = self.failing_extractor([message("m1", subject="TEST_ONLY newsletter")], set())
        result = career_ingest_api.run(ext, self.client(), now=self.NOW, out=self.lines.append)
        self.assertEqual((result["counts"]["ignored"], result["counts"]["classifier_failed"]), (1, 0))
        self.assertEqual(ext.state["accounts"]["primary"]["last_scan_epoch"], int(self.NOW.timestamp()))

    def test_messages_recorded_by_a_concurrent_run_are_counted_as_duplicates(self):
        ext = fake_extractor([message("m1")])
        racing = self.client()

        def classify(m):  # another run records the message between our seen check and our submit
            racing.submit([client_mod.build_item(m, {"stage": "applied", "confidence": 0.5, "source": "python"}, {})])
            return {"decision": "career", "company": None, "role": None, "stage": "applied", "confidence": 0.5,
                    "source": "python", "model_calls": 0}
        ext.classify = classify
        result = career_ingest_api.run(ext, self.client(), now=self.NOW, out=self.lines.append)
        self.assertEqual((result["counts"]["career"], result["counts"]["duplicates"]), (0, 1))
        self.assertEqual(len(dump(self.db)["career_activities"]), 1)


class Client(Base):
    def test_token_comes_from_the_credential_directory_first(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "career_intake_token").write_text("from-credential-dir\n", encoding="utf-8")
            self.assertEqual(client_mod.load_token({client_mod.CRED_DIR_VAR: d, "LILITH_CAREER_INTAKE_TOKEN": "env"}),
                             "from-credential-dir")
        self.assertEqual(client_mod.load_token({"LILITH_CAREER_INTAKE_TOKEN": "env"}), "env")
        with self.assertRaises(client_mod.IntakeError):
            client_mod.load_token({})

    def test_refusals_never_echo_the_credential(self):
        secret = "TEST_ONLY-wrong-secret-" + "z" * 30
        with self.assertRaises(client_mod.IntakeError) as caught:
            self.client(token=secret).seen(["m1"])
        self.assertNotIn(secret, str(caught.exception))

    def test_oversized_model_output_is_clipped_rather_than_poisoning_the_batch(self):
        it = client_mod.build_item(message("m1", subject="s" * 5000),
                                   {"company": "c" * 900, "role": 42, "stage": "applied", "confidence": "0.7",
                                    "source": "lilith"}, {"email": None})
        self.assertEqual(len(it["message"]["subject"]), 1000)
        self.assertEqual((len(it["classification"]["company"]), it["classification"]["role"]), (500, "42"))
        self.assertEqual(self.client().submit([it])["recorded"], 1)

    def test_large_runs_are_split_into_server_sized_batches(self):
        calls = []

        def post(url, body, headers):
            calls.append(len(body.get("items") or body.get("message_ids")))
            return handler_post(url, body, headers)
        c = client_mod.CareerIntakeClient(token=TOKEN, api="http://127.0.0.1:8765", post=post)
        items = [client_mod.build_item(message(f"b{i}"), {"stage": "applied", "confidence": 0.5, "source": "python"}, {})
                 for i in range(450)]
        self.assertEqual(c.submit(items)["recorded"], 450)
        self.assertEqual(calls, [200, 200, 50])
        self.assertEqual(len(c.seen([f"b{i}" for i in range(1200)])), 450)

    def test_the_new_career_scripts_open_no_database(self):
        for name in ("career_intake_client.py", "career_ingest_api.py", "career_watcher_api.py",
                     "career_notify_client.py", "career_notify_sender.py"):
            source = (CAREER / name).read_text(encoding="utf-8")
            self.assertNotIn("sqlite3", source, name)
            self.assertNotIn("lilith.db", source, name)


if __name__ == "__main__":
    unittest.main()
