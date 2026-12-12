"""CI2 remediation PR-3: conversational subject continuity and relevance (generic; no domain assumptions).

The router used to decide what a turn was about from the current message alone (an explicit "application N"), and
filled the gap with the Executive focus goal. A follow-up ("how confident are you about that?") therefore went to
whatever goal was in focus, and a plain question ("which company is the interview with?") never reached the World
Model. This module gives every lane one conversational subject:

- `EntityIndex` is built from the World Model beliefs the router may already read. An entity is (entity_type,
  entity_id). It is described only by what the beliefs say: words of its type and id, its predicate names, its
  current string values (owner corrections included, because the World Model returns current values), recorded
  historical values (labelled as history), and date values. Nothing here knows what a career, a trip or a garden is.
- `resolve()` turns one message plus the conversation's previous subject into a `Resolution`:
    explicit      "<type word> <id>" ("application 7", "trip lisbon-2031")
    name          a current value of exactly one entity is named ("... at Synthetic Org ...")
    history       only a historical value matches (resolved, flagged: the current value differs)
    date          a date in the message equals a date value of exactly one entity
    role          an attribute or type word picks exactly one entity ("the interview", "the herb bed")
    carried       an anaphor / follow-up cue ("it", "that", "the company", "how confident", "where did that
                  come from") with no new referent: the previous subject, if still fresh
    switched      an explicit topic change with no new referent: the subject is cleared
    ambiguous     several entities match equally: the lanes ask which one is meant instead of guessing
    none          nothing to resolve; nothing is carried into an unrelated message
- `SubjectStore` keeps the last subject per conversation (the gateway's session key, which separates platforms,
  chats and users), in process memory only, expiring after `MAX_TURNS` turns or `TTL_SECONDS`.
- `rank_beliefs()` replaces the key-order top-K: the subject's beliefs first (owner-asserted and corrected facts
  before interpretations), then other beliefs by overlap with the message; `render_subject_block()` renders the
  subject's facts first so a context budget cuts other entities before the subject.

The state holds entity references and labels only, never message text. Pure and fail-open.
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

MAX_TURNS = 8                      # a subject not referred to for this many turns is stale
TTL_SECONDS = 30 * 60
MAX_SESSIONS = 512
MAX_CANDIDATES = 4
SUBJECT_FACTS_MAX = 24             # facts of the subject always rendered (before anything else)

# ---- words --------------------------------------------------------------------------------------------------
_STOP = frozenset("""
a an the and or but if then than so of to in on at by for with from into onto about as is are was were be been being
am do does did doing have has had having i me my mine you your yours we us our they them their it its this that these
those there here what which who whom whose when where why how can could would should will shall may might must not no
yes ok okay please thanks thank hi hey hello just also any some all each every more most other such only own same too
very s t one two new now still yet again ever really know think tell say said like get got make made go going want
current currently up down out over under again further once
""".split())

_ANAPHOR_RE = re.compile(
    r"\b(it|its|it's|that|this|those|these|they|them|their|theirs|he|she|him|his|her|hers|there|"
    r"the same|same one|that one|this one|the one)\b", re.IGNORECASE)
_FOLLOWUP_RE = re.compile(
    r"\b(how (confident|sure|certain)|how do you know|where did|where does|what makes you|why do you think|"
    r"source|sources|provenance|evidence|history|changed|corrected|correct(ion)?|confirm(ed)?|verified|"
    r"what else|anything else|and (the|what|when|who|where)|what about)\b", re.IGNORECASE)
_SWITCH_RE = re.compile(
    r"\b(anyway|change of (subject|topic)|different (subject|topic|question)|something else|new (topic|subject)|"
    r"moving on|let'?s talk about|switch(ing)? (topics?|subjects?)|forget (that|it)|unrelated|on another note|"
    r"by the way|btw)\b", re.IGNORECASE)
_QUESTION_RE = re.compile(
    r"\?|^\s*(who|what|when|where|which|why|how|is|are|was|were|do|does|did|has|have|can|could|should|will|would)\b"
    # a request for stored information is a question too ("remind me ...", "tell me about ...", "catch me up")
    r"|\b(remind|tell|show|update|brief|catch)\s+me\b|^\s*(recap|summari[sz]e|give me)\b"
    r"|\bwhat'?s\s+(going on|happening|new|the latest|the status|up)\b",
    re.IGNORECASE)

_MONTHS = {m: i + 1 for i, m in enumerate(
    "january february march april may june july august september october november december".split())}
_MONTHS.update({k[:3]: v for k, v in list(_MONTHS.items())})
_MONTHS["sept"] = 9
_ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})")
_DAY_MONTH_RE = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?([A-Za-z]{3,9})\b")
_MONTH_DAY_RE = re.compile(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b")

LABEL_PREDICATES = ("name", "title", "label", "company", "organisation", "organization", "role", "subject", "topic")


def words(text: str) -> List[str]:
    return [w for w in re.findall(r"[a-z0-9]+", (text or "").lower())]


def content_words(text: str) -> List[str]:
    return [w for w in words(text) if len(w) >= 3 and w not in _STOP]


def _singular(w: str) -> str:
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


def message_dates(text: str) -> List[Tuple[Optional[int], int, int]]:
    """(year or None, month, day) for every date the message names."""
    out = []
    for y, m, d in _ISO_DATE_RE.findall(text or ""):
        out.append((int(y), int(m), int(d)))
    for d, mon in _DAY_MONTH_RE.findall(text or ""):
        m = _MONTHS.get(mon.lower())
        if m and 1 <= int(d) <= 31:
            out.append((None, m, int(d)))
    for mon, d in _MONTH_DAY_RE.findall(text or ""):
        m = _MONTHS.get(mon.lower())
        if m and 1 <= int(d) <= 31:
            out.append((None, m, int(d)))
    return out


def _value_date(v) -> Optional[Tuple[int, int, int]]:
    if isinstance(v, str):
        m = _ISO_DATE_RE.search(v)
        if m:
            return int(m.group(1)), int(m.group(2)), int(m.group(3))
    return None


def _short_str(v) -> Optional[str]:
    if isinstance(v, str) and 0 < len(v.strip()) <= 120 and not _ISO_DATE_RE.match(v.strip()):
        return v.strip()
    return None


# ---- index -------------------------------------------------------------------------------------------------
@dataclass
class Entity:
    entity_type: str
    entity_id: str
    beliefs: List[dict] = field(default_factory=list)
    type_words: set = field(default_factory=set)        # from the type and id
    predicate_words: set = field(default_factory=set)   # from predicate names
    values: Dict[str, str] = field(default_factory=dict)        # predicate -> current short string value
    history_values: List[str] = field(default_factory=list)     # earlier values the beliefs record
    state_words: Set[str] = field(default_factory=set)          # one-word state values ("interview", "planted")
    dates: List[Tuple[int, int, int]] = field(default_factory=list)

    @property
    def ref(self) -> str:
        return "%s:%s" % (self.entity_type, self.entity_id)

    def label(self) -> str:
        parts = [self.values[p] for p in LABEL_PREDICATES if p in self.values][:2]
        noun = self.entity_type.rsplit(".", 1)[-1].replace("_", " ")
        return "%s %s" % (noun, " / ".join(parts) if parts else self.entity_id)


class EntityIndex:
    def __init__(self, beliefs: Iterable[dict]):
        self.entities: Dict[str, Entity] = {}
        for b in beliefs or ():
            et, eid = b.get("entity_type"), b.get("entity_id")
            if not et or eid is None:
                continue
            if b.get("lifecycle_state") in ("RETRACTED", "QUARANTINED", "SUPERSEDED"):
                continue
            key = "%s:%s" % (et, eid)
            e = self.entities.get(key)
            if e is None:
                e = self.entities[key] = Entity(et, str(eid))
                e.type_words = {_singular(w) for w in words(et.replace(".", " ")) + words(str(eid).replace("-", " "))
                                if len(w) >= 3 and w not in _STOP}
            e.beliefs.append(b)
            pred = str(b.get("predicate") or "")
            e.predicate_words |= {_singular(w) for w in words(pred.replace("_", " ")) if len(w) >= 3}
            s = _short_str(b.get("value"))
            if s:
                e.values[pred] = s
                if not _namelike(s) and len(s) >= 4 and s.isalpha() and s.lower() not in _STOP:
                    e.state_words.add(_singular(s.lower()))
            d = _value_date(b.get("value"))
            if d:
                e.dates.append(d)
            for h in b.get("history") or []:
                hv = _short_str((h or {}).get("value"))
                if hv and hv not in e.history_values:
                    e.history_values.append(hv)
        # how many entities use each value word: a word many entities share does not single one out
        self.word_df: Dict[str, int] = {}
        for e in self.entities.values():
            for w in {w for v in list(e.values.values()) + e.history_values for w in content_words(v)}:
                self.word_df[w] = self.word_df.get(w, 0) + 1

    def get(self, ref: Optional[str]) -> Optional[Entity]:
        return self.entities.get(ref) if ref else None

    def __len__(self):
        return len(self.entities)


# ---- resolution --------------------------------------------------------------------------------------------
@dataclass
class Resolution:
    method: str                                   # explicit|name|history|date|role|carried|switched|ambiguous|none
    subject: Optional[str] = None                 # entity ref "type:id"
    entity_type: Optional[str] = None
    label: Optional[str] = None
    candidates: List[Tuple[str, str]] = field(default_factory=list)   # (ref, label) when ambiguous
    question: bool = False
    note: Optional[str] = None                    # e.g. "matched a historical value"

    @property
    def resolved(self) -> bool:
        return self.subject is not None

    @property
    def ambiguous(self) -> bool:
        return self.method == "ambiguous"


def _phrase_in(phrase: str, text_lower: str) -> bool:
    p = phrase.lower().strip()
    if len(p) < 3:
        return False
    return re.search(r"(?<![a-z0-9])" + re.escape(p) + r"(?![a-z0-9])", text_lower) is not None


def _explicit(index: EntityIndex, text: str) -> List[Entity]:
    """'<type word> <id>' or '#<id>' with an id the index holds."""
    low = text.lower()
    hits = []
    for e in index.entities.values():
        eid = re.escape(e.entity_id.lower())
        type_words = {w for w in words(e.entity_type.replace(".", " ")) if len(w) >= 3}
        type_words |= {w + "s" for w in type_words}
        for tw in type_words:
            if re.search(r"\b%s\s*(?:#|no\.?|number)?\s*%s(?![a-z0-9-])" % (re.escape(tw), eid), low):
                hits.append(e)
                break
        else:
            if not e.entity_id.isdigit() and len(e.entity_id) >= 4 and _phrase_in(e.entity_id.replace("-", " "),
                                                                                 low.replace("-", " ")):
                hits.append(e)
    return hits


def _namelike(v: str) -> bool:
    """A value that names something (a proper name or a multi-word phrase), not a state word like 'applied'."""
    return len(v) >= 3 and (" " in v.strip() or any(c.isupper() for c in v) or any(c.isdigit() for c in v))


def _name_hits(index: EntityIndex, text: str, history: bool) -> Dict[str, int]:
    low = text.lower()
    scores: Dict[str, int] = {}
    for ref, e in index.entities.items():
        vals = [v for v in (e.history_values if history else list(e.values.values())) if _namelike(v)]
        for v in vals:
            if _phrase_in(v, low):
                scores[ref] = max(scores.get(ref, 0), len(v))
            else:
                # a distinctive multi-word value named by its distinctive words ("Confirmed Employer")
                vw = [w for w in content_words(v) if not w.isdigit()]
                if len(vw) >= 2:
                    mw = set(content_words(text))
                    hit = [w for w in vw if w in mw]
                    distinctive = [w for w in vw if index.word_df.get(w, 0) == 1]
                    if distinctive and all(w in mw for w in distinctive) and len(hit) >= 2 \
                            and len(hit) >= len(vw) - 1:
                        scores[ref] = max(scores.get(ref, 0), sum(len(w) for w in hit))
                        continue
                # a name is usually said by its head word ("Halcyon" for "Halcyon Synthetic Systems"): the value's
                # first word, used by no other entity, long enough to be a name. A shared head ("Synthetic ...")
                # never singles an entity out, and a later word ("... Employer") is not a name on its own.
                head = vw[0] if vw else None
                if head and index.word_df.get(head, 0) == 1 and len(head) >= 4 and head not in _STOP \
                        and head in set(content_words(text)):
                    scores[ref] = max(scores.get(ref, 0), len(head))
    return scores


def _date_hits(index: EntityIndex, text: str) -> List[Entity]:
    md = message_dates(text)
    if not md:
        return []
    out = []
    for e in index.entities.values():
        for (y, m, d) in md:
            if any(dm == m and dd == d and (y is None or y == dy) for (dy, dm, dd) in e.dates):
                out.append(e)
                break
    return out


def _plural_reference(index: EntityIndex, text: str) -> bool:
    """A plural type or attribute word ("applications", "interviews") asks about a set, not about one subject."""
    vocab = set()
    for e in index.entities.values():
        vocab |= e.type_words | e.predicate_words
    return any(_singular(w) != w and _singular(w) in vocab for w in content_words(text))


def _role_hits(index: EntityIndex, text: str) -> Tuple[List[Entity], bool]:
    """Entities picked by attribute or type words. Returns (entities with the best score, any word matched)."""
    mw = {_singular(w) for w in content_words(text)}
    best, best_score = [], 0
    for e in index.entities.values():
        score = 2 * len(mw & e.type_words) + len(mw & (e.predicate_words | e.state_words))
        if score > best_score:
            best, best_score = [e], score
        elif score and score == best_score:
            best.append(e)
    return best, best_score > 0


def _type_hits(index: EntityIndex, text: str) -> List[Entity]:
    """Entities whose type or id words the message uses (not attribute names)."""
    mw = {_singular(w) for w in content_words(text)}
    best, top = [], 0
    for e in index.entities.values():
        n = len(mw & e.type_words)
        if n > top:
            best, top = [e], n
        elif n and n == top:
            best.append(e)
    return best


def _pick(found: Sequence[Entity], method: str, q: bool, note=None) -> Resolution:
    if len(found) == 1:
        e = found[0]
        return Resolution(method, e.ref, e.entity_type, e.label(), question=q, note=note)
    cands = [(e.ref, e.label()) for e in list(found)[:MAX_CANDIDATES]]
    return Resolution("ambiguous", candidates=cands, question=q, note=method)


def resolve(message: str, index: EntityIndex, previous: Optional[str] = None) -> Resolution:
    """One message + the conversation's previous subject (fresh, or None) -> Resolution. Never raises."""
    try:
        return _resolve(message or "", index, previous)
    except Exception:
        return Resolution("none")


