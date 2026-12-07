/**
 * What the owner review screen may see of career corrections (Cognitive Integrity CI-5, ADR-0017).
 *
 * The Core API's correction store keeps each proposal's exact document: target refs, which for a message are the
 * mailbox message id, and digests of the expected state. The browser needs none of the raw ids. Every response is
 * REBUILT here from an allow-list, the same way world-visibility treats beliefs:
 *
 *   - a message target keeps only its kind (the dry run names the application it belongs to);
 *   - application ids, field names, owner-typed values, states, labels, counts and timestamps are type-checked;
 *   - the frozen action keeps its digest, so the owner can compare it with what the signer ceremony shows;
 *   - who proposed is reduced to "you" (the owner's own write) or "agent" (a scoped client, such as Hermes);
 *   - anything that cannot be validated fails closed (502), nothing forwarded.
 *
 * And what the browser may SEND: a proposal only. The web app never applies a correction: approval is the owner's,
 * through the K-ROOT signer (ADR-0017 D-12, D-13).
 */

export const CORRECTION_ACTIONS = ["confirm", "dispute", "retract", "quarantine", "revoke"] as const;
export type CorrectionAction = (typeof CORRECTION_ACTIONS)[number];
export const CORRECTION_FIELDS = ["stage", "role", "company"] as const;
export type CorrectionField = (typeof CORRECTION_FIELDS)[number];
export type TargetKind = "application" | "field" | "message" | "correction";

/** Which actions each target kind allows (the Core API's CC_TARGET_ACTIONS). */
export const TARGET_ACTIONS: Readonly<Record<TargetKind, readonly CorrectionAction[]>> = {
  application: ["confirm", "dispute", "retract"],
  field: ["confirm", "dispute", "retract"],
  message: ["retract", "quarantine"],
  correction: ["revoke"],
};

export interface SafeTarget {
  kind: TargetKind;
  /** The application id or correction id; null for a message (its mailbox id never leaves the server). */
  ref: string | null;
  field?: CorrectionField;
  value?: string;
}

export interface SafeSummary {
  visible: boolean;
  state?: string | null;
  values?: Partial<Record<CorrectionField, string | null>>;
  labels?: Partial<Record<CorrectionField, string>>;
  activity_records?: number;
}

export interface SafePreview {
  application_id: number;
  before: SafeSummary | null;
  after: SafeSummary | null;
  career: "shown" | "hidden";
  archive_records: number;
  world: { field: CorrectionField; before: string; after: string }[];
}

export interface SafeProposal {
  proposal_id: string;
  action: CorrectionAction;
  status: string;
  reason: string | null;
  proposed_by: "you" | "agent";
  created_at: string;
  expires_at: string;
  correction_id: string | null;
  action_digest: string;
  stale: boolean | null;
  targets: SafeTarget[];
  preview: SafePreview[];
}

export interface SafeCorrection {
  correction_id: string;
  proposal_id: string;
  action: CorrectionAction;
  revision: number;
  applied_at: string;
  revoked: boolean;
}

export interface SafeReview {
  revision: number;
  authority_available: boolean;
  proposals: SafeProposal[];
  corrections: SafeCorrection[];
}

type Json = Record<string, unknown>;
const obj = (v: unknown): v is Json => typeof v === "object" && v !== null && !Array.isArray(v);
const str = (v: unknown, max = 512): v is string => typeof v === "string" && v.length > 0 && v.length <= max;
const nat = (v: unknown): v is number => Number.isInteger(v) && (v as number) >= 0;
const STAMP = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/;
const PROPOSAL = /^wcp\.[0-9a-f]{24}$/;
const CORRECTION = /^wco\.[0-9a-f]{24}$/;
const APP = /^[1-9][0-9]{0,17}$/;
const DIGEST = /^[0-9a-f]{64}$/;
const STATUS = new Set(["PENDING", "APPLIED", "EXPIRED", "REFUSED"]);
const LABELS = new Set(["interpreted", "you_confirmed", "disputed", "retracted"]);
const STATES = new Set(["CONFIRMED", "DISPUTED", "RETRACTED", "QUARANTINED"]);
const LIFECYCLE = new Set(["ACTIVE", "CONFLICTED", "SUPERSEDED"]);
const WORLD_FIELD: Record<string, CorrectionField> = { status: "stage", role: "role", company: "company" };

class Unsafe extends Error {}
const need = (ok: boolean, what: string) => { if (!ok) throw new Unsafe(what); };
const isAction = (v: unknown): v is CorrectionAction => CORRECTION_ACTIONS.includes(v as CorrectionAction);
const isField = (v: unknown): v is CorrectionField => CORRECTION_FIELDS.includes(v as CorrectionField);

