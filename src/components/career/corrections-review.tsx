"use client";

import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { ClipboardCheck, Undo2 } from "lucide-react";
import { GlassCard } from "@/components/ui/card";
import { WorkspaceHeader } from "@/components/ui/primitives";
import { EmptyState, SectionHeader, StatusBadge } from "@/components/ui/workspace";
import {
  ACTION_LABEL, fetchCorrections, proposeCorrection, refusalText,
  type SafePreview, type SafeProposal, type SafeReview, type SafeSummary, type SafeTarget,
} from "@/lib/corrections/client";
import { shortDate, timeAgo } from "@/lib/utils";

export const CORRECTIONS_IDENTITY = {
  icon: ClipboardCheck,
  eyebrow: "Career · Corrections",
  title: "Corrections",
  description:
    "Corrections to what LILITH believes about your career. You or LILITH can propose one; only you can approve it, with your signer, outside this app. Until then nothing changes. A correction hides or relabels information; it never deletes it, and you can revoke it.",
};

const FIELD_LABEL = { stage: "Stage", role: "Role", company: "Company" } as const;

function targetText(t: SafeTarget): string {
  if (t.kind === "application") return `Application ${t.ref}`;
  if (t.kind === "field") return `${FIELD_LABEL[t.field!]} of application ${t.ref}${t.value ? `: "${t.value}"` : ""}`;
  if (t.kind === "message") return "One received email";
  return `Correction ${t.ref}`;
}

function summaryText(s: SafeSummary | null): string {
  if (!s || !s.visible) return "hidden";
  const v = s.values ?? {};
  return [v.company, v.role, v.stage].filter(Boolean).join(" · ") || "shown";
}

function Preview({ rows }: { rows: SafePreview[] }) {
  if (!rows.length) return null;
  return <ul className="mt-3 space-y-2">{rows.map((r) => <li key={r.application_id} className="rounded-2xl bg-white/[0.025] p-3">
    <p className="text-micro text-ink-faint">Application {r.application_id}</p>
    <p className="mt-0.5 text-xs text-ink-muted">{summaryText(r.before)} <span className="text-ink-faint">→</span> {summaryText(r.after)}</p>
    <p className="mt-1 text-micro text-ink-faint">Career and Memory: {r.career}{r.career === "shown" ? ` (${r.archive_records} archive ${r.archive_records === 1 ? "record" : "records"})` : ""}{r.world.length ? ` · Beliefs: ${r.world.map((w) => `${FIELD_LABEL[w.field]} ${w.before.toLowerCase()} → ${w.after.toLowerCase()}`).join(", ")}` : ""}</p>
  </li>)}</ul>;
}

function ProposalCard({ p }: { p: SafeProposal }) {
  return <GlassCard className="p-4">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <p className="text-sm font-medium text-ink">{ACTION_LABEL[p.action]}</p>
      <div className="flex flex-wrap gap-1.5">
        <StatusBadge label={p.proposed_by === "agent" ? "Proposed by LILITH" : "Proposed by you"} tone={p.proposed_by === "agent" ? "orchid" : "faint"} />
        {p.stale && <StatusBadge label="Out of date" tone="amber" />}
        <StatusBadge label={p.status === "PENDING" ? `Pending until ${shortDate(p.expires_at)}` : p.status.toLowerCase()} tone={p.status === "PENDING" ? "cyan" : "faint"} />
      </div>
    </div>
    <ul className="mt-2 space-y-0.5">{p.targets.map((t, i) => <li key={i} className="text-xs text-ink-muted">{targetText(t)}</li>)}</ul>
    {p.reason && <p className="mt-2 text-micro text-ink-faint">Reason: {p.reason}</p>}
    <Preview rows={p.preview} />
    <p className="mt-3 break-all font-mono text-micro text-ink-faint" title="The signer ceremony shows this digest; approve only if it matches.">Action digest {p.action_digest}</p>
  </GlassCard>;
}

/** Career → Corrections: pending proposals with their dry run, and the corrections in force (revocable). */
export function CorrectionsReview() {
  const [review, setReview] = useState<SafeReview | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);

  const load = useCallback(async () => {
    const out = await fetchCorrections();
    if (out.ok) { setReview(out.value); setError(null); } else setError(refusalText(out.error));
  }, []);

  useEffect(() => { void load(); }, [load]);

  async function revoke(correctionId: string) {
    const out = await proposeCorrection("revoke", [{ kind: "correction", ref: correctionId }]);
    setNote(out.ok ? "Revoke proposed. It takes effect when you approve it." : refusalText(out.error));
    if (out.ok) void load();
  }

  const pending = review?.proposals.filter((p) => p.status === "PENDING") ?? [];
  const inForce = review?.corrections.filter((c) => !c.revoked && c.action !== "revoke") ?? [];

  return <div className="space-y-5">
    <WorkspaceHeader {...CORRECTIONS_IDENTITY} unavailable={Boolean(error)} />
    <p className="text-xs text-ink-faint"><Link href="/career" className="text-orchid-bright underline-offset-2 hover:underline">Career</Link> · open an application to propose a correction.</p>
    {error && <p className="text-xs text-amber" role="status">{error}</p>}
    {review && !review.authority_available && <GlassCard className="p-4"><p className="text-xs text-ink-muted">Approval is not available yet: the owner signer for corrections has not been released. Proposals stay pending and change nothing.</p></GlassCard>}
    {note && <p className="text-xs text-ink-muted" role="status">{note}</p>}

    <section className="space-y-3">
      <SectionHeader title="Waiting for your approval" description="Each shows exactly what would change in every view before you approve it." />
      {review && !pending.length && <EmptyState icon={ClipboardCheck} title="Nothing to review" description="No correction is waiting for your approval." />}
      {pending.map((p) => <ProposalCard key={p.proposal_id} p={p} />)}
    </section>

    <section className="space-y-3">
      <SectionHeader title="In force" description="Approved corrections. Revoking one restores what it hid or relabelled." />
      {review && !inForce.length && <p className="text-xs text-ink-faint">No correction is in force.</p>}
      {inForce.map((c) => <GlassCard key={c.correction_id} className="flex flex-wrap items-center justify-between gap-3 p-4">
        <div><p className="text-sm text-ink">{ACTION_LABEL[c.action]}</p><p className="text-micro text-ink-faint">Approved {timeAgo(c.applied_at)} · revision {c.revision}</p></div>
        <button type="button" onClick={() => void revoke(c.correction_id)} className="inline-flex items-center gap-1.5 rounded-full border border-white/[0.07] px-3 py-1 text-xs text-ink-muted hover:border-white/15"><Undo2 className="h-3 w-3" />Propose revoke</button>
      </GlassCard>)}
    </section>
  </div>;
}
