# ADR-0017: The owner accepts corrections to owner-personal career information

- **Status:** Accepted
- **Date:** 2026-12-06
- **Owners:** Project maintainers; owner decision of 2026-12-06
- **Related:** ADR-0002, ADR-0003, ADR-0004, ADR-0007, ADR-0009, ADR-0013;
  ledger EPI-11; `services/authority-dev`; owner-memory control (15B2b-B);
  relationship-origin correction (PRs #374, #375)

> **Accepted by the owner on 2026-12-06.** Acceptance records the decision only. It authorizes no correction,
> signer change, deployment, runtime change or data movement; each of those still needs its own reviewed change and
> approval.

## Context

LILITH derives career records (applications, organisations, contacts, activities and the World
Model beliefs built from them) from the owner's mail. Some of those records can be wrong:
- test messages;
- a classification error, such as a referral recorded as an application;
- an entity-resolution error, such as a sender's mail domain recorded as an organisation's domain;
- a contact linked to the wrong person.

Only the owner knows which of their own applications and interviews are real.

ADR-0013 keeps claims, evidence and conflicts and separates any preferred value as a
non-authoritative projection. Its EP-16 leaves the World Model owner and acceptor undecided, and
EPI-11 keeps open whether world beliefs need governed acceptance. ADR-0007 (OD-1, OD-4, OD-5)
requires a designated semantic owner before any change counts as accepted.

Without a designation, a correction to the owner's career records has no acceptor. Any component
that writes one would accept on the owner's behalf, which ADR-0007 OD-5 and ADR-0009 forbid.

Facts this ADR relies on:
- **The signer:** LILITH already has an owner-approval authority. The authority signer under the
  K-ROOT-backed owner registration issues single-use owner evidence only after verifying an owner
  WebAuthn assertion over a frozen action. Its ledger advances are recorded by the recovery witness.
- **Signer purposes:** the signer's purposes are a closed set. Neither covers career or belief
  corrections.
- **Owner-memory approvals today:** they are recorded with a provenance value supplied by the caller.
  That value is a record of intent, not cryptographic owner evidence.

## Decision

### Domain and acceptor

- **D-1. Domain.** *Owner-personal career information* is the class of World Model claims, and the
  career records they derive from, whose subject is the owner's own career:
  - the owner's applications, interviews, offers and outcomes;
  - the owner's referrals;
  - the organisations, roles and contacts as they relate to the owner;
  - the activities and events recorded for them.
- **D-2. Acceptor.** The owner, the human principal of the K-ROOT-backed owner registration, is the
  sole acceptor for confirmations and corrections in this domain (ADR-0007 OD-1, OD-5). No model,
  agent, runtime, service, database or projection accepts on the owner's behalf (OD-9, ADR-0013
  EP-14).
- **D-3. Scope limit.** This designation covers owner-personal career information only. It does not
  designate an owner or acceptor for the rest of the World Model. EPI-11 stays open for every other
  domain.

### Owner confirmation versus verification

- **D-4. Owner confirmation is an assertion, not verification.** An accepted owner confirmation is
  recorded as an owner assertion (`USER_ASSERTED`, source class `OWNER_CONFIRMATION`).
- **D-5. VERIFIED is reserved.** `VERIFIED` is reserved for independent external verification, with a
  reference to the external check.
- **D-6. No conversion.** An owner confirmation never becomes `VERIFIED` because the owner approved
  it, and consumers must be able to tell the two apart (ADR-0013 EP-15).
- **D-7. Interpretations stay interpretations.** Model-derived fields (for example a classified stage
  or role) remain interpretations until the owner confirms them, and are never presented as verified.

### Corrections

- **D-8. Kinds and history.** Corrections are confirm, dispute, retract and revoke, scoped to exact
  targets (a claim, an evidence item, a message or a record).
