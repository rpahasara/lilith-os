"""CI2 remediation PR-2: per-turn grounding telemetry. Observability only; it changes no routing, prompt or reply.

One `GroundingTrace` per turn (a context variable reset by `begin()`, which `route_turn` calls). The lanes and the
World-Model reads note what they did; `log_turn_end` puts `summary()` on the turn's existing `lane: "turn"` record in
decisions.log (same file, rotation and access as today).

What a record says
- subject: the conversational subject the turn resolved to, the method (explicit reference, carried from the previous
  turn, none ...) and its kind. Until PR-3 the only method is the explicit application number, or none.
- route: each lane decision of the turn in order (lane, outcome, reason) and every fallback with its reason.
- world reads: the scope of each World-Model read (one entity / one entity type / everything), the correction
  revision it reported, and how many beliefs came back.
- context: for each context section the router itself put into the prompt: included or excluded, why, its size, and
  whether it was truncated. Beliefs: how many were available, how many were shown, the ordering rule, and a pseudonym,
  entity type, predicate and epistemic state for each shown belief.
- executive: whether Executive (goal focus) context was selected for the turn and why.
- `model_use: "not_observed"`: the record states what was put into the context. It never claims what the model used.

What a record never holds (privacy boundary, F9-A D-2 and the gateway's private application number)
- no message text, prompt text, belief value, memory text, goal title, draft body or credential;
- no raw entity id: a belief or subject is named by a keyed pseudonym `b.`/`s.` + 16 hex of HMAC-SHA256 under a local
  key (`telemetry.key`, 32 random bytes, mode 0600, next to decisions.log). The owner can resolve a pseudonym on the
  host with that key (`resolve()`); anyone holding only the log cannot. An unkeyed hash is NOT used: belief keys and
  short values are low-entropy (an application number, a stage name), so a plain digest could be reversed by trying
  every candidate. Without a usable key the pseudonyms are omitted (`pseudonyms: "unavailable"`), never replaced by a
  weaker digest.
- context integrity: `context_mac` is the same keyed HMAC over the exact text the router added, so two turns can be
  compared for identical grounding without storing it. Same key rule.

Every function here is fail-open: a telemetry error never reaches a turn.
"""

from __future__ import annotations

import contextvars
import hashlib
import hmac
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

SCHEMA = 1
KEY_FILE = "telemetry.key"
MAX_EVENTS = 24                    # bounded per turn
MAX_BELIEFS = 32
MAX_SECTIONS = 16

_TRACE: contextvars.ContextVar = contextvars.ContextVar("lilith_grounding_trace", default=None)
_KEY_CACHE: Dict[str, Optional[bytes]] = {}


# ---- key and pseudonyms ------------------------------------------------------------------------------------------
def _key_path() -> Optional[Path]:
    try:
        from . import config as _config
        return _config.load().resolved_log_path().with_name(KEY_FILE)
    except Exception:
        return None


def _load_key(path: Optional[Path] = None) -> Optional[bytes]:
    """The local pseudonym key; created once (0600, exclusive create) when missing. None when it cannot be used."""
    path = path or _key_path()
    if path is None:
        return None
    cached = _KEY_CACHE.get(str(path))
    if cached is not None:
        return cached
    try:
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                data = path.read_bytes()
            else:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(os.urandom(32))
                data = path.read_bytes()
        if len(data) != 32:
            return None
        _KEY_CACHE[str(path)] = data
        return data
    except Exception:
        logger.debug("grounding_trace: key unavailable", exc_info=True)
        return None


def _mac(key: Optional[bytes], prefix: str, text: str) -> Optional[str]:
    if key is None:
        return None
    return prefix + hmac.new(key, text.encode("utf-8"), hashlib.sha256).hexdigest()[:16]


def pseudonym(belief_key: str, key: Optional[bytes] = None) -> Optional[str]:
    return _mac(key if key is not None else _load_key(), "b.", "belief:" + str(belief_key))


def subject_pseudonym(subject_ref: str, key: Optional[bytes] = None) -> Optional[str]:
    return _mac(key if key is not None else _load_key(), "s.", "subject:" + str(subject_ref))


def resolve(pseudonyms, candidates, key: Optional[bytes] = None) -> Dict[str, str]:
    """Owner diagnostics on the host: map pseudonyms back to the belief keys / subject refs among `candidates`."""
    key = key if key is not None else _load_key()
    wanted = set(pseudonyms or ())
    out = {}
    for c in candidates or ():
        for p in (pseudonym(c, key), subject_pseudonym(c, key)):
            if p in wanted:
                out[p] = c
    return out


# ---- the per-turn trace -----------------------------------------------------------------------------------------
def begin() -> None:
    _TRACE.set({"subject": None, "route": [], "fallbacks": [], "world_reads": [], "beliefs": None,
                "sections": [], "executive": None, "truncated": False})


def _cur() -> Optional[dict]:
    return _TRACE.get()


def _bounded(items: list, limit: int) -> bool:
    return len(items) < limit


def note_subject(ref: Optional[str], kind: Optional[str], method: str, **extra: Any) -> None:
    """The resolved conversational subject. `ref` is the internal reference (never logged: pseudonymised)."""
    try:
        t = _cur()
        if t is None:
            return
        rec = {"kind": kind, "method": method,
               "ref": subject_pseudonym(ref) if ref is not None else None}
        rec.update({k: v for k, v in extra.items() if isinstance(v, (str, int, float, bool)) or v is None})
        t["subject"] = rec
    except Exception:
        logger.debug("grounding_trace: note_subject failed", exc_info=True)