function safeTarget(t: unknown): SafeTarget {
  need(obj(t), "target");
  const x = t as Json;
  need(x.kind === "application" || x.kind === "field" || x.kind === "message" || x.kind === "correction", "kind");
  const kind = x.kind as TargetKind;
  if (kind === "message") return { kind, ref: null };
  need(typeof x.ref === "string" && (kind === "correction" ? CORRECTION : APP).test(x.ref), "ref");
  const out: SafeTarget = { kind, ref: x.ref as string };
  if (kind === "field") {
    need(isField(x.field), "field");
    out.field = x.field as CorrectionField;
    if (x.value !== undefined) { need(str(x.value, 500), "value"); out.value = x.value as string; }
  }
  return out;
}

function safeSummary(s: unknown): SafeSummary | null {
  if (s === null || s === undefined) return null;
  need(obj(s) && typeof s.visible === "boolean", "summary");
  const x = s as Json;
  if (!x.visible) return { visible: false };
  const out: SafeSummary = { visible: true, state: null, values: {}, labels: {} };
  need(x.state === null || x.state === undefined || STATES.has(x.state as string), "summary state");
  out.state = (x.state as string | null | undefined) ?? null;
  need(obj(x.values) && obj(x.labels), "summary fields");
  for (const f of CORRECTION_FIELDS) {
    const v = (x.values as Json)[f], l = (x.labels as Json)[f];
    need(v === null || v === undefined || str(v, 500), "value");
    need(l === undefined || LABELS.has(l as string), "label");
    out.values![f] = (v as string | null | undefined) ?? null;
    if (l !== undefined) out.labels![f] = l as string;
  }
  if (nat(x.activity_records)) out.activity_records = x.activity_records;
  return out;
}

function safePreview(p: unknown): SafePreview {
  need(obj(p), "preview");
  const x = p as Json;
  need(nat(x.application_id) && (x.application_id as number) > 0, "preview app");
  need(obj(x.consumers), "consumers");
  const c = x.consumers as Json;
  need(c.career === "shown" || c.career === "hidden", "career");
  need(Array.isArray(c.world_model), "world");
  const world = (c.world_model as unknown[]).map((w) => {
    need(obj(w) && typeof w.key === "string", "world row");
    const predicate = (w as Json).key as string;
    const field = WORLD_FIELD[predicate.slice(predicate.lastIndexOf(":") + 1)];
    need(field !== undefined && LIFECYCLE.has((w as Json).before as string) && LIFECYCLE.has((w as Json).after as string), "world state");
    return { field, before: (w as Json).before as string, after: (w as Json).after as string };
  });
  return {
    application_id: x.application_id as number,
    before: safeSummary(x.before),
    after: safeSummary(x.after),
    career: c.career as "shown" | "hidden",
    archive_records: nat(c.archive_records) ? c.archive_records : 0,
    world,
  };
}

/** A proposal as the review list (`_cc_proposal_wire`) or the propose response returns it. */
export function safeProposal(p: unknown): SafeProposal {
  need(obj(p), "proposal");
  const x = p as Json;
  need(typeof x.proposal_id === "string" && PROPOSAL.test(x.proposal_id), "id");
  const document = x.document as Json;
  need(obj(document) && Array.isArray(document.targets), "document");
  const action = (x.action !== undefined && typeof x.action === "string" ? x.action : document.action);
  need(isAction(action), "action");
  need(typeof x.action_digest === "string" && DIGEST.test(x.action_digest), "digest");
  const created = x.created_at ?? document.createdAt, expires = x.expires_at ?? document.expiresAt;
  need(typeof created === "string" && STAMP.test(created) && typeof expires === "string" && STAMP.test(expires), "times");
  const status = x.status ?? "PENDING";
  need(STATUS.has(status as string), "status");
  need(x.reason === null || x.reason === undefined || str(x.reason, 500), "reason");
  need(x.correction_id === null || x.correction_id === undefined
    || (typeof x.correction_id === "string" && CORRECTION.test(x.correction_id)), "correction");
  need(x.stale === undefined || typeof x.stale === "boolean", "stale");
  need(x.preview === undefined || Array.isArray(x.preview), "preview list");
  const by = x.proposed_by;
  return {
    proposal_id: x.proposal_id as string,
    action: action as CorrectionAction,
    status: status as string,
    reason: (x.reason as string | null | undefined) ?? null,
    proposed_by: typeof by === "string" && by.startsWith("agent:") ? "agent" : "you",
    created_at: created as string,
    expires_at: expires as string,
    correction_id: (x.correction_id as string | null | undefined) ?? null,
    action_digest: x.action_digest as string,
    stale: typeof x.stale === "boolean" ? x.stale : null,
    targets: (document.targets as unknown[]).map(safeTarget),
    preview: ((x.preview as unknown[]) ?? []).map(safePreview),
  };
}