- **D-9. Disputed and retracted claims.** A disputed claim stays disputed until the owner resolves it;
  repeated or newer evidence cannot clear it. A retracted claim stays retracted; new evidence for it is
  recorded, but it cannot reactivate the claim. Evidence that contradicts an owner confirmation
  creates a conflict and never silently overwrites it.
- **D-10. Mixed evidence.** Correcting one message's evidence must not suppress the genuine evidence
  of the same record.
- **D-11. Not erasure.** Retraction is not erasure. A correction never deletes or tombstones. Erasure
  of career information, if ever needed, is a separate Privacy/FORGET extension. Privacy remains the
  exclusive erasure authority.

### Authority

- **D-12. One approval authority.** A protected correction in this domain is accepted only with owner
  evidence from the existing K-ROOT-backed authority signer. No second approval authority is created:
  - no web-session token;
  - no conversational command;
  - no caller-supplied provenance value;
  - no separate key.
  Front-door authentication (for example the web application's access control) authenticates a
  session; it is not owner evidence.
- **D-13. Proposing is not approving.** Hermes and other agents may propose corrections. They cannot
  approve them. A conversational command such as `/memory approve` never substitutes for owner
  evidence where a protected write requires it (ADR-0007 OD-4; ADR-0009).
- **D-14. A new signer purpose needs its own review.** Accepting corrections requires a new signer
  purpose, introduced only through a separate reviewed change. That change must provide:
  - domain separation from every existing purpose;
  - binding to the exact target list and expected revisions;
  - expiry;
  - single use and replay protection;
  - compatibility with the recovery witness.
  It is not part of this ADR and is not implemented by it.
- **D-15. Approval method.** Approval initially reuses the existing workstation approval mechanism. A
  browser passkey, or any change to the registered WebAuthn relying party, is a later, separately
  approved milestone.

## Alternatives considered

### A web-session token as approval evidence

The web application already enforces owner-only access. Using its session token as approval would
add a second approver rooted outside K-ROOT and outside the recovery witness. That is the competing
authority this ADR rejects.

### Hermes-mediated approval

Approval inside the conversational agent is convenient. However, the component that proposes would
also authorise, which contradicts ADR-0007 OD-4/OD-5 and ADR-0009.

### Status quo

Corrections would have no acceptor. Any implementation would either do nothing or accept on the
owner's behalf.

## Consequences

### Positive

- Career corrections have a designated acceptor and a single, witnessed approval authority.
- Owner confirmations stay distinguishable from verified facts and from model interpretations.
- Erasure stays with Privacy/FORGET.

### Negative and tradeoffs

- Each protected correction batch needs an owner ceremony on the workstation until a browser
  approval milestone exists.
- Corrections cannot be applied until the signer purpose is reviewed and released, and until the
  Core API and its data sit behind an identity the agent cannot use.

### Operational and migration impact

- The existing owner-memory approval path is not changed by this ADR. Its consumers are audited
  before any change to how local callers are trusted.
- No production data is corrected by this ADR.

## Security, privacy, and trust boundaries

- Owner evidence comes only from the K-ROOT-backed signer. Agents hold no approval capability.
- A correction is bound to exact targets and expected revisions, single use, with an expiry.
- Corrections keep claims, evidence and history; personal data is erased only through Privacy/FORGET.

## Validation

- Synthetic tests covering:
  - an agent-only approval is refused;
  - replayed, expired and wrong-target evidence is refused;
  - a duplicate approval is idempotent;
  - conflicting approvals are ordered;
  - a disputed claim stays disputed under repeated evidence;
  - a retracted claim is not revived;
  - mixed evidence keeps the genuine records;
  - a failed apply rolls back completely;
  - no correction deletes or tombstones.
- Consumers (career views, archive, atlas, timeline, summaries, router grounding, background
  learning) show confirmed, interpreted and verified states distinctly and hide retracted scopes.

## Revisit triggers

- A browser or hardware owner credential is registered under K-ROOT.
- A World Model owner is designated for other domains (EPI-11).
- Career erasure is required (Privacy/FORGET extension).