def _resolve(text: str, index: EntityIndex, previous: Optional[str]) -> Resolution:
    q = bool(_QUESTION_RE.search(text))
    prev = index.get(previous)
    switching = bool(_SWITCH_RE.search(text))

    found = _explicit(index, text)
    if found:
        return _pick(found, "explicit", q)

    scores = _name_hits(index, text, history=False)
    if scores:
        top = max(scores.values())
        found = [index.entities[r] for r, s in scores.items() if s == top]
        if prev is not None and len(found) > 1 and prev in found:
            found = [prev]
        return _pick(found, "name", q)

    found = _date_hits(index, text)
    if found:
        if prev is not None and len(found) > 1 and prev in found:
            found = [prev]
        return _pick(found, "date", q)

    scores = _name_hits(index, text, history=True)
    if scores:
        top = max(scores.values())
        found = [index.entities[r] for r, s in scores.items() if s == top]
        return _pick(found, "history", q, note="matched a historical value; the current value differs")

    pronoun = bool(_ANAPHOR_RE.search(text))
    follow = pronoun or bool(_FOLLOWUP_RE.search(text))
    roles, role_word = _role_hits(index, text)
    if _plural_reference(index, text):
        roles, role_word = [], False                 # a set question: no single subject, nothing carried by it
    type_pick = _type_hits(index, text)

    if switching:
        if roles and len(roles) == 1 and role_word:
            return _pick(roles, "role", q)
        return Resolution("switched", question=q)

    # a pronoun keeps the subject unless a type word names another entity; an attribute of the current subject
    # ("the company", "the interview") keeps it; a follow-up cue keeps it unless an attribute points elsewhere
    if prev is not None:
        if pronoun and not (len(type_pick) == 1 and type_pick[0] is not prev):
            return Resolution("carried", prev.ref, prev.entity_type, prev.label(), question=q)
        if (follow or role_word) and (not roles or prev in roles or not role_word):
            if follow or prev in roles:
                return Resolution("carried", prev.ref, prev.entity_type, prev.label(), question=q)

    if role_word and roles:
        # a type or attribute word alone picks an entity only when it is the only one that has it
        type_or_attr_unique = len(roles) == 1
        if type_or_attr_unique:
            return _pick(roles, "role", q)
        if q and len(roles) <= MAX_CANDIDATES and _strong_role(text, roles):
            return _pick(roles, "role", q)
    return Resolution("none", question=q)


