# Career notifications through a separate sender (Phase A4-c1)

Today the career watcher sends the Discord message for each career stage change itself, so the process that reads
career mail also holds the Discord credential. Phase A4 runs the career watcher under its own identity, and that
identity should hold neither the Discord credential nor any route beyond career intake. Stage-change notifications
therefore move to a separate sender, which reads pending notifications through a scoped route and marks them sent.

**Status: DEV only, synthetic tests, nothing installed.** No production service, credential or data change.

## A4-c1a: Core API routes

| Route | Purpose |
|---|---|
| `GET /career/notifications/pending` | pending career stage-change notifications, oldest first, at most 50 |
| `POST /career/notifications/sent` | `{"audit_ids": [...]}`: mark delivered notifications sent |

### Credential

- The routes require `x-lilith-os-career-notify`, matching `LILITH_OS_CAREER_NOTIFY_TOKEN` (at least 32 characters).
- If the token is unset or too short, both routes return 503 and touch nothing.
- No other credential opens them:
  - not the career-intake, career-resolver, learning-read or general read and write tokens;
  - not loopback trust, nor the open read or write modes.

  This holds at the handler and at the HTTP read gate.
- The notify credential opens no other route. It cannot record, merge, read applications or change anything except
  the notification flags of pending career stage-change rows.

### The pending projection

Each notification carries exactly the fields of today's Discord message: `audit_id`, `application_id`, `company`,
`role`, `previous_stage`, `new_stage`, `confidence` and `created_at`. Company and role are the values recorded when
the stage changed. No subject, snippet, address, recruiter or mailbox is returned.

- **Read-only.** A read-only connection; the store is never created.
- **Window.** Rows older than 48 hours (`CAREER_NOTIFY_WINDOW_HOURS`) expire. They are never offered and never changed,
  so a backlog the old watcher left pending (it marked only the latest row per application) is not delivered late.
- **Skipped rows:**
  - rows whose application no longer exists, as the old watcher skipped them;
  - malformed rows.
- **FORGET.** Applications erased by FORGET (World Model tombstones) are never offered. An unreadable or
  in-progress erasure ledger refuses the read (503).

### Marking sent

- Marking is by exact audit id, as `POST /career/intake/notified` does.
- Only rows that are pending career stage-change rows change: `notification_pending` becomes 0 and
  `notification_sent` becomes 1, and the rest of the metadata is kept.
- A replay changes nothing.

`POST /career/intake/notified` stays until the watcher stops sending (A4-c1b), so both paths mark the same flags.

## Tests

`services/core-api/tests/test_career_notify.py` (synthetic) covers:
- authentication, at the handler and at the read gate;
- the closed projection, the window, skipped and erased applications;
- read-only behaviour;
- exact-id marking, replay and the locked store.

The Phase A credential matrix gains the notify route once A2b (#466) is merged.
