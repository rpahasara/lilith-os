/**
 * Headless regression test for owner career corrections in the web app (Cognitive Integrity CI-4/CI-5, ADR-0017).
 *
 *   Authority: the browser can propose and never apply; the corrections route has no apply path; a proposal body is
 *   validated to the closed grammar before it is forwarded.
 *   Privacy: a message target's mailbox id never reaches the browser; responses are rebuilt from an allow-list and
 *   anything unexpected fails closed.
 *   Knowledge: received / interpreted / you confirmed / disputed are labelled distinctly, on Career and on Beliefs.
 *
 * Every fixture is invented. Run by `npm run test:core`.
 */
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { proposalBody, sanitizeProposeResponse, sanitizeReview } from "@/server/correction-visibility";
import { sanitizeWorldResponse } from "@/server/world-visibility";
import { CorrectionPanel } from "@/components/career/correction-panel";
import type { Application } from "@/lib/career/types";

interface Result {
  name: string;
  pass: boolean;
  detail?: string;
}

const root = process.cwd();
const read = (...path: string[]) => readFileSync(join(root, ...path), "utf8");
const D = "a".repeat(64);

const proposal = (extra: Record<string, unknown> = {}) => ({
  proposal_id: "wcp.0123456789abcdef01234567", action: "quarantine", status: "PENDING", reason: null,
  proposed_by: "agent:owner-memory-propose", created_at: "2026-12-01T00:00:00Z", expires_at: "2026-12-04T00:00:00Z",
  correction_id: null, action_digest: D, stale: false,
  document: { protocol: "LILITH_CAREER_CORRECTION_BATCH", action: "quarantine",
    targets: [{ kind: "message", ref: "invented-mailbox-id-19af" }], expected: { "message:invented-mailbox-id-19af": D } },
  action_wire: { payloadDigest: D, actorRefId: "wcp.0123456789abcdef01234567" },
  preview: [{ application_id: 3, before: { visible: true, state: null, values: { stage: "offer", role: "Invented Analyst", company: "Example Org C" }, labels: { stage: "interpreted", role: "interpreted", company: "interpreted" }, activity_records: 2 },
    after: { visible: true, state: null, values: { stage: "applied", role: "Invented Analyst", company: "Example Org C" }, labels: { stage: "interpreted", role: "interpreted", company: "interpreted" }, activity_records: 1 },
    consumers: { career: "shown", archive_records: 1, atlas_timeline: "shown", world_model: [{ key: "career.application:3:status", before: "ACTIVE", after: "ACTIVE" }], router_grounding: "reads world_model and career", learning: "shown" } }],
  ...extra,
});

function check(name: string, fn: () => boolean | string): Result {
  try {
    const out = fn();
    return out === true ? { name, pass: true } : { name, pass: false, detail: typeof out === "string" ? out : "false" };
  } catch (e) {
    return { name, pass: false, detail: String(e) };
  }
}

