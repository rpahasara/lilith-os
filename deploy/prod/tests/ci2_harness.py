"""CI2 remediation: a synthetic, offline harness for whole router turns (TEST_ONLY; no network, no real data).

The router mirror (deploy/prod/lilith_router) is loaded from a temp copy. Every Core API read goes through the real
governed path in world_context (read allowlist, per-call budget, loopback origin); only the HTTP opener at the very
bottom is replaced by `FakeCore`, which serves a synthetic World Model, goals, tasks and drafts and records every
request, so a test can assert that nothing was written and that only allowed paths were read.

The fixture deliberately contains several entities of several kinds, conflicting history, an owner correction, an
unrelated Executive focus goal, and non-career knowledge. No production identifier, name, date or question is used.
"""
from __future__ import annotations

import copy
import io
import json
import os
import shutil
import sys
import tempfile
import types
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_owner_memory import OWNER, load_router, src  # noqa: E402

SETTINGS = {"schemaVersion": 1, "enabled": True, "ownerTelegramUserIds": [OWNER]}


def belief(entity_type, entity_id, predicate, value, epistemic="INFERRED", lifecycle="ACTIVE", sources=None,
           confidence=0.7, tier="medium", history=None, revision=None):
    b = {"key": "%s:%s:%s" % (entity_type, entity_id, predicate), "entity_type": entity_type,
         "entity_id": str(entity_id), "predicate": predicate, "value": value,
         "lifecycle_state": lifecycle, "epistemic_state": epistemic,
         "confidence": {"value": confidence, "tier": tier, "basis": "synthetic"},
         "provenance": sources or [{"source_class": "MODEL_CLASSIFICATION", "source_id": "msg.synthetic"}]}
    if history is not None:
        b["history"] = history
    if revision is not None:
        b["correction_revision"] = revision
        # the real wire's marker of an owner-corrected belief (GET /os/world beliefs carry it)
        b["owner_correction"] = {"state": "CONFIRMED", "scope": "field", "correction_id": "wco.synthetic%d" % revision}
    return b


def default_world():
    """Synthetic beliefs. Application 7 is the subject most tests talk about; it sorts AFTER the noise applications
    (key order), and has an owner-confirmed company that differs from what the messages said."""
    beliefs = []
    # noise applications that sort first in key order (the old TOPK cut them in, and the subject out)
    for n, org in ((2, "Synthetic Noise Org Two"), (3, "Synthetic Noise Org Three"), (4, "Synthetic Noise Org Four")):
        beliefs += [belief("career.application", n, "company", org),
                    belief("career.application", n, "role", "TEST_ONLY Role %d" % n),
                    belief("career.application", n, "status", "applied"),
                    belief("career.application", n, "last_activity", "2031-01-0%dT10:00:00Z" % n, "OBSERVED")]
    beliefs += [
        belief("career.application", 7, "company", "Synthetic Confirmed Employer", "USER_ASSERTED",
               sources=[{"source_class": "OWNER_CONFIRMATION", "source_id": "wco.synthetic7"},
                        {"source_class": "MODEL_CLASSIFICATION", "source_id": "msg.synthetic7"}],
               confidence=0.95, tier="high", revision=2,
               history=[{"value": "Synthetic Message Sender Org", "epistemic_state": "INFERRED",
                         "source_class": "MODEL_CLASSIFICATION"},
                        {"value": "Synthetic Message Sender Org", "epistemic_state": "OBSERVED",
                         "source_class": "LIVE_CONNECTOR"}]),
        belief("career.application", 7, "role", "TEST_ONLY Platform Engineer"),
        belief("career.application", 7, "status", "interview"),
        belief("career.application", 7, "interview_at", "2031-03-14T09:30:00Z", "OBSERVED"),
        belief("career.application", 7, "genuine", True, "USER_ASSERTED",
               sources=[{"source_class": "OWNER_CONFIRMATION", "source_id": "wco.synthetic7b"}], revision=2),
        belief("career.application", 9, "company", "Synthetic Other Employer"),
        belief("career.application", 9, "role", "TEST_ONLY Data Analyst"),
        belief("career.application", 9, "status", "offer"),
        # non-career knowledge
        belief("project.garden", "herb-bed", "status", "planted", "USER_ASSERTED",
               sources=[{"source_class": "OWNER_STATEMENT", "source_id": "turn.synthetic"}]),
        belief("project.garden", "herb-bed", "next_step", "water twice a week"),
        belief("travel.trip", "lisbon-2031", "departure", "2031-05-02", "OBSERVED"),
        belief("travel.trip", "lisbon-2031", "hotel", "Synthetic Harbour Hotel"),
    ]
    return {"beliefs": beliefs, "meta": {"conflicted": 0, "stale": 0, "last_reconciled_at": "2031-03-01T00:00:00Z",
                                         "correction_revision": 2}}


