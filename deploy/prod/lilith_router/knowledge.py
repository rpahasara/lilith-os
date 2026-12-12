"""CI2 remediation PR-4: provenance-aware conversational knowledge (generic; read-only; no new authority).

Questions about how LILITH knows something (confidence, source, history, corrections, verification) used to go to
the tool-less reasoning lane or the lean social route, which see no history and no sources. Given a resolved
conversational subject (PR-3), such a question now gets a grounded knowledge context with every source kept apart:

  1. CANONICAL KNOWLEDGE   the World Model's current values, each labelled by how it is known:
                           OWNER ASSERTION (stated or confirmed by the owner; never called verified),
                           VERIFIED (checked against an external reference), OBSERVATION (seen in a received record),
                           INTERPRETATION (a classifier's reading of a received record)
  2. HISTORY               earlier recorded values and state changes, oldest first; superseded values stay on record;
                           what the owner hid is counted, never shown or reconstructed
  3. PERSONAL NOTES        the owner's profile notes in the agent's own context are notes, not canonical knowledge
  4. EXTERNAL RESEARCH     may inform an answer when attributed; it never changes canonical knowledge, and recording
                           it goes only through the existing owner-reviewed proposal path (nothing is saved here)

Relationships between entities are canonical only when the World Model holds them. This module renders text; it
reads nothing and writes nothing itself.
"""

from __future__ import annotations

import re
from typing import Dict, Iterable, List, Optional, Sequence

KINDS = ("confidence", "source", "history", "correction", "verification", "external")

_PATTERNS = {
    "confidence": r"how (confident|sure|certain)|are you (sure|certain|confident)|confidence|how (reliable|accurate)",
    "source": r"where (did|does|do) .{0,40}(come from|learn|hear|get|find)|how do you know|what('?s| is) (the|your) source|"
              r"\bsources?\b|provenance|evidence|who (said|told)|based on\b|what makes you (say|think)|why do you think",
    "history": r"\bhistory\b|\b(was|is|has|were|are|have) (it|that|this|they|he|she) always\b|always been|(has|did|was|have) .{0,30}(chang|correct|updat|revis)|used to|originally|previously|"
               r"before (that|this)|\bbefore\s*\??\s*$|\bdown as\b|\b(previous|prior|old|earlier) (value|version|status|stage|name|entry)\b|earlier|what did .{0,30}(message|email|mail|letter) say",
    "correction": r"correct(ed|ion)?\b|confirm(ed|ation)?\b|did i (say|confirm|tell|correct)|who confirmed",
    "verification": r"\bverif(y|ied|ication)\b|is (that|it|this)( \w+){0,2} (true|real|accurate|right|correct)\b|fact[- ]check",
    "external": r"look (it|that|this) up|search (for|online|the web)|\bonline\b|\bwebsite\b|\bnews\b|research",
}
_COMPILED = {k: re.compile(v, re.IGNORECASE) for k, v in _PATTERNS.items()}


def knowledge_intent(message: str) -> List[str]:
    """The provenance kinds a message asks about, in KINDS order; empty when it asks about none. Research wording
    ("online", "news") only qualifies a provenance question; on its own it is not one."""
    text = message or ""
    kinds = [k for k in KINDS if _COMPILED[k].search(text)]
    return kinds if any(k != "external" for k in kinds) else []


_CATEGORY = {
    "USER_ASSERTED": ("OWNER ASSERTION", "stated or confirmed by the owner; not independently verified"),
    "VERIFIED": ("VERIFIED", "checked against an external reference"),
    "OBSERVED": ("OBSERVATION", "seen in a received record"),
    "INFERRED": ("INTERPRETATION", "a classifier's reading of a received record"),
}


def category(epistemic: Optional[str]) -> str:
    return _CATEGORY.get(epistemic or "", (epistemic or "UNKNOWN", ""))[0]


def _val(v) -> str:
    s = v if isinstance(v, str) else (str(v).lower() if isinstance(v, bool) else str(v))
    return s if len(s) <= 120 else s[:117] + "..."


def _sources(b: dict) -> str:
    out = []
    for p in b.get("provenance") or []:
        sc = p.get("source_class")
        if sc and sc not in out:
            out.append(sc)
    return ", ".join(out[:4]) or "none recorded"


def canonical_line(b: dict) -> str:
    cat, gloss = _CATEGORY.get(b.get("epistemic_state") or "", (b.get("epistemic_state"), ""))
    conf = b.get("confidence") or {}
    corr = b.get("owner_correction") or {}
    extra = ("; owner correction: %s" % corr.get("state").lower()) if corr.get("state") else ""
    return "- {p} = {v} - {cat}: {gloss}. World-Model confidence {cv} ({tier}); sources: {src}{extra}".format(
        p=b.get("predicate"), v=_val(b.get("value")), cat=cat, gloss=gloss, cv=conf.get("value"),
        tier=conf.get("tier"), src=_sources(b), extra=extra)


