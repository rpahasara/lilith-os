"""DEV acceptance stub of googleapiclient.discovery: a synthetic Gmail mailbox (A4 DEV acceptance only).

The mailbox comes from a root-owned JSON file next to this package. The access token must be the synthetic one the
DEV token endpoint issued, so the test proves the extractor used the validated in-memory credential."""
import json
from pathlib import Path

MAILBOX = Path(__file__).resolve().parent.parent / "synthetic_mailbox.json"
EXPECTED_TOKEN = "A4DEV-access-token"


class _Call:
    def __init__(self, value):
        self._value = value

    def execute(self):
        return self._value


class _Messages:
    def __init__(self, box):
        self._box = box

    def list(self, userId, q, maxResults):
        return _Call({"messages": [{"id": m["id"]} for m in self._box][:maxResults]})

    def get(self, userId, id, format, metadataHeaders):
        m = next(m for m in self._box if m["id"] == id)
        return _Call({"threadId": m["thread"], "snippet": m["snippet"],
                      "payload": {"headers": [{"name": "From", "value": m["from"]}, {"name": "To", "value": m["to"]},
                                              {"name": "Subject", "value": m["subject"]},
                                              {"name": "Date", "value": m["date"]}]}})


class _Users:
    def __init__(self, box):
        self._box = box

    def messages(self):
        return _Messages(self._box)


class _Gmail:
    def __init__(self, box):
        self._box = box

    def users(self):
        return _Users(self._box)


def build(service, version, credentials=None, cache_discovery=False):
    if (service, version) != ("gmail", "v1") or getattr(credentials, "token", None) != EXPECTED_TOKEN:
        raise RuntimeError("A4 DEV stub: unexpected service or credential")
    if getattr(credentials, "refresh_token", None):
        raise RuntimeError("A4 DEV stub: a refresh token reached the library")
    return _Gmail(json.loads(MAILBOX.read_text(encoding="utf-8")))