def default_goals():
    """An Executive focus goal about an UNRELATED application (2), plus one on application 9."""
    return {
        "goals": [
            {"goalId": "g.synthetic-focus", "title": "Prepare a follow-up for application 2", "lifecycleState": "NEXT",
             "type": "career.followup", "priority": 80, "target": {"type": "career.application", "id": "2"},
             "updatedAt": "2031-03-10T00:00:00Z"},
            {"goalId": "g.synthetic-other", "title": "Decide on the offer", "lifecycleState": "ACTIVE",
             "type": "career.decision", "priority": 40, "target": {"type": "career.application", "id": "9"},
             "updatedAt": "2031-03-01T00:00:00Z"},
        ]}


def default_focus():
    return {"focus": {"goalId": "g.synthetic-focus", "title": "Prepare a follow-up for application 2"},
            "arbitration": {"ruleFired": "priority"}}


class _Resp:
    def __init__(self, data, code=200):
        self._raw = json.dumps(data).encode("utf-8")
        self._code = code
        self.headers = {"content-type": "application/json"}

    def getcode(self):
        return self._code

    def read(self, n=-1):
        return self._raw if n < 0 else self._raw[:n]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeCore:
    """The loopback Core API, synthetic. Records (method, path) of every request."""

    def __init__(self, world=None, goals=None, focus=None, tasks=None, drafts=None):
        self.world = world if world is not None else default_world()
        self.goals = goals if goals is not None else default_goals()
        self.focus = focus if focus is not None else default_focus()
        self.tasks = tasks if tasks is not None else {"tasks": []}
        self.drafts = drafts if drafts is not None else {"drafts": []}
        self.requests = []

    def open(self, req, timeout=None):
        url = urllib.parse.urlsplit(req.full_url)
        path = url.path + (("?" + url.query) if url.query else "")
        self.requests.append((req.get_method(), path))
        if req.get_method() != "GET":
            raise AssertionError("FakeCore: write attempted: %s %s" % (req.get_method(), path))
        return _Resp(self.answer(url.path, urllib.parse.parse_qs(url.query)))

    def _world_filter(self, q):
        out = copy.deepcopy(self.world)
        et, eid = (q.get("entity_type") or [None])[0], (q.get("entity_id") or [None])[0]
        out["beliefs"] = [b for b in out["beliefs"] if (not et or b["entity_type"] == et)
                          and (not eid or b["entity_id"] == eid)]
        for b in out["beliefs"]:
            b.pop("history", None)          # the real /os/world wire has current values only; history is ?history=1
            b.pop("history_override", None)
        return out

    def answer(self, path, q):
        if path == "/os/world":
            return self._world_filter(q)
        if path.startswith("/os/world/"):
            key = urllib.parse.unquote(path[len("/os/world/"):])
            for b in self.world["beliefs"]:
                if b["key"] == key:
                    out = copy.deepcopy(b)
                    out.pop("history", None)
                    if (q.get("history") or ["0"])[0] == "1":     # the Core API ?history=1 shape (PR-4)
                        values = [{"value": h["value"], "epistemic_state": h.get("epistemic_state"),
                                   "source_class": h.get("source_class"), "observed_at": h.get("observed_at"),
                                   "recorded_at": None, "current": False, "superseded": False}
                                  for h in b.get("history") or []]
                        values.append({"value": b["value"], "epistemic_state": b["epistemic_state"],
                                       "source_class": (b.get("provenance") or [{}])[0].get("source_class"),
                                       "observed_at": None, "recorded_at": None, "current": True,
                                       "superseded": False})
                        trace = [{"reason": "owner_confirmed:wco.synthetic", "prev_epistemic": "INFERRED",
                                  "new_epistemic": "USER_ASSERTED"}] if b.get("correction_revision") else []
                        out["history"] = b.get("history_override") or {"values": values, "trace": trace,
                                                                        "withheld": None}
                    return out
            return {}
        if path == "/os/goals":
            return self.goals
        if path == "/os/goals/focus":
            return self.focus
        if path == "/os/tasks":
            return self.tasks
        if path == "/os/drafts":
            return self.drafts
        if path == "/career/applications":
            return []
        return {}

    def writes(self):
        return [r for r in self.requests if r[0] != "GET"]


