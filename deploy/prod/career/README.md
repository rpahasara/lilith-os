# Career intake through the Core API (Phase A2)

The career watcher used to open the career database itself (`career_extractor_v2.py` wrote the CRM tables;
`career_watcher.py` wrote the stage-change audit rows and marked notifications). These scripts make the same writes
through three narrowly scoped Core API routes, so the watcher needs no database access.

**Status: DEV only, not installed anywhere.** Nothing here changes the production watcher. Installing it, and
provisioning its credential, are separate, approved steps.

## Pieces

| File | Role |
|---|---|
| `services/core-api/app.py` (CAREER INTAKE section) | `POST /career/intake`, `POST /career/intake/seen`, `POST /career/intake/notified` |
| `career_intake_client.py` | standard-library client; batches, field clipping, credential loading |
| `career_ingest_api.py` | replaces `career_extractor_v2.main()`. It imports the installed extractor for the Gmail fetch, counterparty and classification, unchanged, and replaces only the storage step |
| `career_watcher_api.py` | replaces `career_watcher.py`. It sends the same Discord text, then marks the exact audit rows as notified |

The historical source these replace is preserved, unchanged, under
`integrations/hermes/history/prod/hermes-home/lilith-os/apps/career/`.

## Contract

### Credential

- The routes require `x-lilith-os-career-intake`, matching `LILITH_OS_CAREER_INTAKE_TOKEN` on the API (at least 32
  characters).
- Unset or short: every route returns 503 and touches nothing.
- No other credential opens these routes. The general write token is refused, loopback trust does not apply, and
  the open write mode does not apply.
- The career credential opens no other route.
- The watcher reads it from `$CREDENTIALS_DIRECTORY/career_intake_token` (systemd `LoadCredential=`), or from
  `LILITH_CAREER_INTAKE_TOKEN` for development. It is never printed.

### What the token can do

- Record classified career messages.
- Ask which message ids are already recorded.
- Mark career stage-change audit rows as notified.

It cannot read applications, edit or delete records, or touch any other table.

### Data semantics

The writes are the extractor's `save_classification` and the watcher's audit, statement for statement:
- companies and people are matched case-insensitively;
- an application is matched by company and role;
- stages only move forward, and `rejected`, `withdrawn`, `closed` and `offer` always apply;
- roleless messages are never collapsed into one application;
- each recorded message adds one activity and one `career_events` row;
- a new application in an important stage, or an advanced stage, writes one `os_audit_log` stage-change row with
  `notification_pending`.

A parity test runs the preserved extractor and watcher code and the API on the same synthetic sequence and compares
every table.

### Transactions and idempotency

- **One transaction per batch.** A batch (at most 200 items) is validated whole, then written in one
  `BEGIN IMMEDIATE` transaction. The audit rows are written in the same transaction as the change they describe.
  Any failure rolls the whole batch back.
- **Idempotent on the message id.** Idempotency uses the Gmail message id, the extractor's key. A message already
  recorded, or repeated inside a batch, is reported as `duplicate` and not written again. Replays and concurrent runs
  record each message once.
- **Cursor after acceptance.** The ingest cursor (`career_ingest_state.json`) advances only after every batch was
  accepted. After a failure the next run re-reads the same window, and the API ignores what it already has.
- **Notified by audit id.** Notifications are marked by audit id, not by "the latest row for this application".

## Not yet moved

`entity_resolver.py --apply` (merges duplicate companies and applications) still opens the database directly, and the
watcher still runs it after new career mail, as before. It is the remaining direct career writer. It moves to an API
route in a follow-up (A2b) before the database changes owner (A4).

The one-off repair tools in the historical directory are not scheduled and are out of scope.

## Tests

- `services/core-api/tests/test_career_intake.py` covers authentication, validation, semantics, idempotency,
  concurrency, rollback and parity.
- `services/core-api/tests/test_career_intake_client.py` runs the client, ingestion and watcher end to end against
  the handlers.

Both use synthetic data only.
