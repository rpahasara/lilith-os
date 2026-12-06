# Background learning reads through the Core API (Phase A3)

Two background consumers read the Core API database directly:
- the Slice 15A learning worker (`learning_worker.py run`), which reads `career_events`;
- the E-7 commitment reading (`scripts/cognitive_eval/commitment_outcomes.py`), which reads `goal_trace` and
  `/os/goals`.

They now read through two scoped GET routes and open no database.

**Status: DEV only, not installed anywhere.** Nothing here changes production, the PROD router mirror
(`deploy/prod/lilith_router`) or any running worker. Installing it, and provisioning its credential, are separate,
approved steps.

## Routes

The routes are in the LEARNING READS section of `services/core-api/app.py`.

| Route | Returns |
|---|---|
| `GET /learning/career-events?after=<id>&limit=<1..25>` | `career_events` rows after the cursor, as the worker's closed six-field projection (`id, event_type, entity_type, entity_id, source, created_at`). No confidence or payload. Returns 409 if the table drifts from source schema version 1 |
| `GET /learning/commitments` | `commitment.once` and `commitment.routine` goals (`goalId, type, lifecycleState, createdAt, target.id`; no titles or descriptions), plus their transitions as `[new_state, reason]` in order |

## Credential

- `LILITH_OS_LEARNING_READ_TOKEN`, in header `x-lilith-os-learning-read`.
- It opens these two routes and nothing else.
- The read gate sends these paths to the scoped check only. The general read token, loopback trust and the open read
  mode do not open them.
- Unset or short: 503.
- Connections are read-only (`mode=ro`, `query_only`). A missing database is never created.

## Consumers

| File | Change |
|---|---|
| `learning_api_source.py` | `CareerEventsApiSource`, with the same contract as `learning.CareerEventsSource.read_batch`: bounds, closed projection, byte bound, ordering, and the router's own error classes. The worker's retry and terminal handling is therefore unchanged |
| `learning_worker_api.py` | DEV entry point. Runs the deployed router's unchanged `run_once` with the API source swapped in for one run. The ledger, lease, cursor and idempotency are the worker's own |
| `scripts/cognitive_eval/commitment_outcomes.py` | reads goals and traces through `/learning/commitments`. `--db` is removed. The summary logic is unchanged |

The PROD router mirror is deliberately not edited, because it records what PROD runs. When the database changes owner
(A4), the router release gives `run_once` an explicit source parameter and the swap goes away.

## Not in this PR

- The learning ledger (`cognitive_memory.db`) stays the worker's own store. Its custody is part of the A4 design.
- Router and Hermes clients that call the Core API over loopback without a token (world context, appraisal,
  commitments, timeline, social preferences, the gateway integration, the commitment sync and owner-memory scripts)
  are not database readers. Their move to scoped credentials, before loopback trust is removed, is part of the A4
  design.

## Tests

`services/core-api/tests/test_learning_reads.py` (19 tests) covers:
- credential scope (handler and read gate);
- the general read token, write token, loopback and open mode do not open the routes;
- the learning credential opens no other route;
- projections without payloads or titles;
- bounds;
- schema drift;
- the store is never created or changed;
- row parity with the worker's database reader;
- API-source error mapping;
- the unchanged worker end to end: identical results through the API and the database, and a retryable failure when
  the API is down;
- the E-7 reading on the new route;
- the consumers contain no database access.