def _strong_role(text: str, roles: Sequence[Entity]) -> bool:
    """A definite reference ('the interview', 'the trip') to one of several: ambiguous, worth a question."""
    low = text.lower()
    for e in roles:
        for w in e.type_words | e.predicate_words | e.state_words:
            if re.search(r"\b(the|my|our|that|this)\s+%s" % re.escape(w), low):
                return True
    return False


# ---- per-conversation state -------------------------------------------------------------------------------
class SubjectStore:
    """Last subject per conversation key. Process memory only; bounded; expires by turns and time."""

    def __init__(self, max_turns=MAX_TURNS, ttl=TTL_SECONDS, clock=time.monotonic):
        self._d: Dict[str, dict] = {}
        self._lock = threading.Lock()
        self.max_turns, self.ttl, self.clock = max_turns, ttl, clock

    def previous(self, key: str) -> Optional[str]:
        with self._lock:
            s = self._d.get(key)
            if not s:
                return None
            if s["turns"] >= self.max_turns or self.clock() - s["at"] > self.ttl:
                self._d.pop(key, None)
                return None
            return s["ref"]

    def update(self, key: str, res: Resolution) -> None:
        with self._lock:
            s = self._d.get(key)
            if res.resolved:
                self._d[key] = {"ref": res.subject, "turns": 0, "at": self.clock()}
            elif res.method == "switched":
                self._d.pop(key, None)
            elif s:
                s["turns"] += 1                  # ambiguous or none: the subject ages, it is not replaced
            if len(self._d) > MAX_SESSIONS:
                oldest = sorted(self._d, key=lambda k: self._d[k]["at"])[: len(self._d) - MAX_SESSIONS]
                for k in oldest:
                    self._d.pop(k, None)

    def clear(self, key: Optional[str] = None) -> None:
        with self._lock:
            if key is None:
                self._d.clear()
            else:
                self._d.pop(key, None)


