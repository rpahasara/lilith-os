#!/usr/bin/env python3
"""Career notify client (Phase A4-c1b): the notification sender's only route into the career store.

Standard library only. The credential is the scoped career-notify token: it can read pending career stage-change
notifications (a closed projection) and mark them sent, and nothing else. It is read from the systemd credential
directory ($CREDENTIALS_DIRECTORY/career_notify_token) or, for development, LILITH_CAREER_NOTIFY_TOKEN. It is never
printed or logged.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path

HEADER = "x-lilith-os-career-notify"
DEFAULT_API = "http://127.0.0.1:8765"
CRED_DIR_VAR = "CREDENTIALS_DIRECTORY"  # systemd LoadCredential= directory of the sender unit
FIELDS = ("audit_id", "application_id", "company", "role", "previous_stage", "new_stage", "confidence", "created_at")


class NotifyError(RuntimeError):
    """The API refused or could not be reached. Nothing is marked; the next run reads the same rows again."""


def load_token(env=os.environ) -> str:
    cred_dir = env.get(CRED_DIR_VAR)
    if cred_dir:
        path = Path(cred_dir) / "career_notify_token"
        if path.exists():
            return path.read_text(encoding="utf-8").strip()
    token = env.get("LILITH_CAREER_NOTIFY_TOKEN", "").strip()
    if not token:
        raise NotifyError("career notify credential not provided")
    return token


def _urllib_call(method: str, url: str, body, headers: dict, timeout: float = 30) -> tuple[int, dict]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", **headers}, method=method)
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
        raise NotifyError(f"career notify unreachable: {type(exc).__name__}") from exc


class CareerNotifyClient:
    def __init__(self, token: str | None = None, api: str | None = None, call=None):
        self._token = token if token is not None else load_token()
        self._api = (api or os.environ.get("LILITH_OS_API", DEFAULT_API)).rstrip("/")
        self._call = call or _urllib_call

    def _request(self, method: str, path: str, body=None) -> dict:
        status, out = self._call(method, self._api + path, body, {HEADER: self._token})
        if status != 200 or not isinstance(out, dict):
            detail = out.get("detail", "") if isinstance(out, dict) else ""
            raise NotifyError(f"{path} refused: HTTP {status} {detail}")
        return out

    def pending(self) -> list[dict]:
        out = self._request("GET", "/career/notifications/pending")
        rows = out.get("notifications")
        if not isinstance(rows, list) or not all(isinstance(r, dict) and set(r) == set(FIELDS) for r in rows):
            raise NotifyError("/career/notifications/pending returned an unexpected shape")
        return rows

    def sent(self, audit_ids) -> int:
        ids = [int(a) for a in audit_ids]
        return self._request("POST", "/career/notifications/sent", {"audit_ids": ids})["updated"] if ids else 0