export function runCorrectionsSelfTest(): Result[] {
  return [
    check("corrections: no apply route in web", () => {
      const src = read("src", "app", "api", "lilith", "corrections", "route.ts");
      const code = src.replace(/\/\*[\s\S]*?\*\//g, "").replace(/\/\/.*$/gm, "");
      return !/corrections\/apply/.test(code) && /corrections\/proposals/.test(code) || "the web route must only propose";
    }),
    check("corrections: proposal grammar", () => {
      const ok = proposalBody({ action: "retract", targets: [{ kind: "application", ref: "7" }], reason: " invented " });
      const field = proposalBody({ action: "confirm", targets: [{ kind: "field", ref: 7, field: "stage", value: " offer " }] });
      const refused = [
        { action: "apply", targets: [{ kind: "application", ref: "7" }] },
        { action: "quarantine", targets: [{ kind: "application", ref: "7" }] },
        { action: "quarantine", targets: [{ kind: "message", ref: "invented-mailbox-id" }] },
        { action: "confirm", targets: [{ kind: "field", ref: "7", field: "stage" }] },
        { action: "retract", targets: [{ kind: "application", ref: "7", extra: 1 }] },
        { action: "retract", targets: [{ kind: "application", ref: "7" }], approval: {} },
        { action: "retract", targets: [] },
      ].map(proposalBody);
      return JSON.stringify(ok) === JSON.stringify({ action: "retract", targets: [{ kind: "application", ref: "7" }], reason: "invented" })
        && JSON.stringify(field) === JSON.stringify({ action: "confirm", targets: [{ kind: "field", ref: "7", field: "stage", value: "offer" }] })
        && refused.every((r) => r === null) || JSON.stringify({ ok, field, refused });
    }),
    check("corrections: mailbox ids never reach browser", () => {
      const out = sanitizeReview(200, JSON.stringify({ revision: 2, authority_available: false, proposals: [proposal()],
        corrections: [{ correction_id: "wco.0123456789abcdef01234567", proposal_id: "wcp.0123456789abcdef01234567", action: "retract", revision: 1, applied_at: "2026-12-01T00:00:00Z", revoked_by: null, evidence_id: "aev.invented" }] }));
      const body = JSON.parse(out.body);
      return out.status === 200 && !out.body.includes("invented-mailbox-id") && !out.body.includes("aev.invented")
        && !out.body.includes("payloadDigest") && body.proposals[0].targets[0].ref === null
        && body.proposals[0].proposed_by === "agent" && body.proposals[0].preview[0].world[0].field === "stage"
        || out.body;
    }),
    check("corrections: unexpected shapes fail closed", () => {
      const bad = sanitizeReview(200, JSON.stringify({ revision: 1, proposals: [proposal({ action_digest: "nope" })], corrections: [] }));
      const refused = sanitizeProposeResponse(409, JSON.stringify({ detail: "TARGET_ALREADY_CORRECTED" }));
      const leaky = sanitizeProposeResponse(400, JSON.stringify({ detail: "value Example Org C is wrong" }));
      return bad.status === 502 && JSON.parse(refused.body).error === "TARGET_ALREADY_CORRECTED"
        && JSON.parse(leaky.body).error === "CORRECTION_REFUSED" || [bad.body, refused.body, leaky.body].join(" | ");
    }),
    check("corrections: belief keeps owner correction", () => {
      const belief = { key: "career.application:7:status", entity_type: "career.application", entity_id: "7", predicate: "status",
        value: "offer", lifecycle_state: "ACTIVE", epistemic_state: "USER_ASSERTED", confidence: { value: 0.9, tier: "high", basis: "user_asserted" },
        provenance: [], created_at: "2026-12-01T00:00:00Z", updated_at: "2026-12-01T00:00:00Z", revision: 1,
        owner_correction: { state: "CONFIRMED", scope: "field", correction_id: "wco.0123456789abcdef01234567" } };
      const out = sanitizeWorldResponse("os/world", 200, JSON.stringify({ beliefs: [belief] }));
      const b = JSON.parse(out.body).beliefs[0];
      const bad = sanitizeWorldResponse("os/world", 200, JSON.stringify({ beliefs: [{ ...belief, owner_correction: { state: "VERIFIED", scope: "field" } }] }));
      return b.owner_correction.state === "CONFIRMED" && !out.body.includes("wco.") && bad.status === 502 || out.body;
    }),
    check("corrections: career knowledge labels", () => {
      const app: Application = { id: "7", company: "Example Robotics", role: "Invented Engineer", stage: "interview", confidence: 80,
        sourceAccount: "gmail", activityCount: 2, lastActivity: "2026-12-01T00:00:00Z", lastActivityLabel: "—",
        knowledge: { labels: { stage: "you_confirmed", role: "interpreted", company: "disputed" }, state: null, hiddenMessages: 1 } };
      const html = renderToStaticMarkup(createElement(CorrectionPanel, { application: app, canCorrect: true,
        events: [{ id: "41", time: "2026-12-01T00:00:00Z", text: "Invented interview invite", kind: "stage", applicationId: "7", correctable: true }] }));
      return ["You confirmed", "Interpreted", "Disputed", "Emails are received evidence", "1 email is hidden", "Test email", "Not mine, or a test"]
        .every((t) => html.includes(t)) && !html.includes("Verified") || html.slice(0, 400);
    }),
  ];
}
