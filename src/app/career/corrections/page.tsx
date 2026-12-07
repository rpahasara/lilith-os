"use client";

import { CorrectionsReview } from "@/components/career/corrections-review";

/** Career → Corrections: the owner's review of proposed and applied career corrections (ADR-0017). */
export default function CorrectionsPage() {
  return (
    <div className="workspace-page scroll-area h-full space-y-5 overflow-y-auto pr-1">
      <CorrectionsReview />
    </div>
  );
}
