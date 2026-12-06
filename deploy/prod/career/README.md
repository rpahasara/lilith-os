# Career intake and entity resolution through the Core API (Phase A2, A2b)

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
| `career_watcher_api.py` | replaces `career_watcher.py`. It sends the same Discord text, then marks the exact audit rows as notified, and runs `entity_resolver_api.py` instead of `entity_resolver.py` |
| `services/core-api/app.py` (CAREER RESOLVER section, A2b) | `POST /career/resolver/snapshot`, `POST /career/resolver/merge` |
| `career_resolver_client.py` (A2b) | standard-library client for the resolver routes; its own credential |
| `entity_resolver_api.py` (A2b) | replaces `entity_resolver.main()`. It imports the installed resolver for its decision code, unchanged, and replaces only reading and merging |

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

## Entity resolver (A2b)

`entity_resolver.py --apply` merges duplicate job applications. It was the last direct career writer. It now reads and
merges through two more routes, with a credential of its own.

### Credential

- `x-lilith-os-career-resolver`, matching `LILITH_OS_CAREER_RESOLVER_TOKEN` on the API (at least 32 characters).
- It is not the career-intake credential. Neither opens the other's routes. The general write token, loopback trust
  and the open write mode do not open them either. Unset or short: 503, nothing touched.
- The resolver reads it from `$CREDENTIALS_DIRECTORY/career_resolver_token`, or `LILITH_CAREER_RESOLVER_TOKEN` for
  development.
- It can read the resolver's snapshot and apply auto-apply merges. It cannot record messages or touch other tables.

### Semantics

- **Decisions are unchanged.** `entity_resolver_api.py` imports the installed resolver and uses its ambiguity test,
  deterministic score, model check, thresholds and keeper choice. It prints the same `PROPOSE`, `REVIEW` and
  `ENTITY RESOLVER OK` lines.
- **The snapshot** is the closed projection that `load_apps` and `load_activities` read (no message bodies or
  payloads), over a read-only connection, plus a revision (a SHA-256 digest) for each application and its activities.
- **The API decides, not the caller.** A merge's claimed confidence is recorded but never authorizes it: the model's
  answer and the script's constants are not trusted. For every merge the API:
  - checks that both revisions still match (otherwise 409, decide again from a fresh snapshot);
  - refuses (403) a record erased by FORGET (a World Model tombstone) or one with an owner-asserted or verified belief;
    an unreadable or in-progress erasure ledger refuses every merge (503);
  - recomputes the resolver's deterministic evidence: at least one record must be ambiguous, and the pair must score 8
    or more (`python`), or 2 or more with strong context (`lilith`); unrelated or unambiguous applications are refused
    (403) whatever confidence is claimed;
  - requires the resolver's keeper rule (the better record is kept).
  The evidence code is a port of the resolver's and is tested against it.
- **One transaction per pass.** The pass's auto-apply merges go to `POST /career/resolver/merge` as one batch, in one
  `BEGIN IMMEDIATE` transaction, as the old pass was. Each merge repoints activities and application events, keeps the
  furthest stage, removes the duplicate application row and writes the `entity_merge` audit row (`reversible=1`, the
  same before/after payloads) in the same transaction. Removing the duplicate row is the resolver's existing
  behaviour, unchanged here. It is not a deletion mechanism: the route only merges two existing applications.
- **Evidence is kept.** Merges never rewrite a company, role, recruiter or source. Every activity (the source evidence)
  is kept and moved to the kept application. The audit row records the API's recomputed evidence and a reversal record:
  the removed row in full, the kept row's stage and last activity before the merge, and the moved activity and event
  ids.
- **Reversible.** `_resolver_reverse_merge` restores the removed row (same id and timestamps), moves its activities
  and events back, restores the kept row, and writes an `entity_merge_reversed` audit row. It refuses if the merge was
  already reversed, if the moved records changed since, or if the removed application was erased by FORGET: a reversal
  never resurrects erased data. It has no route: who may reverse a merge is a separate decision. The reversal record
  is a copy of career data, so it falls within the scope of the career FORGET extension.
- **Only auto-apply merges.** The route refuses merges below confidence 0.95. Review-level proposals are printed and
  never applied, as before.
- **Retry.** A replayed merge whose audit row exists is reported as `already_applied` and not repeated. A merge whose
  records are gone or changed is a conflict (409) and the whole pass is refused. If the API refuses or is unreachable, nothing
  from the pass is applied, the script exits non-zero, and the next pass decides again from a fresh snapshot.
- **Ingestion during a merge** cannot leave an activity on a removed application: both run under `BEGIN IMMEDIATE`,
  and the merge repoints whatever activities exist when it commits.

With A2b, the watcher, ingestion and resolver open no database. The one-off repair tools in the historical directory
are not scheduled and are out of scope.

## Tests

- `services/core-api/tests/test_career_intake.py` covers authentication, validation, semantics, idempotency,
  concurrency, rollback and parity.
- `services/core-api/tests/test_career_intake_client.py` runs the client, ingestion and watcher end to end against
  the handlers.
- `services/core-api/tests/test_career_resolver.py` covers the resolver credential, the snapshot, validation, the
  trust boundary (claimed confidence never authorizes; unrelated and unambiguous pairs, stale revisions, the keeper
  rule, FORGET tombstones, owner-asserted beliefs and an unreadable ledger), merge semantics and retained evidence,
  exact reversal, atomicity, replay, concurrency (identical passes, and ingestion racing a merge), failure recovery,
  and parity: the preserved `entity_resolver.py` and the API resolver run on identical databases over two passes and
  must print the same lines and leave identical tables; the API's evidence code must equal the resolver's over
  thousands of generated pairs.

Both use synthetic data only.
