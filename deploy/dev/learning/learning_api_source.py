#!/usr/bin/env python3
"""Career-event source for the learning worker that reads through the Core API (Phase A3), not the database.

Same contract as learning.CareerEventsSource.read_batch(after_id, limit):
- the same bounds;
- the same closed six-field projection;
- the same byte bound;
- the same error classes, raised from the router's own learning module so that the worker's handling (retryable or
  terminal, ledger failure codes) is unchanged.

The credential is the learning-read token. It opens two read routes and nothing else, and is never printed.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HEADER = "x-lilith-os-learning-read"
DEFAULT_API = "http://127.0.0.1:8765"
CRED_DIR_VAR = "CREDENTIALS_DIRECTORY"   # systemd LoadCredential= directory, when run as a unit


def load_token(env=os.environ) -> str:
    cred_dir = env.get(CRED_DIR_VAR)
    if cred_dir and (Path(cred_dir) / "learning_read_token").exists():
        return (Path(cred_dir) / "learning_read_token").read_text(encoding="utf-8").strip()
    token = env.get("LILITH_OS_LEARNING_READ_TOKEN", "").strip()
    if not token:
        raise RuntimeError("learning-read credential not provided")
    return token


def _urllib_get(url: str, headers: dict, timeout: float = 10) -> tuple[int, dict]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except ValueError:
            return exc.code, {}
    except (OSError, ValueError):
        return 0, {}


class CareerEventsApiSource:
    def __init__(self, learning, token: str, api: str | None = None, get=None):
        self._l = learning
        self._token = token
        self._api = (api or os.environ.get("LILITH_OS_API", DEFAULT_API)).rstrip("/")
        self._get = get or _urllib_get

    def read_batch(self, after_id: int, limit: int):
        lm = self._l
        if isinstance(after_id, bool) or not isinstance(after_id, int) or after_id < 0:
            raise lm.InvalidSourceRecord("after_id must be a non-negative integer")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= lm.MAX_BATCH_RECORDS:
            raise lm.SourceTooLarge("source batch limit is outside the approved bound")
        query = urllib.parse.urlencode({"after": after_id, "limit": limit})
        status, body = self._get(f"{self._api}/learning/career-events?{query}", {HEADER: self._token})
        if status == 409:
            raise lm.SourceSchemaMismatch("career_events schema does not match source version 1")
        if status != 200 or not isinstance(body, dict):
            raise lm.SourceUnavailable(f"career source read failed (HTTP {status or 'no connection'})")
        if body.get("sourceSchemaVersion") != 1:
            raise lm.SourceSchemaMismatch("career source reports an unknown schema version")
        rows = body.get("rows")
        if not isinstance(rows, list) or len(rows) > limit:
            raise lm.InvalidSourceRecord("career source returned an invalid batch")
        allowed = set(lm.SOURCE_FIELD_ALLOWLIST)
        for row in rows:
            if not isinstance(row, dict) or set(row) != allowed:
                raise lm.InvalidSourceRecord("source projection is not closed")
        ids = [r["id"] for r in rows]
        if any(isinstance(i, bool) or not isinstance(i, int) or i <= after_id for i in ids) or ids != sorted(set(ids)):
            raise lm.InvalidSourceRecord("career source returned rows out of order")
        approved = sum(len(json.dumps(r, sort_keys=True, separators=(",", ":"), ensure_ascii=True)) for r in rows)
        if approved > lm.MAX_APPROVED_BATCH_BYTES:
            raise lm.SourceTooLarge("approved source batch exceeds the byte bound")
        return rows
