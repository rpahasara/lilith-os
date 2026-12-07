# Gmail credential access for the career identity (Phase A4-c2)

Today the career extractor opens the agent's Google token files, refreshes them and writes them back. Phase A4 runs
career ingestion under its own identity. That identity must read the same mailboxes with the same grant, without
being able to write the agent's token files. It must also refuse a substituted token.

**Status: DEV only, synthetic tests, nothing installed.** This means:
- no OAuth change, no new consent, no client change;
- no credential issuance, rotation or revocation;
- no token is read by anything in this PR.

`gmail_credentials.py` is wired into ingestion by the A4 unit work (c4), not here.

## Delivery

The unit receives each token as `LoadCredential=gmail_<slot>:<existing token path>`. Slots are `primary` and
`secondary`. systemd reads the current file as root at every start of the oneshot unit. As a result:
- the refreshes the agent's timers make today are picked up on the next run;
- a future owner re-grant is picked up with no manual copy.

The career process never writes the file.

## Validation (every run, before any mail is read)

| Check | Source of truth | Failure reason |
|---|---|---|
| The token is an `authorized_user` token with client id, client secret and refresh token | token shape | `token_*`, `*_missing` |
| The OAuth client id's SHA-256 equals the slot's pin | root-owned config | `client_not_pinned` |
| The granted scopes include `gmail.readonly` and stay within the approved set (`gmail.readonly`, `calendar.calendarlist.readonly`, `calendar.events.readonly`) | fixed in code | `scopes_*`, `gmail_readonly_missing` |
| The token endpoint is fixed in code. The token's `token_uri` is ignored | fixed in code | none |
| Refresh succeeds | Google | `invalid_grant`, `refresh_failed_<status>` |
| The refreshed token holds only `gmail.readonly` (default) and only approved scopes | Google response | `refresh_scope_not_narrowed`, `scopes_not_approved` |
| The mailbox (`users.getProfile`) matches the SHA-256 of the slot's pinned address | root-owned config | `account_not_pinned` |

A failure raises `GmailCredentialError`. The caller prints `CAREER GMAIL DEGRADED slot=<slot> reason=<code>` and exits
non-zero; a run never reports success with an account missing. No error contains a token, secret, client id or
address.

## In-memory refresh

- **Narrowed scope.** The refresh asks for `gmail.readonly` only, a subset of the existing grant. The career process
  never holds Calendar access, and no new consent is needed.
  - Google's handling of a narrowed refresh must be **verified on DEV first**. If it is not supported, the config
    can say `"refresh_scope": "granted"`: the approved grant is then accepted unchanged.
- **Wrapped token.** The access token is wrapped for `googleapiclient` without a refresh token, so the library cannot
  refresh or persist anything.
- **Never written back.** The module contains no file writes; a test checks this.

## Config (root-owned, for example `/etc/lilith-career/gmail.json`, root:root 0644)

```json
{"slots": {"primary": {"client_id_sha256": "<64 hex>", "account_sha256": "<64 hex of the lower-cased address>"},
           "secondary": {"client_id_sha256": "<64 hex>", "account_sha256": "<64 hex>"}},
 "refresh_scope": "gmail.readonly"}
```

The config holds digests only: no address, client id or secret. The pins are derived at install time from metadata
already recorded, not from new reads of secrets.

## Extractor compatibility

`install(ext)` replaces the extractor's `load_credentials`. `career_extractor_v2.fetch_account(token_path, ...)` keeps
its signature. The path now only selects the slot, and the agent-side file at that path is never opened.

The test runs the historical `fetch_account` and `headers_of` from the preserved source, with a fake Gmail service, to
prove this.

## Tests

`services/core-api/tests/test_career_gmail_credentials.py` (synthetic tokens, fake token endpoint, no network) covers
every row of the table above:
- the file is never touched, and the token endpoint is fixed;
- narrowed and granted modes;
- config validation;
- extractor compatibility;
- the module's import and write boundaries.