STORE = SubjectStore()


# ---- relevance ranking and rendering -----------------------------------------------------------------------
_EPISTEMIC_RANK = {"VERIFIED": 0, "USER_ASSERTED": 1, "OBSERVED": 2, "INFERRED": 3}


def _belief_relevance(b: dict, mwords: set) -> int:
    toks = {_singular(w) for w in content_words(" ".join([str(b.get("predicate") or "").replace("_", " "),
                                                          str(b.get("entity_type") or "").replace(".", " "),
                                                          str(b.get("value") if isinstance(b.get("value"), str)
                                                              else "")]))}
    return len(toks & mwords)


def rank_beliefs(beliefs: Sequence[dict], message: str, subject: Optional[str] = None) -> List[dict]:
    """Subject beliefs first (owner-asserted / verified before observed before interpreted, then predicate order of
    relevance to the message); other beliefs by overlap with the message, then entity grouping. Stable."""
    mwords = {_singular(w) for w in content_words(message)}
    subj, rest = [], []
    for i, b in enumerate(beliefs or ()):
        ref = "%s:%s" % (b.get("entity_type"), b.get("entity_id"))
        (subj if subject and ref == subject else rest).append((i, b))
    subj.sort(key=lambda ib: (-_belief_relevance(ib[1], mwords),
                              _EPISTEMIC_RANK.get(ib[1].get("epistemic_state"), 9), ib[0]))
    ent_score: Dict[str, int] = {}
    for i, b in rest:
        ref = "%s:%s" % (b.get("entity_type"), b.get("entity_id"))
        ent_score[ref] = ent_score.get(ref, 0) + _belief_relevance(b, mwords)
    rest.sort(key=lambda ib: (-ent_score["%s:%s" % (ib[1].get("entity_type"), ib[1].get("entity_id"))],
                              -_belief_relevance(ib[1], mwords), ib[0]))
    return [b for _, b in subj] + [b for _, b in rest]


