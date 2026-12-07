# Scoped Core API clients and loopback observation (Phase A4-1a/1b)

**Status: source and synthetic tests only. Nothing is installed, no credential is issued, and loopback trust on PROD
is unchanged.**

## Why

The on-host clients reach the Core API over loopback and are trusted because of it (`LILITH_OS_TRUST_LOOPBACK=1`).
Any local process gets the same trust. This change gives each client its own credential that opens only the routes it
uses. It also adds a way to observe who still relies on loopback trust before anyone decides to turn it off.

## Scopes

| Scope | Credential (API and client environment) | Client | Routes |
|---|---|---|---|
| `router-read` | `LILITH_OS_ROUTER_READ_TOKEN` | router modules in the Hermes gateway (world context, goals appraisal, commitments, timeline, social preferences) | `GET /os/world`, `/os/world/{key}`, `/os/tasks`, `/os/drafts`, `/os/goals`, `/os/goals/focus`, `/career/applications`, `/os/owner-memory` |
| `hermes-goals` | `LILITH_OS_HERMES_GOALS_TOKEN` | `commitment_sync.py` (Hermes cron) | `GET /os/goals`, `POST /os/goals`, `POST /os/goals/{goal_id}/transition` |
| `owner-memory-propose` | `LILITH_OS_OWNER_MEMORY_TOKEN` | `owner_memory_review.py`, `owner_memory_sync.py`, the Hermes CLI approval (`write_approval_commands.py`) | `GET`/`POST /os/owner-memory`, `GET`/`POST /os/learning-events`, `GET /os/goals`; propose and review career corrections (`POST /os/world/corrections/proposals`, `GET /os/world/corrections/review`) |
| `owner-correction-commit` | `LILITH_OS_OWNER_CORRECTION_TOKEN` (root-only: `api.env` and `/etc/lilith-first-memory-dev/correction-client.json`, `root:root 0600`; the root bridge hands it on fd 4 to the host it launches, for the `career-correction` form only) | the First Memory host's `career-correction` form only | `GET /os/world/corrections/proposals/{proposal_id}`, `POST /os/world/corrections/apply`, `POST /os/world/corrections/fence`. The K-ROOT signer stays the only approval authority: the host verifies and RESERVEs the signer's evidence before it commits. The apply also checks the owner's own WebAuthn proof over that exact proposal (`LILITH_OS_OWNER_REGISTRATION`) as a second binding. The fence (interrupted-commit recovery) answers APPLIED or fences the evidence under the apply's write lock, so a commit still in flight can never land after its evidence is abandoned |

The career scopes (intake, resolver, notify) and learning-read keep their own headers and are unaffected.

Rules (`services/core-api/app.py`, section "SCOPED CLIENTS AND LOOPBACK OBSERVATION"):
- The credential travels in `x-lilith-os-client`. A request that carries it is decided by its scope alone:
  - in scope: allowed;
  - out of scope: 403;
  - unknown value: 401.

  Neither loopback trust nor the general read or write token can widen it.
- A server value shorter than 32 characters never matches.
- Unconfigured read or write auth still refuses (503), as before.
- Every client also sends `x-lilith-os-client-tag` (`router`, `commitment-sync`, `owner-memory-review`,
  `owner-memory-sync`, `hermes-cli-approval`), whether or not its credential is delivered. The tag only labels
  observation records; it grants nothing.
- With no credential delivered, a client behaves exactly as before. Rollout is therefore safe in either order.

Protected approvals are unchanged: an owner-approved write still needs signer evidence where ADR-0017 requires it.
These scopes let Hermes keep doing what it does today (read context, sync commitments, propose and record approved
memories), with nothing more.

## Loopback observation

`LILITH_OS_TRUST_LOOPBACK`:

| Value | Behaviour |
|---|---|
| `1` | loopback callers trusted (today) |
| `observe` | still trusted. Each loopback request that would fail without that trust writes one JSON line to stderr (the journal): `event`, `at`, `method`, the **route template** (never the raw path), `status`, `detail` and the sanitized `client_tag` |
| anything else | not trusted |

Never logged: credentials, any header value except a sanitized tag, path parameters, query strings or bodies. A test
asserts this.

## Delivery (by the A4 identity work; not done here)

- API side: the three values go into the Core API's root-owned EnvironmentFile.
- Client side: a root 0600 EnvironmentFile drop-in for `hermes-gateway.service`. Hermes cron scripts and the CLI
  inherit the gateway's environment.

## PROD sequence (each step needs its own approval)

1. Deploy the API in `observe`, plus the client changes.
2. Deliver the client credentials.
3. Observe for 14 days.
4. Report every remaining caller and route to the owner. The PROD access log has loopback callers that no client in
   this repository explains: `/system/status`, `/meetings/*`, `/memory/*` and `/os/overview`. They are probably
   productivity scripts or an operator tunnel, and the observation names them by route and tag.
5. Enforce only on the owner's approval, and only when every would-fail entry is explained.

## Tests

`services/core-api/tests/test_scoped_clients.py` covers:
- the scope table: every route exists; nothing destructive, career, learning or conversation is in any scope;
- reads and writes per scope, with loopback off and on;
- out-of-scope refusal;
- no rescue by the write token or loopback;
- observe records, and the absence of secrets in them;
- client headers, with and without the credential.

`deploy/prod/tests/test_p4_timeline.py` and `test_owner_memory_review.py` follow the request object.
