#!/usr/bin/env python3
"""Run the career pipeline as the lilith-career identity (Phase A4-c4).

Started by lilith-career-watch.service as

    /opt/lilith-career/venv/bin/python -I -B /opt/lilith-career/current/career/career_identity.py watch

It composes pieces that already exist and changes none of their decisions:
- career_watcher_api.py      the watch sequence (ingest, then the resolver dry run when career mail arrived);
- career_ingest_api.py       ingestion through POST /career/intake (no database);
- entity_resolver_api.py     the resolver through the Core API, dry run unless its credential is delivered and
                             --apply is given (automatic merging stays off: see #466);
- gmail_credentials.py       validated, read-only Gmail access (A4-c2);
- isolated_classifier.py     the model calls go to the isolated classifier, never to Hermes (A4-c3).

The extractor and resolver modules (career_extractor_v2.py, entity_resolver.py, redact_sensitive.py) are copies of the
installed ones, in the same root-owned release directory. Nothing is imported from the agent's home: `python -I`
drops the user site and the working directory, and this file puts only the release directory on sys.path. The
modules' home-based paths are re-pointed:
- the ingest cursor goes to $STATE_DIRECTORY (systemd StateDirectory=lilith-career);
- the database path goes to a path that cannot exist, so a direct database open fails loudly instead of reaching
  lilith.db;
- the token paths only select a credential slot (gmail_credentials).

    career_identity.py watch | ingest | resolve [--apply]
"""
from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
NO_DATABASE = Path("/nonexistent/lilith-career-has-no-database/lilith.db")
CRED_DIR_VAR = "CREDENTIALS_DIRECTORY"  # systemd LoadCredential= directory


def _release_path() -> None:
    sys.path[:] = [str(HERE)] + [p for p in sys.path if p != str(HERE)]


def state_dir(env=os.environ) -> Path:
    value = env.get("STATE_DIRECTORY", "")
    if not value:
        raise SystemExit("CAREER IDENTITY REFUSED state_directory_missing")
    return Path(value.split(":")[0])


def prepare_extractor(env=os.environ, http=None):
    """The installed extractor, re-pointed for this identity."""
    _release_path()
    ext = importlib.import_module("career_extractor_v2")
    ext.DB = NO_DATABASE
    ext.INGEST_STATE = state_dir(env) / "career_ingest_state.json"
    import gmail_credentials
    import isolated_classifier
    kwargs = {} if http is None else {"http": http}
    gmail_credentials.install(ext, cred_dir=env.get(CRED_DIR_VAR), **kwargs)
    isolated_classifier.install(ext, env=env)
    return ext


def prepare_resolver(env=os.environ):
    _release_path()
    res = importlib.import_module("entity_resolver")
    res.DB = NO_DATABASE
    import isolated_classifier
    isolated_classifier.install(res, env=env)
    return res


def resolver_credential_delivered(env=os.environ) -> bool:
    cred = env.get(CRED_DIR_VAR)
    return bool(cred) and (Path(cred) / "career_resolver_token").is_file()


def ingest(env=os.environ, http=None) -> int:
    _release_path()
    import career_ingest_api
    import gmail_credentials
    from career_intake_client import CareerIntakeClient
    try:
        result = career_ingest_api.run(prepare_extractor(env, http), CareerIntakeClient())
    except gmail_credentials.GmailCredentialError as exc:
        print(gmail_credentials.degraded_line(exc))
        return 3
    line = career_ingest_api.degraded_line(result)
    if line:                     # records and cursor are saved; the unit still reports that work was left
        print(line)
        return 3
    return 0


def resolve(apply: bool, env=os.environ) -> int:
    _release_path()
    import entity_resolver_api
    from career_resolver_client import CareerResolverClient
    return entity_resolver_api.run(prepare_resolver(env), CareerResolverClient(), apply) or 0


def watch() -> int:
    """career_watcher_api.main(), with both steps run as this release's own entry points."""
    _release_path()
    import career_watcher_api as watcher
    me = [sys.executable, "-I", "-B", str(Path(__file__).resolve())]
    original_run = watcher.run

    def step(cmd):
        if cmd == [watcher.INGEST]:
            return original_run(me + ["ingest"])
        if cmd == [watcher.RESOLVER]:
            if not resolver_credential_delivered():
                print("CAREER RESOLVER skipped reason=credential_not_issued (the dry run needs the resolver scope)")
                return ""
            return original_run(me + ["resolve"])
        raise SystemExit("CAREER IDENTITY REFUSED unexpected_step")

    watcher.run = step
    watcher.main()
    return 0


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] not in ("watch", "ingest", "resolve"):
        print("usage: career_identity.py watch | ingest | resolve [--apply]", file=sys.stderr)
        return 2
    if argv[0] == "watch":
        return watch()
    if argv[0] == "ingest":
        return ingest()
    return resolve("--apply" in argv[1:])


if __name__ == "__main__":
    sys.exit(main())
