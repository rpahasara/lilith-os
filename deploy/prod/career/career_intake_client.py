#!/usr/bin/env python3
"""Career intake client (Phase A2): the career watcher's only route into the career store, through the Core API.

Standard library only. The credential is the narrowly scoped career-intake token: it can record classified career
messages and mark stage-change notifications as sent, and nothing else. It is read from the systemd credential
directory ($CREDENTIALS_DIRECTORY/career_intake_token) or, for development, LILITH_CAREER_INTAKE_TOKEN. It is never
printed or logged.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path

HEADER = "x-lilith-os-career-intake"
DEFAULT_API = "http://127.0.0.1:8765"
MAX_ITEMS = 200      # the server's per-batch limit; each batch is one transaction
MAX_IDS = 500
CRED_DIR_VAR = "CREDENTIALS_DIRECTORY"  # systemd LoadCredential= directory of the watcher unit

# Field limits enforced by the server. Values are clipped here so that one oversized model output cannot make every
# retry of a batch fail validation (a poison batch). The extractor already clipped snippets to 1200 characters.
LIMITS = {"account": 40, "message_id": 200, "thread_id": 200, "subject": 1000, "snippet": 4000, "company": 500,
          "domain": 255, "role": 500, "recruiter_name": 300, "name": 300, "email": 320}


class IntakeError(RuntimeError):
    """The API refused or could not be reached. The caller must not advance its cursor."""


def load_token(env=os.environ) -> str:
    cred_dir = env.get(CRED_DIR_VAR)
    if cred_dir:
        path = Path(cred_dir) / "career_intake_token"
        if path.exists():
            return path.read_text(encoding="utf-8").strip()
    token = env.get("LILITH_CAREER_INTAKE_TOKEN", "").strip()
    if not token:
        raise IntakeError("career intake credential not provided")
    return token


def _text(value, key):
    if value is None:
        return None
    value = str(value)
    return value[: LIMITS[key]] or None


def build_item(message: dict, classification: dict, party: dict) -> dict:
    """The extractor's message, classification and counterparty, in the shape the intake route validates."""
    return {
        "message": {k: _text(message.get(k), k) for k in ("account", "message_id", "thread_id", "subject", "snippet")},
        "classification": {
            **{k: _text(classification.get(k), k) for k in ("company", "domain", "role", "recruiter_name")},
            "stage": classification["stage"],
            "confidence": float(classification["confidence"]),
            "source": classification["source"],
        },
        "counterparty": {"name": _text(party.get("name"), "name"), "email": _text(party.get("email"), "email")},
    }


def _urllib_post(url: str, body: dict, headers: dict, timeout: float = 60) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json", **headers}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read() or b"{}")
        except ValueError:
            detail = {}
        return exc.code, detail
    except OSError as exc:
        raise IntakeError(f"career intake unreachable: {type(exc).__name__}") from exc


class CareerIntakeClient:
    def __init__(self, token: str | None = None, api: str | None = None, post=None):
        self._token = token if token is not None else load_token()
        self._api = (api or os.environ.get("LILITH_OS_API", DEFAULT_API)).rstrip("/")
        self._post = post or _urllib_post

    def _call(self, path: str, body: dict) -> dict:
        status, out = self._post(self._api + path, body, {HEADER: self._token})
        if status != 200:
            raise IntakeError(f"{path} refused: HTTP {status} {out.get('detail', '') if isinstance(out, dict) else ''}")
        return out

    def seen(self, message_ids) -> set[str]:
        """Ids already recorded or owner-quarantined (both are skipped before any model call). The quarantined ones
        are also kept in `self.quarantined` for the run line."""
        ids, seen = list(dict.fromkeys(message_ids)), set()
        self.quarantined = set()
        for i in range(0, len(ids), MAX_IDS):
            out = self._call("/career/intake/seen", {"message_ids": ids[i:i + MAX_IDS]})
            seen.update(out["seen"])
            self.quarantined.update(out.get("quarantined") or ())
        return seen

    def submit(self, items) -> dict:
        """Record items in batches of MAX_ITEMS. A batch commits whole or not at all; a retry is idempotent."""
        total = {"results": [], "stage_changes": [], "recorded": 0, "duplicates": 0, "quarantined": 0}
        for i in range(0, len(items), MAX_ITEMS):
            out = self._call("/career/intake", {"items": items[i:i + MAX_ITEMS]})
            total["results"] += out["results"]
            total["stage_changes"] += out["stage_changes"]
            total["recorded"] += out["recorded"]
            total["duplicates"] += out["duplicates"]
            total["quarantined"] += out.get("quarantined", 0)
        return total

    def notified(self, audit_ids) -> int:
        ids = [int(a) for a in audit_ids]
        n = 0
        for i in range(0, len(ids), MAX_ITEMS):
            n += self._call("/career/intake/notified", {"audit_ids": ids[i:i + MAX_ITEMS]})["updated"]
        return n
