/**
 * Owner career corrections, from the browser (Cognitive Integrity CI-5, ADR-0017).
 *
 * The browser can read the review list and PROPOSE a correction through `/api/lilith/corrections`. It can never apply
 * one: approval is the owner's, with the K-ROOT signer, outside the web app. Both calls never throw.
 */

import type { CorrectionAction, CorrectionField, SafeProposal, SafeReview } from "@/server/correction-visibility";

export type {
  CorrectionAction, CorrectionField, SafePreview, SafeProposal, SafeReview, SafeSummary, SafeTarget,
} from "@/server/correction-visibility";

export type ProposalTarget =
  | { kind: "application"; ref: string }
  | { kind: "field"; ref: string; field: CorrectionField; value?: string }
  | { kind: "message"; ref: `activity:${string}` }
  | { kind: "correction"; ref: string };

export type Outcome<T> = { ok: true; value: T } | { ok: false; error: string };

const ENDPOINT = "/api/lilith/corrections";

async function call<T>(init?: RequestInit): Promise<Outcome<T>> {
  try {
    const res = await fetch(ENDPOINT, { cache: "no-store", ...init });
    const body = await res.json().catch(() => null);
    if (!res.ok) {
      const error = body && typeof body.error === "string" ? body.error : `HTTP_${res.status}`;
      return { ok: false, error };
    }
    return { ok: true, value: body as T };
  } catch {
    return { ok: false, error: "UNREACHABLE" };
  }
}

export function fetchCorrections(): Promise<Outcome<SafeReview>> {
  return call<SafeReview>();
}

export function proposeCorrection(action: CorrectionAction, targets: ProposalTarget[], reason?: string): Promise<Outcome<SafeProposal>> {
  return call<SafeProposal>({
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(reason ? { action, targets, reason } : { action, targets }),
  });
}

/** Plain words for the closed refusal codes the Core API returns. */
export function refusalText(code: string): string {
  const known: Record<string, string> = {
    TARGET_ALREADY_CORRECTED: "That is already corrected. Revoke the earlier correction first.",
    UNKNOWN_TARGET: "That record no longer exists.",
    REVOKE_OF_REVOKE: "A revoke cannot itself be revoked.",
    CORRECTION_STORE_UNAVAILABLE: "The correction store is not reachable right now.",
    INVALID_PROPOSAL: "That correction is not valid.",
    UNREACHABLE: "LILITH is not reachable right now.",
  };
  return known[code] ?? "The correction was not accepted.";
}

/** "retract" -> "Retract", for headings. */
export const ACTION_LABEL: Record<CorrectionAction, string> = {
  confirm: "Confirm",
  dispute: "Dispute",
  retract: "Retract",
  quarantine: "Mark as test email",
  revoke: "Revoke",
};
