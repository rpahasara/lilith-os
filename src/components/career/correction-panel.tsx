"use client";

import { useState } from "react";
import Link from "next/link";
import { Ban, MailX, ShieldCheck, TriangleAlert } from "lucide-react";
import { ContextAction, StatusBadge } from "@/components/ui/workspace";
import { KNOWLEDGE_LABEL, STAGE_META, type ActivityEvent, type Application, type CorrectableField } from "@/lib/career/types";
import { proposeCorrection, refusalText, type CorrectionAction, type ProposalTarget } from "@/lib/corrections/client";
import { timeAgo } from "@/lib/utils";

const FIELDS: { key: CorrectableField; label: string }[] = [
  { key: "stage", label: "Stage" },
  { key: "role", label: "Role" },
  { key: "company", label: "Company" },
];

/**
 * What LILITH knows about one application, and the owner's way to correct it (ADR-0017).
 *
 * Received emails are evidence; the stage, role and company are the classifier's interpretation of them; a field the
 * owner confirmed says so. Every button here only PROPOSES: nothing changes until the owner approves the proposal
 * with the signer ceremony, listed under Career → Corrections.
 */
export function CorrectionPanel({ application, events, canCorrect }: { application: Application; events: ActivityEvent[]; canCorrect: boolean }) {
  const [state, setState] = useState<{ busy: boolean; note: string | null; proposed: boolean }>({ busy: false, note: null, proposed: false });
  const knowledge = application.knowledge;
  const messages = events.filter((e) => e.correctable && (e.applicationId ?? application.id) === application.id);

  async function propose(action: CorrectionAction, target: ProposalTarget, what: string) {
    setState({ busy: true, note: null, proposed: false });
    const out = await proposeCorrection(action, [target]);
    setState(out.ok
      ? { busy: false, note: `Proposed: ${what}. Nothing changes until you approve it.`, proposed: true }
      : { busy: false, note: refusalText(out.error), proposed: false });
  }

  const value = (f: CorrectableField) => f === "stage" ? STAGE_META[application.stage]?.label ?? application.stage : f === "role" ? application.role : application.company;
  const disabled = !canCorrect || state.busy;

  return <>
    <section><p className="eyebrow">What LILITH knows</p><div className="mt-2 space-y-1.5 rounded-2xl bg-white/[0.025] p-3">
      {FIELDS.map(({ key, label }) => { const l = knowledge?.labels[key]; const meta = l ? KNOWLEDGE_LABEL[l] : null; return <div key={key} className="flex items-center justify-between gap-3"><div className="min-w-0"><p className="font-mono text-micro uppercase tracking-wider text-ink-faint">{label}</p><p className="truncate text-xs text-ink-muted">{value(key)}</p></div>{meta && <span title={meta.detail}><StatusBadge label={meta.label} tone={meta.tone} /></span>}</div>; })}
      <p className="pt-1 text-micro leading-relaxed text-ink-faint">Emails are received evidence. Interpreted fields are the classifier&apos;s reading of them and may be wrong.{knowledge?.hiddenMessages ? ` ${knowledge.hiddenMessages} ${knowledge.hiddenMessages === 1 ? "email is" : "emails are"} hidden by your corrections.` : ""}</p>
    </div></section>
    <section><p className="eyebrow">Correct this record</p><div className="mt-2 grid gap-2">
      <ContextAction icon={ShieldCheck} title="This is a real application" description="Confirm it as yours." disabled={disabled} onClick={() => propose("confirm", { kind: "application", ref: application.id }, "confirm this application")} />
      <ContextAction icon={TriangleAlert} title="Something here is wrong" description="Dispute it: LILITH shows it as disputed until you resolve it." disabled={disabled} onClick={() => propose("dispute", { kind: "application", ref: application.id }, "dispute this application")} />
      <ContextAction icon={Ban} title="Not mine, or a test" description="Retract it: hidden everywhere and treated as unknown. Nothing is deleted." disabled={disabled} onClick={() => propose("retract", { kind: "application", ref: application.id }, "retract this application")} />
      {messages.length > 0 && <div className="rounded-2xl border border-white/[0.07] bg-white/[0.02] p-3"><p className="text-xs font-medium text-ink">One email was a test?</p><ul className="mt-2 space-y-1.5">{messages.map((m) => <li key={m.id} className="flex items-center justify-between gap-3"><p className="min-w-0 truncate text-micro text-ink-faint">{m.text || "Received email"} · {timeAgo(m.time)}</p><button type="button" disabled={disabled} onClick={() => propose("quarantine", { kind: "message", ref: `activity:${m.id}` }, "mark one email as a test")} className="inline-flex shrink-0 items-center gap-1 rounded-full border border-white/[0.07] px-2 py-0.5 text-micro text-ink-muted hover:border-white/15 disabled:cursor-not-allowed disabled:opacity-45"><MailX className="h-3 w-3" />Test email</button></li>)}</ul></div>}
    </div>
    {!canCorrect && <p className="mt-2 text-micro text-ink-faint">Corrections need the live career store.</p>}
    {state.note && <p className="mt-2 text-micro text-ink-muted" role="status">{state.note}{state.proposed && <> <Link href="/career/corrections" className="text-orchid-bright underline-offset-2 hover:underline">Review it</Link></>}</p>}
    </section>
  </>;
}
