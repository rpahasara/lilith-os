#!/usr/bin/env python3
"""A4 DEV acceptance entry for lilith-career: the real career_identity ingest with a synthetic Google.

Run by the DEV drop-in of lilith-career-watch.service (DEV acceptance only, never installed on PROD):
- the release's career code is used unchanged (career_identity.ingest);
- only the Google side is synthetic: the token endpoint and getProfile answer from here, and the Gmail client library
  is the DEV stub serving a synthetic mailbox;
- if the root-owned flag /etc/lilith-career/a4-dev-substitute exists, getProfile reports a different mailbox, to prove
  a substituted token is rejected.
"""
import sys
from pathlib import Path

RELEASE = Path("/opt/lilith-career/current/career")
STUBS = Path("/opt/lilith-career/dev-acceptance/dev_stubs")
sys.path[:] = [str(RELEASE), str(STUBS)] + [p for p in sys.path if p not in (str(RELEASE), str(STUBS))]

import career_identity  # noqa: E402
import gmail_credentials  # noqa: E402

PINNED = "a4dev-owner@example.test"
OTHER = "someone-else@example.test"


def fake_google(method, url, data, headers, timeout=30):
    if url == gmail_credentials.TOKEN_ENDPOINT and method == "POST":
        if b"scope=https%3A%2F%2Fwww.googleapis.com%2Fauth%2Fgmail.readonly" not in data:
            return 400, {"error": "invalid_scope"}
        return 200, {"access_token": "A4DEV-access-token", "expires_in": 3599,
                     "scope": gmail_credentials.GMAIL_READONLY}
    if url == gmail_credentials.PROFILE_ENDPOINT and method == "GET":
        if headers.get("Authorization") != "Bearer A4DEV-access-token":
            return 401, {}
        substituted = Path("/etc/lilith-career/a4-dev-substitute").exists()
        return 200, {"emailAddress": OTHER if substituted else PINNED}
    return 404, {}


if __name__ == "__main__":
    sys.exit(career_identity.ingest(http=fake_google))