def _fmt_value(v) -> str:
    s = v if isinstance(v, str) else repr(v) if not isinstance(v, (int, float, bool)) else str(v).lower()
    s = str(s)
    return s if len(s) <= 120 else s[:117] + "..."


_EPISTEMIC_WORDS = {
    "USER_ASSERTED": "stated or confirmed by the owner (not independently verified)",
    "VERIFIED": "verified against an external reference",
    "OBSERVED": "observed in a received record",
    "INFERRED": "interpreted from a received record",
}


def belief_line(b: dict) -> str:
    conf = b.get("confidence") or {}
    src = []
    for p in b.get("provenance") or []:
        sc = p.get("source_class") or p.get("sourceClass")
        if sc and sc not in src:
            src.append(sc)
    return "- {pred} = {val} [{epi}; lifecycle={life}; confidence={cv} ({tier}); sources={src}]".format(
        pred=b.get("predicate"), val=_fmt_value(b.get("value")),
        epi=_EPISTEMIC_WORDS.get(b.get("epistemic_state"), b.get("epistemic_state")),
        life=b.get("lifecycle_state"), cv=conf.get("value"), tier=conf.get("tier"),
        src=", ".join(src[:4]) or "none recorded")


def render_subject_block(res: Resolution, index: EntityIndex, message: str, others: Sequence[dict] = (),
                         others_max: int = 12) -> Tuple[str, List[dict], List[dict]]:
    """(text, subject beliefs shown, other beliefs shown). The subject's facts come first and are never cut for
    other entities; other beliefs fill what is left of `others_max`."""
    e = index.get(res.subject)
    lines = []
    shown_subject: List[dict] = []
    if e is not None:
        lines.append("CONVERSATIONAL SUBJECT: %s (%s; resolved by %s%s). References such as it, that, they or "
                     "an attribute name in the user's message mean this subject unless the user names another."
                     % (e.label(), e.entity_type, res.method, ("; " + res.note) if res.note else ""))
        shown_subject = rank_beliefs(e.beliefs, message, e.ref)[:SUBJECT_FACTS_MAX]
        lines.append("FACTS ABOUT THE SUBJECT (durable World Model; current values, owner corrections applied):")
        lines += [belief_line(b) for b in shown_subject]
        if e.history_values:
            lines.append("- earlier recorded values (history, superseded by the current values above): "
                         + "; ".join(_fmt_value(v) for v in e.history_values[:6]))
    other = [b for b in rank_beliefs(others, message, None)
             if e is None or "%s:%s" % (b.get("entity_type"), b.get("entity_id")) != e.ref][: max(0, others_max)]
    if other:
        lines.append("OTHER WORLD MODEL BELIEFS (ranked by relevance; not the subject):")
        lines += ["- %s:%s · %s" % (b.get("entity_type"), b.get("entity_id"), belief_line(b)[2:]) for b in other]
    return "\n".join(lines), shown_subject, other


def clarification(res: Resolution) -> str:
    labels = [lbl for _, lbl in res.candidates]
    if len(labels) == 2:
        options = "%s, or %s" % (labels[0], labels[1])
    else:
        options = ", ".join(labels[:-1]) + (", or " + labels[-1] if labels else "")
    return "I want to be sure I answer about the right one. Do you mean %s?" % options


def is_question(message: str) -> bool:
    return bool(_QUESTION_RE.search(message or ""))