def history_lines(b: dict, history: Optional[dict]) -> List[str]:
    if not history:
        return []
    pred = b.get("predicate")
    if history.get("withheld") and not history.get("values") and isinstance(history.get("withheld"), str):
        return ["- %s: earlier records withheld by the owner (%s); do not reconstruct them"
                % (pred, history["withheld"].replace("_", " "))]
    steps, seen = [], set()
    for v in history.get("values") or []:
        mark = (_val(v.get("value")), v.get("epistemic_state"), v.get("current"))
        if mark in seen:
            continue
        seen.add(mark)
        steps.append("\"%s\" (%s via %s%s%s)" % (
            _val(v.get("value")), category(v.get("epistemic_state")), v.get("source_class"),
            (", " + str(v.get("observed_at") or v.get("recorded_at"))[:10]) if (v.get("observed_at") or
                                                                                 v.get("recorded_at")) else "",
            ", current" if v.get("current") else ""))
    lines = ["- %s: %s" % (pred, " -> ".join(steps))] if steps else []
    owner_steps = [t for t in history.get("trace") or [] if str(t.get("reason") or "").startswith("owner_")]
    if owner_steps:
        t = owner_steps[-1]
        lines.append("  last owner action on %s: %s (%s -> %s)" % (pred, str(t.get("reason")).split(":", 1)[0]
                                                               .replace("_", " "), t.get("prev_epistemic"),
                                                               t.get("new_epistemic")))
    if isinstance(history.get("withheld"), int) and history["withheld"]:
        lines.append("  %d earlier record(s) for %s were hidden by the owner; do not reconstruct them"
                     % (history["withheld"], pred))
    return lines


RULES = (
    "RULES FOR THIS ANSWER:",
    "- Keep the four kinds of knowledge apart and say which one an answer rests on.",
    "- Owner-confirmed information takes precedence over older interpretations; mention an earlier value as history "
    "when it helps, never as the current fact.",
    "- Never call an owner assertion verified. Only VERIFIED items were checked against an external reference.",
    "- Confidence figures are the World Model's confidence in its record, not certainty about the world.",
    "- Relationships between people, organisations or other entities are canonical knowledge only when listed in "
    "section 1. Anything else is research or inference: attribute it and do not state it as known.",
    "- Do not write, save, admit or correct anything for this answer. If research seems worth keeping, offer to "
    "file it as a proposal for the owner to review; never say it was saved.",
)


def render(label: str, entity_type: str, method: str, kinds: Sequence[str], beliefs: Sequence[dict],
           histories: Dict[str, Optional[dict]]) -> str:
    """The knowledge context. `beliefs` are the subject's current beliefs (wire format), ranked; `histories` maps a
    belief key to its /os/world/{key}?history=1 history (absent when it was not read)."""
    lines = ["KNOWLEDGE QUESTION about %s (%s; resolved by %s). The user asks about: %s. Answer from the sections "
             "below and keep them distinct." % (label, entity_type, method, ", ".join(kinds) or "what is known")]
    lines.append("1. CANONICAL KNOWLEDGE - current World-Model values (owner corrections applied):")
    lines += [canonical_line(b) for b in beliefs] or ["- (no beliefs are recorded for this subject)"]
    hist = [line for b in beliefs for line in history_lines(b, histories.get(b.get("key")))]
    lines.append("2. HISTORY - how these values came about (oldest first; superseded values stay on record):")
    lines += hist or ["- no earlier values were read for this subject"]
    lines.append("3. PERSONAL NOTES - the owner's profile notes elsewhere in your context are personal notes, not "
                 "canonical knowledge. Where they disagree with section 1, say so; section 1 holds what the owner "
                 "confirmed.")
    lines.append("4. EXTERNAL RESEARCH - you may search if it helps. Attribute what you find to its source, keep it "
                 "apart from sections 1-2, and never present it as something already known or owner-confirmed. It "
                 "does not change canonical knowledge.")
    lines += list(RULES)
    return "\n".join(lines)


def history_targets(beliefs: Sequence[dict], message: str, limit: int = 4) -> List[str]:
    """Which belief keys get a history read: owner-corrected or owner-asserted beliefs first (they are where history
    matters), then those the message names, then the rest in rank order."""
    msg = (message or "").lower()
    def score(b):
        named = any(w in msg for w in str(b.get("predicate") or "").replace("_", " ").split() if len(w) >= 3)
        owned = b.get("epistemic_state") == "USER_ASSERTED" or bool(b.get("owner_correction"))
        return (0 if owned else 1, 0 if named else 1)
    ordered = sorted(enumerate(beliefs), key=lambda ib: (score(ib[1]), ib[0]))
    return [b.get("key") for _, b in ordered if b.get("key")][: max(0, limit)]
