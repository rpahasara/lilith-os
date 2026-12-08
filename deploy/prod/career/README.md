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
- **Classifier failures.** A message whose model call gave no answer (refusal, rate limit, timeout, unusable reply) is
  counted as `classifier_failed`, never as ignored, and its account keeps its previous cursor, so the next run reads
  it again. The Date header (the sender's clock) is never used for positioning. Recorded messages are skipped before
  any model call, so the re-read records nothing twice. Model-ignored messages in a held window are classified again.
  The retry holds the previous cursor; see "Fetch limit" for the case where the window outgrows one fetch.
- **Fetch limit.** The extractor fetches at most `MAX_MESSAGES_PER_ACCOUNT` messages per account per run, newest first.
  A fetch that returns that many may have left older messages unread (for example after a long provider outage held
  the cursor). That account then keeps its previous cursor, and the run prints `CAREER FETCH LIMIT REACHED account=…`.
  The cursor never advances past messages the run could not read.
- **Visible to the operator.** A run that left work, through classifier failures or a full fetch, prints
  `CAREER INGEST DEGRADED classifier_failed=N fetch_limit_reached=…` and exits 3 (as `CAREER GMAIL DEGRADED` does).
  Records and the cursor are saved first, so the watch unit reports a failure instead of a silent success.
- **Recovery from a full window.** Once the provider answers again, a full window does not clear by itself: every run
  returns the same newest messages, and the older ones stay out of reach.
  1. **Wait for a clean run.** That is a run with `classifier_failed=0`, so the newest messages it fetched are all
     decided.
  2. **Stop the watch timer** after that run, never during one (`systemctl disable --now lilith-career-watch.timer`;
     wait until the service is `inactive`).
  3. **Record two fixed times** for that account:
     - **T_kept:** the `cursor_kept=` value of that run's `CAREER FETCH LIMIT REACHED` line;
     - **T_run:** that run's start time, from the journal.

     T_run is the cutoff. It does not change during the review.
  4. **The owner's explicit approval** covers every potentially unprocessed message of that account from T_kept up to
     T_run. The owner reviews that range in Gmail by hand, or accepts it as is. Without this approval, the cursor is
     not moved.
  5. **Only then:** back up `career_ingest_state.json`, then set that account's `last_scan_epoch` to **T_run**, as the
     identity user. **Never use the time the review finished.**
     - Messages that arrive during the review are newer than T_run.
     - So the first run after the restart reads them, with the usual overlap as margin.
  6. **Start the timer.** Check the first run: no `CAREER FETCH LIMIT REACHED`, and `classifier_failed=0`.

  Nothing is skipped without that deliberate, owner-approved step.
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

- **Decisions.** `entity_resolver_api.py` imports the installed resolver and uses its ambiguity test, deterministic
  score, model check, thresholds and keeper choice. It prints the same `PROPOSE`, `REVIEW` and `ENTITY RESOLVER OK`
  lines, with one change: a model-derived match is printed as `REVIEW` and never sent for merging, whatever confidence
  the model gave. Merges the API holds are printed as `HELD`.
- **The snapshot** is the closed projection that `load_apps` and `load_activities` read (no message bodies or
  payloads), over a read-only connection, plus a revision (a SHA-256 digest) for each application and its activities.
- **The API decides, not the caller.** A merge's claimed confidence is recorded but never authorizes it. Only strong
  deterministic matches, evaluated independently by the API, are merged automatically. For every merge the API:
  1. checks that both revisions still match (otherwise 409: decide again from a fresh snapshot);
  2. refuses (403) what an honest resolver never sends:
     - a model-derived (`lilith`) merge;
     - a pair where neither record is ambiguous;
     - a recomputed score below 8;
     - a keeper other than the resolver's keeper rule chooses;
  3. **holds** the merge (reported, nothing changed, the rest of the pass proceeds) if:
     - the World Model erasure ledger is not configured (FORGET cannot be checked; the reversal refuses too);
     - either record is protected: a FORGET tombstone, or an owner-asserted or verified belief;
     - either record has any World Model belief (see *World Model consistency*);
     - the two records name different companies, or conflicting specific roles;
     - the evidence is not anchored by the same thread in the same mailbox, or the same company;
     - the evidence falls below 8 without the shared-recruiter signal (a recruiter or sender address handles many
       applications) and without a cross-mailbox thread match (Gmail thread ids are per mailbox);
     - the ambiguous record has a competing candidate that also scores 8 or more.

  The scoring code is a port of the resolver's, tested against it.
- **One transaction per pass.** The pass's merges go to `POST /career/resolver/merge` as one batch, in one
  `BEGIN IMMEDIATE` transaction, as the old pass was. Each applied merge:
  - repoints activities and application events;
  - keeps the furthest stage;
  - removes the duplicate application row;
  - writes the `entity_merge` audit row (`reversible=1`, the same before/after payloads) in the same transaction.

  Removing the duplicate row is the resolver's existing behaviour, unchanged here. It is not a deletion mechanism:
  the route only merges two existing applications.
- **Erasure consistency.** The erasure guard is read after the write lock is taken and read again just before COMMIT.
  - If an erasure started or completed in between, the whole pass rolls back (409 `CAREER_RESOLVER_ERASURE_CHANGED`).
  - An unreadable ledger or an erasure in progress refuses every merge (503).
- **Evidence is kept.** Merges never rewrite a company, role, recruiter or source. Every activity (the source evidence)
  is kept and moved to the kept application.
- **Reversal (internal only).** `_resolver_reverse` has no route and adds no authority; who may reverse a merge is a
  separate decision. It runs under the same guarded transaction. It restores the removed row (same id and
  timestamps), moves its activities and events back, restores the kept row and writes an `entity_merge_reversed` audit
  row. It refuses, changing nothing, if:
  - the merge was already reversed;
  - a later merge involves either application;
  - the keeper's full row, any activity or any application event it holds differs from the digests taken when the
    merge committed (a later stage change, new activity, edited activity or changed event);
  - either application was erased by FORGET, or gained an owner-asserted or verified belief.

  A reversal never overwrites newer information and never restores erased data.
- **Retry.** A replayed merge whose audit row exists is reported as `already_applied` and not repeated. A merge whose
  records are gone or changed is a conflict (409) and the whole pass is refused. If the API refuses or is unreachable,
  nothing from the pass is applied, the script exits non-zero, and the next pass decides again from a fresh snapshot.
- **Ingestion during a merge** cannot leave an activity on a removed application: both run under `BEGIN IMMEDIATE`,
  and a merge decided on an older snapshot is refused as stale.

### World Model consistency and activation

World Model beliefs about an application are keyed by its id (`career.application/<id>`), and a merge does not
rewrite them. If a merge removed an application that has beliefs, every consumer would diverge:

| Consumer | Effect of a merge on beliefs about the removed application |
|---|---|
| Career workspace | Consistent: it reads the career store, where the activities and events moved to the kept application |
| World Model grounding (router world context) | The removed application stays a separate, stale entity next to the kept one, until freshness decay |
| Memory Archive and Beliefs view | The beliefs stay listed, with provenance pointing at a row that no longer exists |
| Cognitive Atlas | An orphan node and stale pathways |
| Timeline | The career timeline is consistent. World Model evidence still attributes moved events to the removed id |
| Learning (`/learning/career-events`) | Moved events reappear under the kept id: double counting, or ids the ledger never saw |
| Corrections (ADR-0017) | Corrections are scoped to exact claims (D-8). A correction about the removed id would target an application the store no longer has; a correction of merged evidence could suppress genuine evidence (D-10) |

**Mechanism (later work, not in this PR):** an inferred identity-supersession observation. An applied merge becomes
a World Model observation `career.application/<removed> same_as career.application/<kept>`. It is:
- `INFERRED`, an interpretation under ADR-0017 D-7, with the merge's audit id and recomputed evidence as provenance;
- ingested through the existing observation path, so the World Model stays the only authority over beliefs.

Consumers resolve the identity at read time. They show the removed application as merged into the kept one, and
never combine or rewrite belief values; each claim keeps its own evidence and provenance.
- **Owner role.** The owner can confirm the identity (ADR-0017 confirm) or dispute it. A disputed identity is never
  merged again.
- **Reversal** emits a superseding observation that withdraws the identity.
- **FORGET.** Erasing either application erases the identity observation.

Nothing is retracted, deleted or tombstoned by a merge (D-11).

**Activation is blocked until then:**
- the API holds every merge while the World Model erasure ledger is not configured for it;
- the API holds any merge involving an application with World Model beliefs;
- the watcher runs the resolver in dry-run only (no `--apply`).

Automatic merging is enabled only by a later reviewed change, after the identity-supersession mechanism and its
consumers exist.

### Retained career data and Privacy/FORGET

Each `entity_merge` audit row keeps:
- the resolver's `before_json` summary of both applications: company, role, stage, inbox, recruiter email and name,
  thread ids, and up to five subjects;
- the recomputed evidence: score, reasons and the claimed confidence;
- a reversal record:
  - the removed `job_applications` row in full (today: id, company_id, role_title, stage, source, source_account,
    confidence, first_seen, last_activity, recruiter_id, status, notes);
  - the kept application's prior stage and last activity;
  - the moved activity and event ids;
  - SHA-256 digests of the kept application's post-merge row, activities and events.

`entity_merge_reversed` rows keep the merge's after-record and the restored id.

These are copies of owner-personal career data. The career Privacy/FORGET extension (separate work, not yet built)
must cover them: erasing an application erases or redacts every merge and reversal row that names it, including
`before_json` and the reversal record. Until that extension exists:
- merges are held for any application with World Model beliefs;
- the World Model erasure tombstones are honoured at merge and at reversal.

With A2b, the watcher, ingestion and resolver open no database. The one-off repair tools in the historical directory
are not scheduled and are out of scope.

## Tests

- `services/core-api/tests/test_career_intake.py` covers authentication, validation, semantics, idempotency,
  concurrency, rollback and parity.
- `services/core-api/tests/test_career_intake_client.py` runs the client, ingestion and watcher end to end against
  the handlers.
- `services/core-api/tests/test_career_resolver.py` covers the resolver credential, the snapshot, validation, the
  trust boundary (claimed confidence never authorizes; model-derived matches are refused; unrelated and unambiguous
  pairs, stale revisions, the keeper rule; held merges for FORGET tombstones, owner-asserted beliefs, World Model
  beliefs, competing candidates, cross-mailbox threads, shared recruiters, different companies and conflicting roles;
  an unreadable or changing erasure ledger), merge semantics and retained evidence, exact reversal and every refusal
  of a reversal after later changes or concurrent FORGET, atomicity, replay, concurrency (identical passes, and ingestion racing a merge), failure recovery,
  and parity: the preserved `entity_resolver.py` and the API resolver run on identical databases over two passes; the
  decision lines match (model-derived merges as `REVIEW`) and the tables match the preserved resolver with its model
  merges set aside; the API's evidence code must equal the resolver's over thousands of generated pairs.

Both use synthetic data only.