function safeCorrection(c: unknown): SafeCorrection {
  need(obj(c), "correction");
  const x = c as Json;
  need(typeof x.correction_id === "string" && CORRECTION.test(x.correction_id)
    && typeof x.proposal_id === "string" && PROPOSAL.test(x.proposal_id), "ids");
  need(isAction(x.action) && nat(x.revision) && typeof x.applied_at === "string" && STAMP.test(x.applied_at), "fields");
  need(x.revoked_by === null || x.revoked_by === undefined
    || (typeof x.revoked_by === "string" && CORRECTION.test(x.revoked_by)), "revoked");
  return {
    correction_id: x.correction_id as string, proposal_id: x.proposal_id as string, action: x.action as CorrectionAction,
    revision: x.revision as number, applied_at: x.applied_at as string, revoked: typeof x.revoked_by === "string",
  };
}

export interface SafeResponse {
  status: number;
  body: string;
}

const json = (status: number, value: unknown): SafeResponse => ({ status, body: JSON.stringify(value) });

/** The review list for the browser (`GET /os/world/corrections/review`). */
export function sanitizeReview(upstreamStatus: number, upstreamBody: string): SafeResponse {
  if (upstreamStatus < 200 || upstreamStatus >= 300) return json(upstreamStatus, { error: "correction store unavailable" });
  try {
    const x: unknown = JSON.parse(upstreamBody);
    need(obj(x) && nat(x.revision) && Array.isArray(x.proposals) && Array.isArray(x.corrections), "review");
    const r = x as Json;
    const review: SafeReview = {
      revision: r.revision as number,
      authority_available: r.authority_available === true,
      proposals: (r.proposals as unknown[]).map(safeProposal),
      corrections: (r.corrections as unknown[]).map(safeCorrection),
    };
    return json(200, review);
  } catch {
    return json(502, { error: "correction store response could not be validated" });
  }
}

/** A propose response for the browser; a refusal keeps only its closed code. */
export function sanitizeProposeResponse(upstreamStatus: number, upstreamBody: string): SafeResponse {
  if (upstreamStatus < 200 || upstreamStatus >= 300) {
    let code = "CORRECTION_REFUSED";
    try {
      const d = (JSON.parse(upstreamBody) as Json).detail;
      if (typeof d === "string" && /^[A-Z][A-Z_:]{0,79}$/.test(d)) code = d;
    } catch { /* keep the generic code */ }
    return json(upstreamStatus, { error: code });
  }
  try {
    return json(200, safeProposal(JSON.parse(upstreamBody)));
  } catch {
    return json(502, { error: "correction store response could not be validated" });
  }
}

/**
 * The only body the browser may send: a proposal. Returns the exact object to forward, or null. Message targets
 * name the career activity they produced (`activity:<id>`), never a mailbox id.
 */
export function proposalBody(body: unknown): Json | null {
  if (!obj(body) || !isAction(body.action) || !Array.isArray(body.targets)) return null;
  const extra = Object.keys(body).filter((k) => !["action", "targets", "reason"].includes(k));
  if (extra.length || body.targets.length < 1 || body.targets.length > 50) return null;
  if (body.reason !== undefined && !(typeof body.reason === "string" && body.reason.length <= 500)) return null;
  const action = body.action as CorrectionAction;
  const targets: Json[] = [];
  for (const t of body.targets as unknown[]) {
    if (!obj(t)) return null;
    const kind = t.kind as TargetKind;
    if (!(kind in TARGET_ACTIONS) || !TARGET_ACTIONS[kind].includes(action)) return null;
    const keys = Object.keys(t);
    if (kind === "message") {
      if (keys.length !== 2 || typeof t.ref !== "string" || !/^activity:[1-9][0-9]{0,17}$/.test(t.ref)) return null;
      targets.push({ kind, ref: t.ref });
    } else if (kind === "correction") {
      if (keys.length !== 2 || typeof t.ref !== "string" || !CORRECTION.test(t.ref)) return null;
      targets.push({ kind, ref: t.ref });
    } else {
      const ref = typeof t.ref === "number" ? String(t.ref) : t.ref;
      if (typeof ref !== "string" || !APP.test(ref)) return null;
      if (kind === "application") {
        if (keys.length !== 2) return null;
        targets.push({ kind, ref });
      } else {
        if (!isField(t.field)) return null;
        const withValue = action === "confirm";
        if (keys.length !== (withValue ? 4 : 3)) return null;
        if (withValue && !(typeof t.value === "string" && t.value.trim().length > 0 && t.value.length <= 500)) return null;
        targets.push(withValue ? { kind, ref, field: t.field, value: (t.value as string).trim() } : { kind, ref, field: t.field });
      }
    }
  }
  const out: Json = { action, targets };
  if (typeof body.reason === "string" && body.reason.trim()) out.reason = body.reason.trim();
  return out;
}
