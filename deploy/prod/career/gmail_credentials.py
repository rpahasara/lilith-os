#!/usr/bin/env python3
"""Gmail credential access for the career identity (Phase A4-c2). Same grant, same scopes, same accounts.

Today the extractor opens the agent's Google token files, refreshes them and writes them back. Phase A4 runs career
ingestion as its own identity, which receives a read-only copy of each token through systemd `LoadCredential=`
(re-read at every start, so renewal elsewhere and a future owner re-grant keep working). The token file is writable
by the agent, so this module trusts nothing in it without checking:

- **Pinned client.** The token's OAuth client id must match the SHA-256 pinned for its slot in the root-owned
  config. The token's `token_uri` is ignored; the token endpoint is fixed here.
- **Approved scopes.** The token's granted scopes must include `gmail.readonly` and stay within the approved set. On
  refresh only `gmail.readonly` is requested by default (a subset of the grant: no new consent, no scope change), so
  the career process never holds Calendar access. The returned scopes are checked again.
- **Pinned account.** The mailbox the refreshed token opens (Gmail `users.getProfile`) must match the SHA-256 of the
  address pinned for that slot. A token for another mailbox cannot be substituted to inject records.
- **Never written back.** The token is refreshed in memory only. Nothing here writes a file.
- **Loud failure.** Any mismatch or refusal raises `GmailCredentialError` with a reason code (never a secret). The
  caller prints `CAREER GMAIL DEGRADED slot=<slot> reason=<code>` and exits non-zero: a run never reports success
  with an account missing.

Standard library only; the Google client library is imported lazily, only to wrap the access token for `build()`.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
PROFILE_ENDPOINT = "https://gmail.googleapis.com/gmail/v1/users/me/profile"
GMAIL_READONLY = "https://www.googleapis.com/auth/gmail.readonly"
APPROVED_SCOPES = frozenset({
    GMAIL_READONLY,
    "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
    "https://www.googleapis.com/auth/calendar.events.readonly",
})
SLOTS = ("primary", "secondary")
CRED_DIR_VAR = "CREDENTIALS_DIRECTORY"  # systemd LoadCredential= directory of the career unit
DEFAULT_CONFIG = "/etc/lilith-career/gmail.json"
MAX_TOKEN_BYTES = 16384


class GmailCredentialError(RuntimeError):
    """A token failed validation or refresh. `reason` is a short code; no secret is ever included."""

    def __init__(self, slot: str, reason: str):
        super().__init__(f"slot={slot} reason={reason}")
        self.slot, self.reason = slot, reason


def degraded_line(exc: GmailCredentialError) -> str:
    return f"CAREER GMAIL DEGRADED slot={exc.slot} reason={exc.reason}"


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def account_digest(address: str) -> str:
    return sha256_hex(address.strip().lower())


def _is_hex64(value) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def load_config(path: str | os.PathLike | None = None) -> dict:
    """The root-owned pins: {"slots": {slot: {"client_id_sha256", "account_sha256"}}, "refresh_scope": ...}."""
    path = Path(path or os.environ.get("LILITH_CAREER_GMAIL_CONFIG", DEFAULT_CONFIG))
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise GmailCredentialError("config", "config_unreadable") from None
    slots = config.get("slots") if isinstance(config, dict) else None
    if not isinstance(slots, dict) or not slots or not set(slots) <= set(SLOTS):
        raise GmailCredentialError("config", "config_invalid")
    for slot, pin in slots.items():
        if not (isinstance(pin, dict) and _is_hex64(pin.get("client_id_sha256")) and _is_hex64(pin.get("account_sha256"))):
            raise GmailCredentialError(slot, "config_invalid")
    if config.get("refresh_scope", "gmail.readonly") not in ("gmail.readonly", "granted"):
        raise GmailCredentialError("config", "config_invalid")
    return {"slots": slots, "refresh_scope": config.get("refresh_scope", "gmail.readonly")}


def _scopes(value):
    if isinstance(value, str):
        return frozenset(value.split())
    if isinstance(value, list) and all(isinstance(s, str) for s in value):
        return frozenset(value)
    return None


def _check_scopes(slot: str, scopes) -> frozenset:
    if not scopes:
        raise GmailCredentialError(slot, "scopes_missing")
    if not scopes <= APPROVED_SCOPES:
        raise GmailCredentialError(slot, "scopes_not_approved")
    if GMAIL_READONLY not in scopes:
        raise GmailCredentialError(slot, "gmail_readonly_missing")
    return scopes


def read_token(slot: str, cred_dir: str | os.PathLike) -> dict:
    """The token systemd delivered for this slot, validated for shape. Read-only."""
    path = Path(cred_dir) / f"gmail_{slot}"
    try:
        raw = path.read_bytes()
    except OSError:
        raise GmailCredentialError(slot, "token_missing") from None
    if len(raw) > MAX_TOKEN_BYTES:
        raise GmailCredentialError(slot, "token_invalid")
    try:
        token = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise GmailCredentialError(slot, "token_invalid") from None
    if not isinstance(token, dict):
        raise GmailCredentialError(slot, "token_invalid")
    if token.get("type", "authorized_user") != "authorized_user":
        raise GmailCredentialError(slot, "token_type_not_authorized_user")
    for field in ("client_id", "client_secret", "refresh_token"):
        if not isinstance(token.get(field), str) or not token[field]:
            raise GmailCredentialError(slot, f"{field}_missing")
    return token


def _http(method: str, url: str, data: bytes | None, headers: dict, timeout: float = 30) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read() or b"{}")
        except ValueError:
            body = {}
        return exc.code, body if isinstance(body, dict) else {}
    except (OSError, ValueError):
        return 0, {}


class GmailAccess:
    """A validated, refreshed, in-memory access token for one slot."""

    def __init__(self, slot: str, access_token: str, scopes: frozenset, expires_at: float):
        self.slot, self.scopes, self.expires_at = slot, scopes, expires_at
        self._access_token = access_token

    def __repr__(self):  # never show the token
        return f"GmailAccess(slot={self.slot!r}, scopes={sorted(self.scopes)!r})"

    def bearer(self) -> str:
        return self._access_token

    def google_credentials(self):
        """Wrap the access token for googleapiclient.discovery.build(). No refresh token: the library cannot refresh
        or write anything."""
        from google.oauth2.credentials import Credentials
        return Credentials(token=self._access_token, scopes=sorted(self.scopes))


def obtain(slot: str, cred_dir, config: dict, http=_http, now=time.time) -> GmailAccess:
    """Validate the slot's token, refresh it in memory and confirm the mailbox. Raises GmailCredentialError."""
    pin = config["slots"].get(slot)
    if pin is None:
        raise GmailCredentialError(slot, "slot_not_configured")
    token = read_token(slot, cred_dir)
    if sha256_hex(token["client_id"]) != pin["client_id_sha256"]:
        raise GmailCredentialError(slot, "client_not_pinned")
    granted = _check_scopes(slot, _scopes(token.get("scopes", token.get("scope"))))
    form = {"grant_type": "refresh_token", "client_id": token["client_id"], "client_secret": token["client_secret"],
            "refresh_token": token["refresh_token"]}
    if config["refresh_scope"] == "gmail.readonly":
        form["scope"] = GMAIL_READONLY
    status, body = http("POST", TOKEN_ENDPOINT, urllib.parse.urlencode(form).encode("ascii"),
                        {"Content-Type": "application/x-www-form-urlencoded"})
    if status != 200:
        reason = body.get("error") if isinstance(body.get("error"), str) else ""
        raise GmailCredentialError(slot, "invalid_grant" if reason == "invalid_grant" else f"refresh_failed_{status}")
    access = body.get("access_token")
    if not isinstance(access, str) or not access:
        raise GmailCredentialError(slot, "refresh_failed_no_token")
    returned = _scopes(body.get("scope")) or granted
    scopes = _check_scopes(slot, returned)
    if config["refresh_scope"] == "gmail.readonly" and scopes != frozenset({GMAIL_READONLY}):
        raise GmailCredentialError(slot, "refresh_scope_not_narrowed")
    status, profile = http("GET", PROFILE_ENDPOINT, None, {"Authorization": f"Bearer {access}"})
    if status != 200 or not isinstance(profile.get("emailAddress"), str):
        raise GmailCredentialError(slot, f"profile_failed_{status}")
    if account_digest(profile["emailAddress"]) != pin["account_sha256"]:
        raise GmailCredentialError(slot, "account_not_pinned")
    expires_in = body.get("expires_in")
    expires_at = now() + (int(expires_in) if isinstance(expires_in, int) and expires_in > 0 else 0)
    return GmailAccess(slot, access, scopes, expires_at)


def install(ext, cred_dir=None, config=None, http=_http) -> dict:
    """Point the extractor's credential loading at validated, in-memory access. Returns {token_path: slot}.

    career_extractor_v2.fetch_account(token_path, ...) calls load_credentials(token_path). After install, the path
    only selects the slot; the file at that path is never opened, refreshed or written."""
    cred_dir = cred_dir or os.environ.get(CRED_DIR_VAR)
    if not cred_dir:
        raise GmailCredentialError("config", "credentials_directory_missing")
    config = config or load_config()
    slots = {str(ext.PRIMARY_TOKEN): "primary", str(ext.SECONDARY_TOKEN): "secondary"}

    def load_credentials(token_path):
        slot = slots.get(str(token_path))
        if slot is None:
            raise GmailCredentialError("unknown", "token_path_not_mapped")
        return obtain(slot, cred_dir, config, http=http).google_credentials()

    ext.load_credentials = load_credentials
    return slots
