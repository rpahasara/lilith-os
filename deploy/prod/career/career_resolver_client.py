#!/usr/bin/env python3
"""Career resolver client (Phase A2b): the entity resolver's only route into the career store, through the Core API.

Standard library only. The credential is the narrowly scoped career-resolver token: it can read the resolver's
snapshot of applications and apply auto-apply merges, and nothing else. It is not the career-intake token. It is read
from the systemd credential directory (career_resolver_token) or, for development, LILITH_CAREER_RESOLVER_TOKEN. It is
never printed or logged.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from career_intake_client import CRED_DIR_VAR, DEFAULT_API, IntakeError, _urllib_post  # noqa: E402

HEADER = "x-lilith-os-career-resolver"
MAX_MERGES = 50  # the server's per-batch limit; each batch is one transaction


class ResolverError(IntakeError):
    """The API refused or could not be reached. Nothing from the batch was applied."""


def load_token(env=os.environ) -> str:
    cred_dir = env.get(CRED_DIR_VAR)
    if cred_dir:
        path = Path(cred_dir) / "career_resolver_token"
        if path.exists():
            return path.read_text(encoding="utf-8").strip()
    token = env.get("LILITH_CAREER_RESOLVER_TOKEN", "").strip()
    if not token:
        raise ResolverError("career resolver credential not provided")
    return token


class CareerResolverClient:
    def __init__(self, token: str | None = None, api: str | None = None, post=None):
        self._token = token if token is not None else load_token()
        self._api = (api or os.environ.get("LILITH_OS_API", DEFAULT_API)).rstrip("/")
        self._post = post or _urllib_post

    def _call(self, path: str, body: dict) -> dict:
        try:
            status, out = self._post(self._api + path, body, {HEADER: self._token})
        except IntakeError as exc:
            raise ResolverError(str(exc)) from exc
        if status != 200:
            raise ResolverError(f"{path} refused: HTTP {status} {out.get('detail', '') if isinstance(out, dict) else ''}")
        return out

    def snapshot(self) -> tuple[list, dict, dict]:
        """(applications, {id: activities}, {id: revision}). The first two are what entity_resolver.load_apps /
        load_activities return; each merge is bound to the revisions it was decided on."""
        out = self._call("/career/resolver/snapshot", {})
        return (out["applications"], {int(k): v for k, v in out["activities"].items()},
                {int(k): v for k, v in out["revisions"].items()})

    def merge(self, merges: list) -> dict:
        """Apply one pass's merges. More than MAX_MERGES is refused rather than split, so a pass stays one transaction."""
        if len(merges) > MAX_MERGES:
            raise ResolverError(f"a pass may apply at most {MAX_MERGES} merges")
        return self._call("/career/resolver/merge", {"merges": merges})
