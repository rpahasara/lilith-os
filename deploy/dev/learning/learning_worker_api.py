#!/usr/bin/env python3
"""Run the Slice 15A learning worker with its career source read through the Core API (Phase A3). DEV only.

The worker (learning_worker.run_once) is used unchanged. Its source reader is swapped for the API source for the
duration of one run, and nothing else changes:
- the ledger, lease, cursor, idempotency and failure handling are the worker's own;
- the learning ledger (cognitive_memory.db) stays the worker's own store.

The PROD router mirror (deploy/prod/lilith_router) is deliberately not edited. It records what PROD runs. When the
database changes owner (A4), the router release gives run_once an explicit source parameter and this swap goes away.

    learning_worker_api.py run [--learning-db PATH] [--limit N]
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from learning_api_source import CareerEventsApiSource, load_token  # noqa: E402


def router_dir() -> Path:
    home = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
    return Path(os.environ.get("LILITH_ROUTER_DIR", home / "lilith_router"))


@contextlib.contextmanager
def api_source(worker_module, source):
    """For one run, every CareerEventsSource(...) the worker builds is the API source."""
    learning = worker_module.learning
    original = learning.CareerEventsSource
    learning.CareerEventsSource = lambda _path: source
    try:
        yield
    finally:
        learning.CareerEventsSource = original


def run(worker_module, source, learning_db: Path, limit: int, cfg=None) -> dict:
    with api_source(worker_module, source):
        # source_db is never opened: the swapped reader ignores it. A path that cannot exist makes that visible.
        return worker_module.run_once(source_db=Path("/nonexistent/lilith-a3-api-source"), learning_db=learning_db,
                                      cfg=cfg, limit=limit)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Slice 15A shadow worker, career source via the Core API")
    sub = ap.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run")
    r.add_argument("--learning-db", type=Path, default=None)
    r.add_argument("--limit", type=int, default=10)
    args = ap.parse_args(argv)
    sys.path.insert(0, str(router_dir()))
    import learning_worker  # the deployed router's worker
    source = CareerEventsApiSource(learning_worker.learning, load_token())
    result = run(learning_worker, source, args.learning_db or learning_worker.default_learning_db(), args.limit)
    print(json.dumps(result, sort_keys=True))
    return 0 if result.get("status") in {"SUCCEEDED", "DISABLED", "DISABLED_UNSUPPORTED_MODE"} else 1


if __name__ == "__main__":
    sys.exit(main())