def note_route(lane: str, outcome: str, reason: Optional[str] = None) -> None:
    try:
        t = _cur()
        if t is not None and _bounded(t["route"], MAX_EVENTS):
            t["route"].append({"lane": lane, "outcome": outcome, "reason": reason})
    except Exception:
        logger.debug("grounding_trace: note_route failed", exc_info=True)


def note_fallback(lane: str, reason: str) -> None:
    try:
        t = _cur()
        if t is not None and _bounded(t["fallbacks"], MAX_EVENTS):
            t["fallbacks"].append({"lane": lane, "reason": reason})
    except Exception:
        logger.debug("grounding_trace: note_fallback failed", exc_info=True)


def note_world_read(scope: str, world: Optional[dict]) -> None:
    """One World-Model read: scope is entity | entity_type | all; never the id itself."""
    try:
        t = _cur()
        if t is None or not _bounded(t["world_reads"], MAX_EVENTS):
            return
        meta = (world or {}).get("meta") or {}
        t["world_reads"].append({
            "scope": scope, "ok": world is not None,
            "beliefs": len((world or {}).get("beliefs") or []) if world is not None else 0,
            "correction_revision": meta.get("correction_revision"),
        })
    except Exception:
        logger.debug("grounding_trace: note_world_read failed", exc_info=True)


def note_beliefs(shown: List[dict], available: int, ordering: str, focus: Optional[str] = None,
                 lane: Optional[str] = None) -> None:
    """The beliefs the router put into the context, in order. `focus` is how the set was narrowed."""
    try:
        t = _cur()
        if t is None:
            return
        key = _load_key()
        rows = []
        for b in list(shown or [])[:MAX_BELIEFS]:
            rows.append({
                "ref": pseudonym(b.get("key") or "%s:%s:%s" % (b.get("entity_type"), b.get("entity_id"),
                                                               b.get("predicate")), key) if key else None,
                "entity_type": b.get("entity_type") or _entity_type_of(b.get("key")),
                "predicate": b.get("predicate"),
                "epistemic": b.get("epistemic_state") or b.get("epistemic"),
                "lifecycle": b.get("lifecycle_state") or b.get("lifecycle"),
            })
        t["beliefs"] = {"lane": lane, "available": int(available or 0), "shown": len(shown or []),
                        "ordering": ordering, "focus": focus, "items": rows,
                        "pseudonyms": "hmac" if key else "unavailable"}
    except Exception:
        logger.debug("grounding_trace: note_beliefs failed", exc_info=True)


def _entity_type_of(belief_key) -> Optional[str]:
    if isinstance(belief_key, str) and ":" in belief_key:
        return belief_key.split(":", 1)[0]
    return None


def note_section(name: str, included: bool, reason: Optional[str] = None, chars: int = 0,
                 truncated: bool = False) -> None:
    """A context section the router added (or deliberately left out). Sizes only."""
    try:
        t = _cur()
        if t is not None and _bounded(t["sections"], MAX_SECTIONS):
            t["sections"].append({"name": name, "included": bool(included), "reason": reason,
                                  "chars": int(chars or 0), "truncated": bool(truncated)})
            if truncated:
                t["truncated"] = True
    except Exception:
        logger.debug("grounding_trace: note_section failed", exc_info=True)


def note_context_text(text: Optional[str]) -> None:
    """Keyed MAC of the exact text the router added to the prompt (never the text)."""
    try:
        t = _cur()
        if t is not None and isinstance(text, str):
            t["context_mac"] = _mac(_load_key(), "c.", text)
            t["context_chars"] = len(text)
    except Exception:
        logger.debug("grounding_trace: note_context_text failed", exc_info=True)


def note_executive(selected: bool, why: Optional[str], in_context: bool = False,
                   source: Optional[str] = None) -> None:
    """Whether Executive (goal focus) context drove the selection (`selected`) or only rode along (`in_context`)."""
    try:
        t = _cur()
        if t is not None:
            t["executive"] = {"selected": bool(selected), "why": why, "in_context": bool(in_context),
                              "source": source}
    except Exception:
        logger.debug("grounding_trace: note_executive failed", exc_info=True)


def note_sources(categories) -> None:
    """Context source categories of the reply path: world_model, goals, tasks_drafts, personal_profile,
    personal_memory, recent_turns, persona, agent_default (the full agent's own prompt, not observed here) ..."""
    try:
        t = _cur()
        if t is not None:
            t["sources"] = sorted({str(c) for c in categories or ()})
    except Exception:
        logger.debug("grounding_trace: note_sources failed", exc_info=True)


def summary() -> Optional[dict]:
    """The record for the turn's `lane: "turn"` line. None when no trace was started."""
    t = _cur()
    if t is None:
        return None
    try:
        out = {"schema": SCHEMA, "model_use": "not_observed"}
        for k in ("subject", "route", "fallbacks", "world_reads", "beliefs", "sections", "executive", "sources",
                  "context_mac", "context_chars", "truncated"):
            v = t.get(k)
            if v not in (None, [], {}):
                out[k] = v
        return out
    except Exception:
        return None