class Router:
    """A loaded router mirror with a temp HERMES_HOME, live lanes, a FakeCore and a decisions log."""

    def __init__(self, core=None, **cfg_overrides):
        self.home = Path(tempfile.mkdtemp())
        (self.home / "lilith_router").mkdir()
        self._env = mock.patch.dict(os.environ, {"HERMES_HOME": str(self.home)})
        self._env.start()
        self.tmp, self.gi = load_router()
        self.W = self.gi._world_context
        self.core = core or FakeCore()
        self.W._OPENER = self.core
        self.W._READ_MEMO.clear()
        self.W._BREAKER["open_until"] = 0.0
        self.log = self.home / "lilith_router" / "decisions.log"
        cfg = self.gi._config.RouterConfig(enabled=True, mode="live", live_channels=["*"], log_path=str(self.log))
        settings = dict(cognitive_enabled=True, cognitive_mode="live", cognitive_channels=["*"],
                        goals_enabled=True, goals_mode="live", reasoning_enabled=True, reasoning_mode="live",
                        workspace_enabled=True, workspace_mode="live", social_lean_enabled=True,
                        social_lean_channels=["*"], subject_mode="off", knowledge_mode="off")
        settings.update(cfg_overrides)
        for k, v in settings.items():
            setattr(cfg, k, v)
        self.cfg = cfg
        self._cfg = mock.patch.object(self.gi._config, "load", return_value=cfg)
        self._cfg.start()
        gi = self.gi
        gi._canonical_memory.load_settings = lambda home, **k: SETTINGS
        gi._canonical_memory.turn_note = lambda *a, **k: None
        gi._platform_name = lambda s: "telegram"
        self.reasoning_inputs = []
        self.lean_calls = []
        import importlib
        reasoning_mod = importlib.import_module(gi.__name__.rsplit(".", 1)[0] + ".reasoning")

        def fake_reasoning(ri, model_call=None):
            self.reasoning_inputs.append(copy.deepcopy(ri))
            return {"answer": "TEST_ONLY reasoning answer"}, {"fallback_reason": None}
        self._reason = mock.patch.object(reasoning_mod, "run_reasoning", fake_reasoning)
        self._reason.start()
        gi._groq_runtime = lambda runner, cfg: ({"api_key": "TEST_ONLY"}, "")

        def fake_lean(**kw):
            self.lean_calls.append(kw)
            return "TEST_ONLY lean reply", ""
        gi._social_lean.reply = fake_lean

    def close(self):
        for p in (self._reason, self._cfg, self._env):
            try:
                p.stop()
            except RuntimeError:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)
        shutil.rmtree(self.home, ignore_errors=True)

    def turn(self, message, session="agent:main:telegram:dm:" + OWNER, user=OWNER, chat=OWNER):
        ctx = types.SimpleNamespace(source=src(user_id=user, chat_id=chat, chat_type="dm"), session_key=session,
                                    message=message)
        self.W._READ_MEMO.clear()
        result = self.gi.route_turn(runner=None, ctx=ctx, model="m", runtime_kwargs={}, turn_route={},
                                    combined_ephemeral="")
        answered = {"final_response": "TEST_ONLY"} if result and result.get("final_response") else {}
        self.gi.log_turn_end(ctx, result=answered, reply_chars=8)
        return result

    def records(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def turn_records(self):
        return [r for r in self.records() if r.get("lane") == "turn"]

    def last_grounding(self):
        recs = self.turn_records()
        return recs[-1].get("grounding") if recs else None
