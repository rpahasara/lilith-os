import contextvars as _contextvars
import html
import json
import re
import sqlite3
import subprocess
import os as _os
from pathlib import Path
from datetime import datetime, timedelta, timezone

from fastapi.responses import JSONResponse as _JSONResponse
from fastapi import FastAPI, HTTPException

HOME = Path(_os.getenv("LILITH_HOME", Path.home()))
HERMES_HOME = Path(
    _os.getenv("HERMES_HOME", HOME / ".hermes")
)
LILITH_DATA_DIR = Path(
    _os.getenv("LILITH_DATA_DIR", HERMES_HOME / "lilith-os" / "data")
)
DB = Path(
    _os.getenv("LILITH_DB_PATH", LILITH_DATA_DIR / "lilith.db")
)

app = FastAPI(
    title="LILITH OS API",
    version="0.1.0",
    docs_url="/docs",
    redoc_url=None,
)


def db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn


@app.get("/health")
def health():
    return {
        "status": "ok",
        "service": "lilith-os-api",
        "version": "0.1.0",
        "time_utc": datetime.now(timezone.utc).isoformat(),
        "database": DB.exists(),
        "writeAuth": _write_auth_state(),
        "readAuth": _read_auth_state(),
    }


@app.get("/career/applications")
def career_applications():
    conn = db()

    try:
        rows = conn.execute("""
            SELECT
                ja.id,
                COALESCE(c.name, 'Unknown') AS company,
                ja.role_title AS role,
                ja.stage,
                ja.source_account,
                ja.confidence,
                ja.first_seen,
                ja.last_activity,
                COUNT(ca.id) AS activities,
                p.name AS recruiter_name,
                p.email AS recruiter_contact,
                (
                    SELECT title
                    FROM career_activities x
                    WHERE x.application_id = ja.id
                    ORDER BY x.occurred_at DESC, x.id DESC
                    LIMIT 1
                ) AS last_activity_summary
            FROM job_applications ja
            LEFT JOIN companies c
              ON c.id = ja.company_id
            LEFT JOIN people p
              ON p.id = ja.recruiter_id
            LEFT JOIN career_activities ca
              ON ca.application_id = ja.id
            GROUP BY ja.id
            ORDER BY ja.last_activity DESC
        """).fetchall()

        idx = _cc_index(conn)
        result = []
        for row in rows:
            d = dict(row)
            # Contact linked to this application (recruiter_id -> people). This is
            # raw CRM contact data, NOT a guaranteed human recruiter: it may be a
            # noreply/self address. Surfaced as-is; not reinterpreted.
            name = d.pop("recruiter_name", None)
            contact = d.pop("recruiter_contact", None)
            d["recruiter"] = (
                {"name": name, "contact": contact}
                if (name or contact)
                else None
            )
            # Owner corrections (ADR-0017): a hidden application is left out; values and labels are the corrected
            # ones. stage/role/company are the classifier's interpretation unless the owner confirmed them.
            view = _cc_app_view(conn, idx, d["id"], d["stage"], d["role"], d["company"])
            if view is None:
                continue
            values = view["values"]
            d["stage"] = values["stage"]
            d["role"] = values["role"] if values["role"] is not None else "Unknown"
            d["company"] = values["company"] if values["company"] is not None else "Unknown"
            if view["hidden_messages"]:
                visible = sorted(view["visible"], key=lambda a: (a[4] or "", a[0]))
                d["activities"] = len(visible)
                d["last_activity_summary"] = visible[-1][3] if visible else None
            d["correction"] = {"state": view["state"], "labels": view["labels"],
                               "hidden_messages": view["hidden_messages"], "revision": idx.revision}
            result.append(d)

        return result

    finally:
        conn.close()


@app.get("/career/pipeline")
def career_pipeline():
    conn = db()

    try:
        idx = _cc_index(conn)
        if not idx.empty:                  # owner corrections: count the corrected applications
            return _cc_corrected_pipeline(conn, idx)[1]
        rows = conn.execute("""
            SELECT
                stage,
                COUNT(*) AS count
            FROM job_applications
            GROUP BY stage
            ORDER BY count DESC
        """).fetchall()

        return {
            row["stage"]: row["count"]
            for row in rows
        }

    finally:
        conn.close()


@app.get("/career/activity")
def career_activity(limit: int = 50):
    limit = max(1, min(limit, 200))

    conn = db()

    try:
        idx = _cc_index(conn)
        rows = conn.execute("""
            SELECT
                ca.id,
                ca.application_id,
                ca.activity_type,
                ca.title,
                ca.occurred_at,
                ca.confidence,
                COALESCE(c.name, 'Unknown') AS company,
                ja.role_title AS role,
                %s AS source_message_id
            FROM career_activities ca
            JOIN job_applications ja
              ON ja.id = ca.application_id
            LEFT JOIN companies c
              ON c.id = ja.company_id
            ORDER BY ca.occurred_at DESC, ca.id DESC
            LIMIT ?
        """ % _cc_col(conn, "career_activities", "source_message_id", "ca."),
            (limit if idx.empty else min(2000, limit * 10),)).fetchall()

        views = _cc_consumer_views(conn, idx)
        out = []
        for row in rows:
            d = dict(row)
            mid = d.pop("source_message_id", None)
            view = views.get(d["application_id"])
            if view is None or idx.message_hidden(mid):
                continue                   # owner-retracted or quarantined (ADR-0017)
            # company/role are the current (corrected) values; what the message said stays under knowledge.fields
            d["company"] = view["values"]["company"] if view["values"]["company"] is not None else "Unknown"
            d["role"] = view["values"]["role"]
            d["knowledge"] = _cc_record_knowledge(view, idx)
            out.append(d)
        return out[:limit]

    finally:
        conn.close()


@app.get("/audit/recent")
def audit_recent(limit: int = 50):
    limit = max(1, min(limit, 200))

    conn = db()

    try:
        rows = conn.execute("""
            SELECT
                id,
                timestamp,
                app,
                action,
                entity_type,
                entity_id,
                actor,
                confidence,
                reason,
                reversible
            FROM os_audit_log
            ORDER BY id DESC
            LIMIT ?
        """, (limit,)).fetchall()

        # os_audit_log is the primary source. When it is empty, fall back to the
        # real career_events rows (no fabrication) mapped into the audit shape.
        if not rows:
            rows = conn.execute("""
                SELECT
                    id,
                    created_at AS timestamp,
                    'career' AS app,
                    event_type AS action,
                    entity_type,
                    entity_id,
                    source AS actor,
                    confidence,
                    payload_json AS reason,
                    1 AS reversible
                FROM career_events
                ORDER BY id DESC
                LIMIT ?
            """, (limit,)).fetchall()

        return [dict(row) for row in rows]

    finally:
        conn.close()


def _systemctl_show(unit, props):
    proc = subprocess.run(
        ["systemctl", "show", unit, "--no-pager"]
        + ["--property=%s" % p for p in props],
        capture_output=True,
        text=True,
        timeout=5,
    )
    return proc


def _kv(stdout):
    values = {}
    for line in stdout.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            values.setdefault(key, value)  # keep first occurrence
    return values


def _iso(ts):
    """Parse a systemd timestamp string to ISO 8601 (UTC). None if absent."""
    ts = (ts or "").strip()
    if not ts or ts.lower().startswith("n/a"):
        return None
    m = re.search(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})", ts)
    if not m:
        return None
    try:
        dt = datetime.strptime(
            "%s %s" % (m.group(1), m.group(2)), "%Y-%m-%d %H:%M:%S"
        ).replace(tzinfo=timezone.utc)
        return dt.isoformat()
    except Exception:
        return None


def _schedule(stdout):
    """Human cadence straight from systemd timer properties (no inference)."""
    m = re.search(r"OnCalendar=([^;}\n]+)", stdout)
    if m:
        return m.group(1).strip()
    m = re.search(r"OnUnitActiveUSec=([^;}\n]+)", stdout)
    if m:
        return "every %s" % m.group(1).strip()
    m = re.search(r"OnBootUSec=([^;}\n]+)", stdout)
    if m:
        return "boot + %s" % m.group(1).strip()
    return None


def _int_or_none(v):
    v = (v or "").strip()
    return int(v) if v.isdigit() else None


def systemctl_state(unit):
    is_timer = unit.endswith(".timer")
    props = [
        "ActiveState", "SubState", "Result", "NRestarts",
        "ExecMainStartTimestamp", "ExecMainExitTimestamp", "ExecMainStatus",
    ]
    if is_timer:
        props += [
            "LastTriggerUSec", "NextElapseUSecRealtime",
            "TimersCalendar", "TimersMonotonic", "Unit",
        ]

    proc = _systemctl_show(unit, props)
    if proc.returncode != 0:
        return {"unit": unit, "available": False, "type": "timer" if is_timer else "service"}

    v = _kv(proc.stdout)

    state = {
        "unit": unit,
        "available": True,
        "type": "timer" if is_timer else "service",
        "active": v.get("ActiveState"),
        "sub": v.get("SubState"),
        "result": v.get("Result"),
        "n_restarts": _int_or_none(v.get("NRestarts")),
        "last_run": _iso(v.get("ExecMainStartTimestamp")),
        "last_run_end": _iso(v.get("ExecMainExitTimestamp")),
        "next_run": None,
        "schedule": None,
    }

    if is_timer:
        # schedule + next fire come from the timer itself...
        state["schedule"] = _schedule(proc.stdout)
        state["next_run"] = _iso(v.get("NextElapseUSecRealtime"))
        state["last_run"] = _iso(v.get("LastTriggerUSec")) or state["last_run"]
        # ...but the run RESULT lives on the paired .service (dead between runs).
        paired = v.get("Unit")
        if paired and paired.endswith(".service"):
            sp = _systemctl_show(paired, [
                "Result", "NRestarts", "ExecMainStartTimestamp",
                "ExecMainExitTimestamp", "ExecMainStatus",
                "ActiveState", "SubState",
            ])
            if sp.returncode == 0:
                sv = _kv(sp.stdout)
                state["result"] = sv.get("Result") or state["result"]
                nr = _int_or_none(sv.get("NRestarts"))
                if nr is not None:
                    state["n_restarts"] = nr
                state["last_run"] = _iso(sv.get("ExecMainStartTimestamp")) or state["last_run"]
                state["last_run_end"] = _iso(sv.get("ExecMainExitTimestamp")) or state["last_run_end"]
                state["service_active"] = sv.get("ActiveState")
                state["service_sub"] = sv.get("SubState")

    return state


# The units the System and Automations views report. Phase A4 moved two jobs to new units (the career watcher to
# lilith-career-watch, the Core API to lilith-core-api). Each slot reports the unit that is in service: the new unit
# once it is enabled or running, the legacy unit otherwise (before activation, and after a rollback). A new unit that
# is only installed never stands in for the legacy one, and the chosen unit's own state is reported, so a stopped or
# failed new unit shows as such, never as healthy.
MONITORED_UNITS = (
    "hermes-gateway.service",
    "lilith-gmail-watcher.timer",
    "lilith-meeting-prep.timer",
    "lilith-morning-brief.timer",
    "lilith-career-watcher.timer",
    "lilith-os-api.service",
)
A4_SUCCESSORS = {
    "lilith-career-watcher.timer": "lilith-career-watch.timer",
    "lilith-os-api.service": "lilith-core-api.service",
}


def _unit_in_service(unit):
    """Enabled, or running now. Only a unit systemd has loaded counts; an unreadable one does not."""
    try:
        proc = _systemctl_show(unit, ["LoadState", "UnitFileState", "ActiveState"])
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0:
        return False
    v = _kv(proc.stdout)
    return v.get("LoadState") == "loaded" and (
        v.get("UnitFileState") == "enabled" or v.get("ActiveState") in ("active", "activating", "reloading"))


def monitored_units():
    return [A4_SUCCESSORS[u] if u in A4_SUCCESSORS and _unit_in_service(A4_SUCCESSORS[u]) else u
            for u in MONITORED_UNITS]


@app.get("/system/status")
def system_status():
    units = monitored_units()

    return {
        "time_utc": datetime.now(timezone.utc).isoformat(),
        "services": [
            systemctl_state(unit)
            for unit in units
        ],
    }


@app.get("/os/overview")
def os_overview():
    conn = db()

    try:
        total_apps = conn.execute(
            "SELECT COUNT(*) FROM job_applications"
        ).fetchone()[0]

        pipeline_rows = conn.execute("""
            SELECT stage, COUNT(*) AS count
            FROM job_applications
            GROUP BY stage
        """).fetchall()

        pipeline = {
            row["stage"]: row["count"]
            for row in pipeline_rows
        }
        idx = _cc_index(conn)
        if not idx.empty:                  # owner corrections: the corrected applications
            total_apps, pipeline = _cc_corrected_pipeline(conn, idx)

        recent_audit = conn.execute("""
            SELECT
                id,
                timestamp,
                app,
                action,
                entity_type,
                entity_id,
                actor,
                confidence,
                reason
            FROM os_audit_log
            ORDER BY id DESC
            LIMIT 10
        """).fetchall()

        # Primary is os_audit_log; fall back to real career_events when empty.
        if not recent_audit:
            recent_audit = conn.execute("""
                SELECT
                    id,
                    created_at AS timestamp,
                    'career' AS app,
                    event_type AS action,
                    entity_type,
                    entity_id,
                    source AS actor,
                    confidence,
                    payload_json AS reason
                FROM career_events
                ORDER BY id DESC
                LIMIT 10
            """).fetchall()

        if not idx.empty:                  # no recent-activity row of an owner-hidden application
            hidden = {str(a) for a in _cc_hidden_app_ids(conn, idx)}
            recent_audit = [r for r in recent_audit
                            if not (r["entity_type"] in ("job_application", "application")
                                    and str(r["entity_id"]) in hidden)]

    finally:
        conn.close()

    units = monitored_units()

    services = [
        systemctl_state(unit)
        for unit in units
    ]

    healthy = sum(
        1
        for service in services
        if (
            service.get("available")
            and service.get("active") == "active"
        )
    )

    unhealthy = len(services) - healthy

    return {
        "lilith": {
            "status": (
                "online"
                if unhealthy == 0
                else "degraded"
            ),
            "os_version": "0.1.0",
            "time_utc": datetime.now(
                timezone.utc
            ).isoformat(),
        },

        "career": {
            "applications": total_apps,
            "pipeline": pipeline,
        },

        "automations": {
            "total": len(services),
            "healthy": healthy,
            "unhealthy": unhealthy,
            "services": services,
        },

        "recent_activity": [
            dict(row, knowledge="received")      # a record of what arrived or happened, not a stated fact
            for row in recent_audit
        ],
    }


# =========================================================================
# Memory (read-only) — LILITH's persistent cognitive memory.
#
# Sources (real data only):
#   * career_activities (+ job_applications, companies) as career memories.
#   * Hermes curated memory files under ~/.hermes/memories/ EXCLUDING USER.md
#     (sensitive) and empty scaffolds.
#   * people / companies / job_applications as entities + their real FK edges.
#
# NOT exposed in V1: USER.md raw content, and ~/.hermes/state.db conversation
# history / FTS. All routes are GET-only. Absent confidence/importance/
# last_accessed are returned as null — never fabricated.
# =========================================================================

MEM = HERMES_HOME / "memories"

# curated-memory directory -> frontend category
_MEM_DIR_CATEGORY = {
    "projects": "projects",
    "decisions": "work",
    "relationships": "people",
    "tasks": "work",
}

# zero-width / invisible padding chars that pollute scraped email bodies
_ZW = dict.fromkeys(map(ord, "͏​‌‍﻿"), None)


def _iso_dt(s):
    """DB timestamp 'YYYY-MM-DD HH:MM:SS' -> ISO 8601 UTC. None if absent."""
    if not s:
        return None
    s = str(s).strip()
    if not s:
        return None
    if "T" in s:
        return s
    m = re.match(r"(\d{4}-\d{2}-\d{2})[ ](\d{2}:\d{2}:\d{2})", s)
    if m:
        return "%sT%s+00:00" % (m.group(1), m.group(2))
    return s


def _clean(text, limit=240):
    """Unescape HTML, strip zero-width/padding chars, collapse whitespace."""
    if not text:
        return ""
    t = html.unescape(str(text)).translate(_ZW)
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) > limit:
        t = t[: limit - 1].rstrip() + "…"
    return t


def _pct(conf):
    """0..1 (or 0..100) confidence -> 0..100 int, or None when unknown (<=0)."""
    if conf is None:
        return None
    try:
        c = float(conf)
    except (TypeError, ValueError):
        return None
    if c <= 0:
        return None
    return round(c * 100) if c <= 1 else round(c)


# ADR-0017 consumers (CI2 remediation PR-1): every career consumer reads one correction-aware view per application,
# built from `_cc_app_view`. Current values carry their knowledge label; what the received messages said stays visible as
# history. Raw CRM rows are read, never written. A confirmed value that has no CRM entity is shown as a label of the
# application, never as a new entity or relationship.
_CC_ORG_EVIDENCE = "named in message"


def _cc_consumer_views(conn, idx=None):
    """{application id: view} for every application a consumer may show; owner-hidden applications are absent.
    view = _cc_app_view(...) + "evidence": the raw values as received (stage, role, company name)."""
    idx = _cc_index(conn) if idx is None else idx
    views = {}
    for app_id, stage, role, company in conn.execute(
            "SELECT ja.id, ja.stage, ja.role_title, c.name FROM job_applications ja"
            " LEFT JOIN companies c ON c.id = ja.company_id").fetchall():
        view = _cc_app_view(conn, idx, app_id, stage, role, company)
        if view is not None:
            views[app_id] = dict(view, evidence={"stage": stage, "role": role, "company": company})
    return views


def _cc_field_knowledge(view):
    """Per field: current value and knowledge label; `received` is what the messages said when it differs."""
    out = {}
    for field in CC_FIELDS:
        current, received = view["values"].get(field), view["evidence"].get(field)
        entry = {"current": current, "label": view["labels"].get(field)}
        if received is not None and received != current:
            entry["received"] = received
        out[field] = entry
    return out


def _cc_record_knowledge(view, idx):
    """The knowledge block of a career record: message received, activity type interpreted, application fields."""
    return {"message": "received", "activity_type": "interpreted", "application": view["state"],
            "fields": _cc_field_knowledge(view), "revision": idx.revision}


def _cc_org_relation(view):
    """(kind, knowledge) of the link from an application to the organisation recorded from its messages. It is "at" while
    that organisation is the application's company (interpreted, disputed, or confirmed as the same); once the owner
    confirmed another company or retracted it, the organisation is only the one the message named."""
    label = view["labels"].get("company")
    if label in ("interpreted", "disputed") or (
            label == "you_confirmed" and view["values"].get("company") == view["evidence"].get("company")):
        return "at", label
    return _CC_ORG_EVIDENCE, "received"


def _career_memory_records(conn):
    """career_activities carry real human titles/details — the richest career
    memory. (career_events is the underlying applied-signal table and would
    duplicate these 1:1 by message id, so it is not re-emitted here.)"""
    rows = conn.execute("""
        SELECT
            ca.id, ca.application_id, ca.activity_type, ca.title, ca.details,
            ca.source, ca.occurred_at, ca.confidence,
            ja.role_title, ja.company_id, ja.stage,
            c.name AS company_name, %s AS source_message_id
        FROM career_activities ca
        JOIN job_applications ja ON ja.id = ca.application_id
        LEFT JOIN companies c ON c.id = ja.company_id
        ORDER BY ca.occurred_at DESC, ca.id DESC
    """ % _cc_col(conn, "career_activities", "source_message_id", "ca.")).fetchall()

    idx = _cc_index(conn)
    views = _cc_consumer_views(conn, idx)
    records = []
    for r in rows:
        view = views.get(r["application_id"])
        if view is None or idx.message_hidden(r["source_message_id"]):
            continue                       # owner-retracted or quarantined (ADR-0017)
        entities = [{
            "id": "application_%s" % r["application_id"],
            "type": "application",
            "label": view["values"]["role"] or "Application",
            "relation": "about",
        }]
        if r["company_id"] is not None:
            relation, org_knowledge = _cc_org_relation(view)
            entities.append({
                "id": "company_%s" % r["company_id"],
                "type": "company",
                "label": r["company_name"] or "Company",
                # "about" while it is the application's company; else only the organisation the message named
                "relation": "about" if relation == "at" else "evidence",
                "knowledge": org_knowledge,
            })
        summary = _clean(r["title"], 140) or "Career activity"
        content = _clean(r["details"], 320) or summary
        at = _iso_dt(r["occurred_at"])
        records.append({
            "id": "career_activity_%s" % r["id"],
            "summary": summary,
            "content": content,
            "category": "career",
            "entity_type": "application",
            "entities": entities,
            # EPI-01 / P-07: email-derived connector activity is a candidate observation, not a stated fact.
            "kind": "unknown",
            "confidence": _pct(r["confidence"]),
            "importance": None,
            "pinned": False,
            "tags": [r["activity_type"]] if r["activity_type"] else [],
            "provenance": {
                "kind": "career_event",
                "source_account": r["source"],
                "label": "Career activity: %s" % (r["activity_type"] or "event"),
                "at": at,
            },
            # the message was received; the activity type is the classifier's interpretation; each application field
            # carries its current value and label, and what the message said when that differs (ADR-0017 D-4..D-10)
            "knowledge": _cc_record_knowledge(view, idx),
            "created_at": at,
            "updated_at": at,
            "last_accessed": None,
            "related": [],
        })
    return records


def _curated_memory_records():
    """Hermes curated markdown memories. USER.md is excluded (sensitive); empty
    scaffolds are skipped. File-backed entries have no confidence/importance and
    only a file-mtime timestamp (labelled as such)."""
    records = []
    if not MEM.exists():
        return records
    for path in sorted(MEM.rglob("*.md")):
        if path.name == "USER.md":
            continue
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not raw.strip():
            continue
        rel = path.relative_to(MEM).as_posix()
        parent = path.parent.name if path.parent != MEM else ""
        category = _MEM_DIR_CATEGORY.get(parent, "knowledge")
        mtime = datetime.fromtimestamp(
            path.stat().st_mtime, tz=timezone.utc
        ).isoformat()
        entries = [e.strip() for e in raw.split("§")] if "§" in raw else [raw.strip()]
        entries = [e for e in entries if e]
        slug = re.sub(r"[^a-z0-9]+", "-", rel.lower())
        for i, entry in enumerate(entries):
            first = entry.lstrip("# ").splitlines()[0].strip()
            records.append({
                "id": "curated_%s_%d" % (slug, i),
                "summary": _clean(first, 140),
                "content": _clean(entry, 1000),
                "category": category,
                "entity_type": None,
                "entities": [],
                # EPI-01 / P-07: curated markdown states no per-entry epistemic basis.
                "kind": "unknown",
                "confidence": None,
                "importance": None,
                "pinned": False,
                "tags": [],
                "provenance": {
                    "kind": "curated_memory",
                    "source_account": "hermes · memories",
                    "label": "%s (timestamp: file mtime)" % rel,
                    "at": mtime,
                },
                "created_at": None,
                "updated_at": mtime,
                "last_accessed": None,
                "related": [],
            })
    return records


def _all_memory_records(conn):
    records = _career_memory_records(conn) + _curated_memory_records()
    records.sort(
        key=lambda r: (r.get("updated_at") or r.get("created_at") or ""),
        reverse=True,
    )
    return records


def _cc_memory_hidden(conn):
    """(hidden application ids, hidden company ids, hidden person ids): a company or contact known only through
    owner-hidden applications is hidden with them; one with any other link stays (D-10)."""
    idx = _cc_index(conn)
    if idx.empty:
        return set(), set(), set()
    apps = _cc_hidden_app_ids(conn, idx)
    if not apps:
        return apps, set(), set()
    rows = conn.execute("SELECT id, company_id, recruiter_id FROM job_applications").fetchall()
    shown_companies = {r[1] for r in rows if r[0] not in apps and r[1] is not None}
    shown_people = {r[2] for r in rows if r[0] not in apps and r[2] is not None}
    companies = {r[1] for r in rows if r[0] in apps and r[1] is not None} - shown_companies
    people = set()
    for pid, cid in conn.execute("SELECT id, company_id FROM people").fetchall():
        linked_hidden = any(r[2] == pid for r in rows if r[0] in apps)
        if linked_hidden and pid not in shown_people and (cid is None or cid in companies):
            people.add(pid)
    return apps, companies, people


def _memory_entities(conn, records):
    hidden_apps, hidden_companies, hidden_people = _cc_memory_hidden(conn)
    idx = _cc_index(conn)
    views = _cc_consumer_views(conn, idx)
    counts = {}
    for r in records:
        for e in r["entities"]:
            counts[e["id"]] = counts.get(e["id"], 0) + 1

    entities = []

    for p in conn.execute(
        "SELECT id, name, email, company_id, role FROM people"
    ).fetchall():
        if p["id"] in hidden_people:
            continue
        eid = "person_%s" % p["id"]
        label = p["name"] or p["email"] or "Person %s" % p["id"]
        entities.append({
            "id": eid, "type": "person", "label": label,
            "subtitle": p["role"] or (p["email"] if p["name"] else None),
            "memory_count": counts.get(eid, 0), "knowledge": "received",
        })

    for c in conn.execute("SELECT id, name, domain FROM companies").fetchall():
        if c["id"] in hidden_companies:
            continue
        eid = "company_%s" % c["id"]
        entities.append({
            "id": eid, "type": "company",
            "label": c["name"] or "Company %s" % c["id"],
            "subtitle": c["domain"], "memory_count": counts.get(eid, 0),
            "knowledge": "received",       # recorded from received messages; never an owner-admitted organisation
        })

    for a in conn.execute(
        "SELECT id, role_title, stage FROM job_applications"
    ).fetchall():
        if a["id"] in hidden_apps:
            continue
        eid = "application_%s" % a["id"]
        view = views.get(a["id"])
        if view is None:
            continue
        stage, role = view["values"]["stage"], view["values"]["role"]   # the corrected stage and role
        entities.append({
            "id": eid, "type": "application",
            "label": role or "Application %s" % a["id"],
            "subtitle": stage, "memory_count": counts.get(eid, 0),
            # the corrected values as facts of the application: a confirmed organisation is a label here, never a new
            # organisation entity or an edge (no duplicate canonical entity, no unadmitted relationship)
            "state": view["state"], "facts": _cc_field_knowledge(view),
        })

    proj_dir = MEM / "projects"
    if proj_dir.exists():
        for path in sorted(proj_dir.glob("*.md")):
            if path.name in ("README.md", "USER.md"):
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            if not text.strip():
                continue
            slug = re.sub(r"[^a-z0-9]+", "-", path.stem.lower())
            eid = "project_%s" % slug
            first = text.lstrip("# ").splitlines()[0].strip()
            entities.append({
                "id": eid, "type": "project", "label": _clean(first, 80),
                "subtitle": "Curated project", "memory_count": counts.get(eid, 0),
            })

    return entities


def _memory_relationships(conn):
    hidden_apps, hidden_companies, hidden_people = _cc_memory_hidden(conn)
    views = _cc_consumer_views(conn)
    rels = []
    for p in conn.execute(
        "SELECT id, company_id FROM people WHERE company_id IS NOT NULL"
    ).fetchall():
        if p["id"] in hidden_people or p["company_id"] in hidden_companies:
            continue
        rels.append({
            "id": "rel_pc_%s" % p["id"],
            "from": "person_%s" % p["id"],
            "to": "company_%s" % p["company_id"],
            "kind": "works at",
            "knowledge": "received",
        })
    for a in conn.execute(
        "SELECT id, company_id, recruiter_id FROM job_applications"
    ).fetchall():
        if a["id"] in hidden_apps:
            continue
        view = views.get(a["id"])
        if a["company_id"] is not None and view is not None:
            kind, knowledge = _cc_org_relation(view)
            rels.append({
                "id": "rel_ac_%s" % a["id"],
                "from": "application_%s" % a["id"],
                "to": "company_%s" % a["company_id"],
                "kind": kind,              # "at", or "named in message" when the owner confirmed another company
                "knowledge": knowledge,
            })
        if a["recruiter_id"] is not None:
            rels.append({
                "id": "rel_ap_%s" % a["id"],
                "from": "application_%s" % a["id"],
                "to": "person_%s" % a["recruiter_id"],
                "kind": "contact",
                "knowledge": "received",
            })
    return rels


@app.get("/memory/records")
def memory_records():
    conn = db()
    try:
        return {"records": _all_memory_records(conn)}
    finally:
        conn.close()


@app.get("/memory/entities")
def memory_entities():
    conn = db()
    try:
        records = _all_memory_records(conn)
        entities = _memory_entities(conn, records)
        ids = {e["id"] for e in entities}
        rels = [
            r for r in _memory_relationships(conn)
            if r["from"] in ids and r["to"] in ids
        ]
        return {"entities": entities, "relationships": rels}
    finally:
        conn.close()


@app.get("/memory/entity/{entity_id}")
def memory_entity(entity_id: str):
    conn = db()
    try:
        records = _all_memory_records(conn)
        entities = _memory_entities(conn, records)
        by_id = {e["id"]: e for e in entities}
        entity = by_id.get(entity_id)
        if entity is None:
            raise HTTPException(status_code=404, detail="entity not found")
        rels = [
            r for r in _memory_relationships(conn)
            if r["from"] == entity_id or r["to"] == entity_id
        ]
        related_ids = {
            (r["to"] if r["from"] == entity_id else r["from"]) for r in rels
        }
        refs = [
            r for r in records
            if any(e["id"] == entity_id for e in r["entities"])
        ]
        return {
            "entity": entity,
            "relationships": rels,
            "related_entities": [by_id[i] for i in related_ids if i in by_id],
            "records": refs,
        }
    finally:
        conn.close()


@app.get("/memory/search")
def memory_search(q: str = ""):
    conn = db()
    try:
        records = _all_memory_records(conn)
    finally:
        conn.close()
    query = (q or "").strip().lower()
    if not query:
        return {"query": q, "records": []}
    out = []
    for r in records:
        hay = " ".join([
            r["summary"], r["content"], r["category"],
            " ".join(r["tags"]),
            " ".join(e["label"] for e in r["entities"]),
            r["provenance"]["label"],
        ]).lower()
        # current (corrected) field values are searchable too, each hit says where it matched and with which label
        fields = [{"field": f, "label": k.get("label"), "value": k.get("current")}
                  for f, k in ((r.get("knowledge") or {}).get("fields") or {}).items()
                  if k.get("current") is not None and query in str(k["current"]).lower()]
        if query in hay or fields:
            out.append(dict(r, match={"record": query in hay, "fields": fields}))
    return {"query": q, "records": out}


@app.get("/memory/overview")
def memory_overview():
    conn = db()
    try:
        records = _all_memory_records(conn)
        entities = _memory_entities(conn, records)
    finally:
        conn.close()

    now = datetime.now(timezone.utc)
    week_ago = now - timedelta(days=7)

    def _ts(r):
        return r.get("created_at") or r.get("updated_at")

    def _recent(r):
        t = _ts(r)
        if not t:
            return False
        try:
            return datetime.fromisoformat(t) >= week_ago
        except ValueError:
            return False

    confs = [r["confidence"] for r in records if r["confidence"] is not None]
    categories = {r["category"] for r in records}

    recent_activity = [
        {
            "id": r["id"],
            "at": _ts(r),
            "text": r["summary"],
            "category": r["category"],
            "kind": "learned",
        }
        for r in records[:6]
    ]

    return {
        "total": len(records),
        "recently_learned": sum(1 for r in records if _recent(r)),
        "pinned": sum(1 for r in records if r["pinned"]),
        "categories": len(categories),
        "entities": len(entities),
        "avg_confidence": round(sum(confs) / len(confs)) if confs else 0,
        "recent_activity": recent_activity,
    }


# =========================================================================
# Meetings (read-only) — LILITH's meeting intelligence.
#
# Data comes ONLY from local state JSON that the background meeting-prep chain
# and the agenda-snapshot timer already produce under
# ~/.hermes/automation/productivity/. This API NEVER touches Google/Gmail or
# OAuth tokens — the snapshot writer (a background systemd timer) is the sole
# calendar reader. Attendee emails are masked; raw meeting descriptions and raw
# Gmail snippets are never returned. GET-only.
# =========================================================================

PROD = HERMES_HOME / "automation" / "productivity"
_AGENDA_PATH = PROD / "state/agenda.json"
_CANDIDATE_PATH = PROD / "state/meeting_prep_candidate.json"
_MCONTEXT_PATH = PROD / "state/meeting_context.json"
_PREP_STATE_PATH = PROD / "state/meeting_prep_state.json"
_FOLLOWUPS_PATH = PROD / "followups/followups.json"
_BRIEFS_DIR = PROD / "state/meeting_prep_briefs"

# Re-use the production redactor as defence-in-depth on any text we return. Under its own identity (Phase A4) the API
# loads it from its root-owned release (LILITH_REDACTOR_DIR), never from the agent-writable productivity directory.
try:
    import sys as _sys
    _REDACTOR_DIR = str(_os.getenv("LILITH_REDACTOR_DIR", "") or PROD)
    if _REDACTOR_DIR not in _sys.path:
        _sys.path.insert(0, _REDACTOR_DIR)
    from redact_sensitive import redact_sensitive as _redact  # type: ignore
except Exception:
    def _redact(v):
        return "" if v is None else (v if isinstance(v, str) else str(v))

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def _mask_email(email):
    if not email or "@" not in str(email):
        return None
    local, _, dom = str(email).partition("@")
    local = local.strip()
    if not local:
        return None
    masked = (local[0] + "***" + local[-1]) if len(local) > 2 else (local[:1] + "***")
    return masked + "@" + dom


def _email_domain(email):
    return str(email).split("@")[-1] if email and "@" in str(email) else None


def _mask_emails_in_text(text):
    if not text:
        return text
    return _EMAIL_RE.sub(lambda m: _mask_email(m.group(0)) or "***", str(text))


def _safe(text):
    """Redact secrets AND mask any email address — for every free-text field a
    meetings endpoint returns (subjects, follow-up text, briefs, keywords)."""
    return _mask_emails_in_text(_redact(text if text is not None else ""))


def _now_utc():
    return datetime.now(timezone.utc)


def _parse_iso(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except Exception:
        return None


def _prepared_ids():
    return set(_load_json(_PREP_STATE_PATH, {}).get("prepared_event_ids", []))


def _candidate_event_id():
    cand = (_load_json(_CANDIDATE_PATH, {}) or {}).get("candidate") or {}
    return cand.get("event_id")


def _context_event_id():
    return (_load_json(_MCONTEXT_PATH, {}) or {}).get("event_id")


def _brief_exists(event_id):
    return bool(event_id) and (_BRIEFS_DIR / ("%s.json" % event_id)).exists()


def _event_status(ev, prepared, ctx_id, cand_id, now):
    ended_at = _parse_iso(ev.get("end") or ev.get("start"))
    if ended_at and ended_at < now:
        return "completed"
    eid = ev.get("event_id")
    if eid in prepared:
        return "delivered"
    if eid and eid == ctx_id:
        return "context_gathered"
    if eid and eid == cand_id:
        return "detected"
    return "scheduled"


def _norm_event(ev, prepared, ctx_id, cand_id, now):
    eid = ev.get("event_id")
    start = _parse_iso(ev.get("start"))
    minutes_until = (
        int((start - now).total_seconds() / 60) if start else None
    )
    return {
        "id": eid,
        # defence-in-depth: a Google primary calendar's name is the owner's email
        "title": _mask_emails_in_text(ev.get("title") or "(Untitled event)"),
        "calendar": _mask_emails_in_text(ev.get("calendar")),
        "start": ev.get("start"),
        "end": ev.get("end"),
        "duration_minutes": ev.get("duration_minutes"),
        "all_day": bool(ev.get("all_day")),
        "minutes_until": minutes_until,
        "join_link": ev.get("join_link"),
        "has_description": bool(ev.get("has_description")),
        "attendees": [
            {
                "display_name": a.get("display_name") or a.get("displayName"),
                "email_masked": _mask_email(a.get("email")),
                "domain": _email_domain(a.get("email")),
            }
            for a in ev.get("attendees", [])
        ],
        "attendee_count": ev.get("attendee_count")
        if ev.get("attendee_count") is not None
        else len(ev.get("attendees", [])),
        "prep_status": _event_status(ev, prepared, ctx_id, cand_id, now),
        "prepared": eid in prepared,
        "brief_available": _brief_exists(eid),
        "context_available": bool(eid) and eid == ctx_id,
    }


def _agenda_events():
    agenda = _load_json(_AGENDA_PATH, {}) or {}
    events = [e for e in agenda.get("events", []) if e.get("status") != "cancelled"]
    events.sort(key=lambda e: str(e.get("start") or ""))
    return agenda, events


@app.get("/meetings/upcoming")
def meetings_upcoming():
    agenda, events = _agenda_events()
    now = _now_utc()
    prepared, ctx_id, cand_id = _prepared_ids(), _context_event_id(), _candidate_event_id()
    return {
        "generated_at": agenda.get("generated_at"),
        "timezone": agenda.get("timezone"),
        "window": agenda.get("window"),
        "events": [_norm_event(e, prepared, ctx_id, cand_id, now) for e in events],
    }


@app.get("/meetings/next")
def meetings_next():
    agenda, events = _agenda_events()
    now = _now_utc()
    prepared, ctx_id, cand_id = _prepared_ids(), _context_event_id(), _candidate_event_id()

    for e in events:
        if e.get("all_day"):
            continue
        end = _parse_iso(e.get("end") or e.get("start"))
        if end and end >= now:
            return {"next": _norm_event(e, prepared, ctx_id, cand_id, now)}

    # Fallback: the watcher's nearest-90-min candidate, if agenda is empty/stale.
    cand = (_load_json(_CANDIDATE_PATH, {}) or {}).get("candidate")
    if cand:
        ev = {
            "event_id": cand.get("event_id"),
            "calendar": cand.get("calendar"),
            "title": _redact(cand.get("summary") or "(Untitled event)"),
            "start": cand.get("start"),
            "end": None,
            "duration_minutes": None,
            "all_day": False,
            "join_link": None,
            "has_description": bool(cand.get("description")),
            "attendees": cand.get("attendees", []),
        }
        return {"next": _norm_event(ev, prepared, ctx_id, cand_id, now)}

    return {"next": None}


@app.get("/meetings/context")
def meetings_context():
    ctx = _load_json(_MCONTEXT_PATH, {}) or {}
    messages = []
    for m in ctx.get("gmail_messages", []):
        messages.append({
            "account": m.get("account"),
            "subject": _safe(m.get("subject") or ""),
            "from": _safe(m.get("from") or ""),
            "date": m.get("date"),
            "relevance_score": m.get("relevance_score"),
        })
    followups = [_norm_followup(f) for f in ctx.get("followups", [])]
    return {
        "event_id": ctx.get("event_id"),
        "generated_at": ctx.get("generated_at"),
        "keywords": [_mask_emails_in_text(k) for k in ctx.get("keywords", [])],
        "messages": messages,
        "message_count": len(messages),
        "followups": followups,
    }


def _norm_followup(f):
    if f.get("due_date"):
        due = f.get("due_date")
        due_kind = "date"
    elif f.get("due_window_start") and f.get("due_window_end"):
        due = "%s .. %s" % (f.get("due_window_start"), f.get("due_window_end"))
        due_kind = "window"
    else:
        due = None
        due_kind = "none"
    return {
        "id": f.get("id"),
        "title": _safe(f.get("title") or ""),
        "source": f.get("source"),
        "reason": _safe(f.get("reason") or ""),
        "status": f.get("status"),
        "due": due,
        "due_kind": due_kind,
        "due_confidence": f.get("due_confidence"),
        "created_at": f.get("created_at"),
        "updated_at": f.get("updated_at"),
        "resolved_at": f.get("resolved_at"),
        "resolution": _safe(f.get("resolution") or "") if f.get("resolution") else None,
    }


@app.get("/meetings/followups")
def meetings_followups():
    items = (_load_json(_FOLLOWUPS_PATH, {}) or {}).get("items", [])
    norm = [_norm_followup(f) for f in items]
    return {
        "total": len(norm),
        "pending": sum(1 for f in norm if f["status"] == "waiting"),
        "followups": norm,
    }


@app.get("/meetings/overview")
def meetings_overview():
    agenda, events = _agenda_events()
    now = _now_utc()
    prepared = _prepared_ids()
    ctx = _load_json(_MCONTEXT_PATH, {}) or {}
    followups = (_load_json(_FOLLOWUPS_PATH, {}) or {}).get("items", [])

    upcoming = [
        e for e in events
        if not e.get("all_day")
        and (_parse_iso(e.get("end") or e.get("start")) or now) >= now
    ]
    today_str = now.astimezone(timezone.utc).date().isoformat()
    today_total = sum(
        1 for e in events
        if str(e.get("start") or "").startswith(today_str)
    )

    nxt = None
    if upcoming:
        ev = _norm_event(upcoming[0], prepared, ctx.get("event_id"), _candidate_event_id(), now)
        nxt = {
            "id": ev["id"], "title": ev["title"], "start": ev["start"],
            "minutes_until": ev["minutes_until"], "prep_status": ev["prep_status"],
        }

    return {
        "generated_at": agenda.get("generated_at"),
        "timezone": agenda.get("timezone"),
        "counts": {
            "upcoming_total": len(upcoming),
            "today_total": today_total,
            "prepared": len(prepared),
            "followups_total": len(followups),
            "followups_pending": sum(1 for f in followups if f.get("status") == "waiting"),
            "context_messages": len(ctx.get("gmail_messages", [])),
        },
        "next": nxt,
        "prep_timer": systemctl_state("lilith-meeting-prep.timer"),
        "agenda_snapshot": systemctl_state("lilith-agenda-snapshot.timer"),
    }


@app.get("/meetings/{event_id}/prep")
def meetings_prep(event_id: str):
    path = _BRIEFS_DIR / ("%s.json" % event_id)
    data = _load_json(path, None)
    if not data:
        raise HTTPException(status_code=404, detail="no prep brief for this event")
    return {
        "event_id": data.get("event_id", event_id),
        "generated_at": data.get("generated_at"),
        "brief": _safe(data.get("brief") or ""),
        "source_counts": data.get("source_counts", {}),
    }


# ─────────────────────────────────────────────────────────────────────────
# LILITH OS conversation seam (added 2026-08-27)
#
# Narrowly-scoped conversation relay: forwards ONE operator message to the
# trusted, localhost-only LILITH OS console adapter (the `lilith_os` gateway
# platform on 127.0.0.1:$LILITH_OS_PORT), which routes it through the normal
# gateway MessageEvent path + Conversation Router V2 and returns LILITH's reply
# synchronously. This endpoint only relays text — it never exposes provider
# keys, model/provider names, raw DB, or memory files. It does NOT provide
# command execution or agent internals.
# ─────────────────────────────────────────────────────────────────────────
import urllib.request as _urlreq
import urllib.error as _urlerr
import hashlib as _hashlib
import hmac as _hmac
import threading as _threading
from fastapi import Body as _Body
from fastapi import Header as _Header


def _hermes_env(key: str, default: str = "") -> str:
    """Read a value from ~/.hermes/.env (the single source of truth shared with
    the gateway), falling back to this process's environment. Values are used
    only to reach the local console; never returned to the client."""
    try:
        for line in (HERMES_HOME / ".env").read_text().splitlines():
            line = line.strip()
            if line.startswith(key + "="):
                return line[len(key) + 1:].strip().strip('"').strip("'")
    except Exception:
        pass
    return _os.getenv(key, default)


# F2 First Interaction evidence capture. Inactive unless LILITH_FI_EVIDENCE_CAPTURE=1. The capture credential is
# read from this process's environment only (never ~/.hermes/.env, which the console's own tools can read) and is
# sent by the server-side Next proxy, never by the browser. Only sessions minted by the capture store are captured;
# every other session is relayed exactly as before. Like the PROD API as a whole, capture never imports the canonical
# memory runtime: it only records and seals exact bytes. Verifying them is the First Interaction candidate gate's job
# (conversation_evidence in the canonical runtime package, which reads `fi_conversation_evidence` read-only).
# The capture credential is SERVICE authentication (the Next server proxy to this API), NOT owner authentication: it
# proves which service sent a turn, never who typed it. Nothing captured here is an owner identity, an authentic First
# Memory or an acceptance; the owner is authenticated only later, by the owner proof and V2 evidence over the exact
# episode value at admission.
_CAPTURE_PREFIX = "fi-capture-"
_CAPTURE_PAYLOAD_KEYS = frozenset({"message", "session"})
_TRANSCRIPT_SCHEMA = "lilith.fm02.transcript.v1"
_capture_locks: dict = {}
_capture_locks_guard = _threading.Lock()
_CAPTURE_TABLES = ("fi_capture_session", "fi_capture_turn", "fi_capture_fault", "fi_conversation_evidence")
_CAPTURE_PRIVACY_BLOCK_DDL = "CREATE TABLE IF NOT EXISTS fi_capture_privacy_block (blocked_at TEXT NOT NULL)"
_CAPTURE_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS fi_capture_session (
        session_id TEXT PRIMARY KEY, opened_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS fi_capture_turn (
        session_id TEXT NOT NULL REFERENCES fi_capture_session(session_id),
        turn_index INTEGER NOT NULL CHECK(turn_index>=0),
        speaker TEXT NOT NULL CHECK(speaker IN ('OWNER','LILITH')),
        at TEXT NOT NULL, text TEXT NOT NULL,
        PRIMARY KEY(session_id, turn_index))""",
    """CREATE TABLE IF NOT EXISTS fi_capture_fault (
        session_id TEXT NOT NULL REFERENCES fi_capture_session(session_id), at TEXT NOT NULL, reason TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS fi_conversation_evidence (
        evidence_ref TEXT PRIMARY KEY,
        session_id TEXT NOT NULL UNIQUE REFERENCES fi_capture_session(session_id),
        transcript BLOB NOT NULL, sha256 TEXT NOT NULL CHECK(length(sha256)=64),
        turn_count INTEGER NOT NULL CHECK(turn_count>=2),
        started_at TEXT NOT NULL, ended_at TEXT NOT NULL, sealed_at TEXT NOT NULL)""",
    *(f"""CREATE TRIGGER IF NOT EXISTS {t}_no_update BEFORE UPDATE ON {t}
          BEGIN SELECT RAISE(ABORT,'conversation evidence is immutable'); END""" for t in _CAPTURE_TABLES),
    *(f"""CREATE TRIGGER IF NOT EXISTS {t}_no_delete BEFORE DELETE ON {t}
          BEGIN SELECT RAISE(ABORT,'conversation evidence erasure requires Privacy authority'); END"""
      for t in _CAPTURE_TABLES),
    """CREATE TRIGGER IF NOT EXISTS fi_capture_turn_after_seal BEFORE INSERT ON fi_capture_turn
        WHEN EXISTS (SELECT 1 FROM fi_conversation_evidence WHERE session_id=NEW.session_id)
        BEGIN SELECT RAISE(ABORT,'capture session is sealed'); END""",
    # Written by the L18_V2 First Interaction FORGET in the same transaction as its erasure; permanent.
    _CAPTURE_PRIVACY_BLOCK_DDL,
    """CREATE TRIGGER IF NOT EXISTS fi_capture_privacy_block_no_update BEFORE UPDATE ON fi_capture_privacy_block
        BEGIN SELECT RAISE(ABORT,'capture privacy block is permanent'); END""",
    """CREATE TRIGGER IF NOT EXISTS fi_capture_privacy_block_no_delete BEFORE DELETE ON fi_capture_privacy_block
        BEGIN SELECT RAISE(ABORT,'capture privacy block is permanent'); END""",
    # Written only by operator provisioning through the Privacy authority (identical DDL in the canonical runtime's
    # conversation_evidence): the opaque Privacy restore-suppression selector of the First Interaction identity.
    """CREATE TABLE IF NOT EXISTS fi_capture_privacy_binding (
        identity_selector TEXT NOT NULL CHECK(length(identity_selector)=64))""",
    """CREATE TRIGGER IF NOT EXISTS fi_capture_privacy_binding_no_update BEFORE UPDATE ON fi_capture_privacy_binding
        BEGIN SELECT RAISE(ABORT,'capture privacy binding is permanent'); END""",
    """CREATE TRIGGER IF NOT EXISTS fi_capture_privacy_binding_no_delete BEFORE DELETE ON fi_capture_privacy_binding
        BEGIN SELECT RAISE(ABORT,'capture privacy binding is permanent'); END""",
)
# The single First Interaction memory identity (memory_action_v2.FIRST_INTERACTION_IDENTITY; a test pins equality).
_FI_IDENTITY = ("OWNER_DIRECTED_FIRST_INTERACTION", "lilith.core.autobiographical", "episode.first-interaction")
_CAPTURE_REFUSAL_STATUS = {"CAPTURE_SESSION_UNKNOWN": 404, "EVIDENCE_UNKNOWN": 404,
                           "CAPTURE_PRIVACY_UNAVAILABLE": 503, "CAPTURE_STORE_UNPROVISIONED": 503}


class CaptureRefused(ValueError):
    """Closed capture refusal; `code` never carries dialogue text."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _capture_stamp(moment):
    """Fixed-width UTC (six fraction digits), so stamps order as text and fit the transcript schema."""
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _capture_transcript_bytes(conversation_ref, turns):
    """Deterministic UTF-8 transcript bytes; dialogue text is kept exactly (no ASCII escaping, no trimming)."""
    doc = {"schema": _TRANSCRIPT_SCHEMA, "conversationRef": conversation_ref,
           "turns": [{"index": i, "speaker": s, "at": at, "text": text} for i, (s, at, text) in enumerate(turns)]}
    return json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


class ConversationCaptureStore:
    """Append-only capture sessions, turns, faults and sealed transcripts in their own SQLite file. Speaker, order,
    time and text come from the relay itself; a relay fault makes a session unsealable, because the console may have
    kept a turn the transcript does not have. Sealing stores exact bytes and never repairs text.

    Privacy: every write and every transcript read runs `_guard` inside its own transaction. It refuses once the
    L18_V2 First Interaction FORGET has written the permanent block, and `privacy_gate(selector)` (the relay's
    read-only Privacy check) refuses during a hold and, permanently, once Privacy restore suppression exists for the
    selector bound at provisioning, so neither re-provisioning nor replacing this file can capture again. A FORGET's
    erasure takes an exclusive lock on this file, so a write either commits before it (and is erased) or is refused.
    With `provisioned_only` (the relay) a missing file is never created and an unbound one is refused."""

    def __init__(self, path, *, now_fn=lambda: datetime.now(timezone.utc), privacy_gate=None,
                 provisioned_only=False):
        self.path = Path(path)
        self.now_fn = now_fn
        self.privacy_gate = privacy_gate
        self.provisioned_only = provisioned_only

    def _guard(self, conn):
        binding = conn.execute("SELECT identity_selector FROM fi_capture_privacy_binding").fetchall()
        selector = str(binding[0][0]) if len(binding) == 1 else None
        if self.provisioned_only and selector is None:
            raise CaptureRefused("CAPTURE_STORE_UNPROVISIONED")
        if conn.execute("SELECT 1 FROM fi_capture_privacy_block LIMIT 1").fetchone() is not None:
            raise CaptureRefused("CAPTURE_PRIVACY_FORGOTTEN")
        if self.privacy_gate is not None:
            self.privacy_gate(selector)

    def _connect(self):
        if self.provisioned_only and not self.path.is_file():
            raise CaptureRefused("CAPTURE_STORE_UNPROVISIONED")
        created = not self.path.exists()
        conn = sqlite3.connect(str(self.path), timeout=5.0, isolation_level=None)
        if created and _os.name != "nt":
            _os.chmod(self.path, 0o600)
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA secure_delete=ON")
        for statement in _CAPTURE_SCHEMA:
            conn.execute(statement)
        return conn

    @staticmethod
    def _state(conn, session_id):
        if conn.execute("SELECT 1 FROM fi_capture_session WHERE session_id=?", (session_id,)).fetchone() is None:
            return None
        sealed = conn.execute("SELECT 1 FROM fi_conversation_evidence WHERE session_id=?", (session_id,)).fetchone()
        return "SEALED" if sealed else "OPEN"

    @staticmethod
    def _faulted(conn, session_id):
        return conn.execute("SELECT 1 FROM fi_capture_fault WHERE session_id=?", (session_id,)).fetchone() is not None

    def open_session(self):
        import uuid as _uuid

        session_id = _CAPTURE_PREFIX + _uuid.uuid4().hex
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._guard(conn)
            conn.execute("INSERT INTO fi_capture_session VALUES (?,?)", (session_id, _capture_stamp(self.now_fn())))
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
        return session_id

    def require_capturable(self, session_id):
        """Refuse before a turn is relayed: unknown, sealed or faulted sessions take no turns."""
        conn = self._connect()
        try:
            self._guard(conn)
            state = self._state(conn, session_id)
            if state is None:
                raise CaptureRefused("CAPTURE_SESSION_UNKNOWN")
            if state == "SEALED":
                raise CaptureRefused("CAPTURE_SESSION_SEALED")
            if self._faulted(conn, session_id):
                raise CaptureRefused("CAPTURE_INCOMPLETE")
        finally:
            conn.close()

    def record_exchange(self, session_id, *, owner_text, owner_at, lilith_text, lilith_at):
        """Append one OWNER turn and its LILITH reply; returns the OWNER turn index."""
        if not all(isinstance(v, str) for v in (owner_text, owner_at, lilith_text, lilith_at)):
            raise CaptureRefused("CAPTURE_TURN_MALFORMED")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._guard(conn)
            if self._state(conn, session_id) != "OPEN" or self._faulted(conn, session_id):
                raise CaptureRefused("CAPTURE_SESSION_NOT_OPEN")
            last = conn.execute("SELECT turn_index, at FROM fi_capture_turn WHERE session_id=? "
                                "ORDER BY turn_index DESC LIMIT 1", (session_id,)).fetchone()
            ordered = [owner_at, lilith_at] if last is None else [last[1], owner_at, lilith_at]
            if ordered != sorted(ordered):
                raise CaptureRefused("CAPTURE_ORDER_INVALID")
            index = 0 if last is None else int(last[0]) + 1
            conn.execute("INSERT INTO fi_capture_turn VALUES (?,?,?,?,?)",
                         (session_id, index, "OWNER", owner_at, owner_text))
            conn.execute("INSERT INTO fi_capture_turn VALUES (?,?,?,?,?)",
                         (session_id, index + 1, "LILITH", lilith_at, lilith_text))
            conn.execute("COMMIT")
            return index
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def record_fault(self, session_id, reason):
        conn = self._connect()
        try:
            if self._state(conn, session_id) == "OPEN":
                conn.execute("INSERT INTO fi_capture_fault VALUES (?,?,?)",
                             (session_id, _capture_stamp(self.now_fn()), str(reason)[:64]))
        finally:
            conn.close()

    def seal(self, session_id):
        import uuid as _uuid

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._guard(conn)
            state = self._state(conn, session_id)
            if state is None:
                raise CaptureRefused("CAPTURE_SESSION_UNKNOWN")
            if state == "SEALED":
                raise CaptureRefused("CAPTURE_SESSION_SEALED")
            if self._faulted(conn, session_id):
                raise CaptureRefused("CAPTURE_INCOMPLETE")
            turns = [(str(r[0]), str(r[1]), str(r[2])) for r in conn.execute(
                "SELECT speaker, at, text FROM fi_capture_turn WHERE session_id=? ORDER BY turn_index", (session_id,))]
            if len(turns) < 2:
                raise CaptureRefused("CAPTURE_TOO_SHORT")
            data = _capture_transcript_bytes(session_id, turns)
            evidence_ref = "evidence.conv." + _uuid.uuid4().hex
            conn.execute("INSERT INTO fi_conversation_evidence VALUES (?,?,?,?,?,?,?,?)",
                         (evidence_ref, session_id, data, _hashlib.sha256(data).hexdigest(), len(turns),
                          turns[0][1], turns[-1][1], _capture_stamp(self.now_fn())))
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
        return self.evidence(session_id)

    def evidence(self, session_id):
        conn = self._connect()
        try:
            row = conn.execute("SELECT evidence_ref, session_id, sha256, turn_count, started_at, ended_at, sealed_at, "
                               "transcript FROM fi_conversation_evidence WHERE session_id=?", (session_id,)).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        return {"evidenceRef": row[0], "conversationRef": row[1], "transcriptSchema": _TRANSCRIPT_SCHEMA,
                "sha256": row[2], "turnCount": int(row[3]), "startedAt": row[4], "endedAt": row[5],
                "sealedAt": row[6], "firstMemoryAccepted": False}

    def sealed_transcript(self, session_id):
        conn = self._connect()
        try:
            self._guard(conn)
            row = conn.execute("SELECT transcript, sha256 FROM fi_conversation_evidence WHERE session_id=?",
                               (session_id,)).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        data = bytes(row[0])
        if _hashlib.sha256(data).hexdigest() != row[1]:
            raise CaptureRefused("EVIDENCE_CORRUPT")
        return data


def _capture_enabled() -> bool:
    return _os.getenv("LILITH_FI_EVIDENCE_CAPTURE", "") == "1"


def _capture_db_path() -> Path:
    """The one capture path; the First Interaction FORGET runner must pass exactly this to L18_V2."""
    return Path(_os.getenv("LILITH_FI_EVIDENCE_DB", str(LILITH_DATA_DIR / "conversation-evidence.db")))


def _capture_privacy_gate(selector) -> None:
    """Read-only Privacy check for the First Interaction identity: an ACTIVE hold, or the Privacy authority's
    restore suppression for the selector bound at provisioning (written at FORGET begin and never removed). Fails
    closed: an unbound store or no configured, readable Privacy Governance database means no capture."""
    if not isinstance(selector, str) or len(selector) != 64:
        raise CaptureRefused("CAPTURE_STORE_UNPROVISIONED")
    configured = _os.getenv("LILITH_PRIVACY_DB_PATH", "")
    path = Path(configured) if configured else None
    if path is None or not path.is_file():
        raise CaptureRefused("CAPTURE_PRIVACY_UNAVAILABLE")
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
        try:
            held = conn.execute(
                "SELECT 1 FROM privacy_hold WHERE memory_class=? AND subject_namespace=? AND subject_key=? "
                "AND state='ACTIVE'", _FI_IDENTITY).fetchone()
            forgotten = conn.execute(
                "SELECT 1 FROM privacy_restore_suppression_manifest WHERE identity_selector=?",
                (selector,)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        raise CaptureRefused("CAPTURE_PRIVACY_UNAVAILABLE")
    if held is not None:
        raise CaptureRefused("CAPTURE_PRIVACY_HELD")
    if forgotten is not None:
        raise CaptureRefused("CAPTURE_PRIVACY_FORGOTTEN")


def _capture_store():
    # The relay never creates the capture database: it must be provisioned (bound) through the Privacy authority.
    return ConversationCaptureStore(_capture_db_path(), privacy_gate=_capture_privacy_gate, provisioned_only=True)


_request_peer = _contextvars.ContextVar("lilith_request_peer", default=None)
_request_route = _contextvars.ContextVar("lilith_request_route", default=(None, None))   # (method, route template)
_request_client = _contextvars.ContextVar("lilith_request_client", default=(None, None))  # (client credential, tag)


# ============================================================================
# SCOPED CLIENTS AND LOOPBACK OBSERVATION (Phase A4-1)
# ============================================================================
#
# On-host clients (the router inside the Hermes gateway, Hermes cron scripts, the Hermes CLI) reached the API through
# loopback trust. Each now has its own credential that opens exactly the routes it uses:
#   * header x-lilith-os-client carries the credential; a client that sends it is decided by its scope alone
#     (in scope: allowed; anything else: 403), never by loopback trust or the general tokens;
#   * header x-lilith-os-client-tag is an optional self-declared name, used only to label observation records.
# LILITH_OS_TRUST_LOOPBACK:
#   "1"        loopback callers are trusted (today's behaviour);
#   "observe"  still trusted, but each request that would fail without that trust is logged to stderr as one JSON
#              line: method, route template, the status it would get, and the tag. Never a credential, header value,
#              query string, path parameter or body;
#   other      not trusted.

CLIENT_HEADER = "x-lilith-os-client"
CLIENT_TAG_HEADER = "x-lilith-os-client-tag"
_CLIENT_TAG = re.compile(r"^[a-z0-9][a-z0-9._-]{0,39}$")
# scope -> (environment variable holding its credential, the (method, route template) pairs it opens)
CLIENT_SCOPES = {
    "router-read": ("LILITH_OS_ROUTER_READ_TOKEN", frozenset({
        ("GET", "/os/world"), ("GET", "/os/world/{key}"), ("GET", "/os/tasks"), ("GET", "/os/drafts"),
        ("GET", "/os/goals"), ("GET", "/os/goals/focus"), ("GET", "/career/applications"),
        ("GET", "/os/owner-memory"),
    })),
    "hermes-goals": ("LILITH_OS_HERMES_GOALS_TOKEN", frozenset({
        ("GET", "/os/goals"), ("POST", "/os/goals"), ("POST", "/os/goals/{goal_id}/transition"),
    })),
    "owner-memory-propose": ("LILITH_OS_OWNER_MEMORY_TOKEN", frozenset({
        ("GET", "/os/owner-memory"), ("POST", "/os/owner-memory"), ("GET", "/os/learning-events"),
        ("POST", "/os/learning-events"), ("GET", "/os/goals"),
        # Cognitive Integrity: Hermes may PROPOSE a career correction (a pending row); it can never apply one
        ("POST", "/os/world/corrections/proposals"), ("GET", "/os/world/corrections/review"),
    })),
    # Cognitive Integrity: the First Memory host commits an owner-approved correction. The credential alone authorizes
    # nothing: the apply route also verifies the owner's own WebAuthn proof over that exact proposal (CAREER CORRECTIONS)
    "owner-correction-commit": ("LILITH_OS_OWNER_CORRECTION_TOKEN", frozenset({
        ("GET", "/os/world/corrections/proposals/{proposal_id}"), ("POST", "/os/world/corrections/apply"),
        ("POST", "/os/world/corrections/fence"),
    })),
}


def _route_template(scope):
    """The matched route's template (never the raw path), or None."""
    from starlette.routing import Match
    for route in app.router.routes:
        match, _ = route.matches(scope)
        if match == Match.FULL:
            return getattr(route, "path", None)
    return None


def _client_scope(credential):
    """The scope whose configured credential (>= 32 characters) equals this one, or None."""
    if not isinstance(credential, str) or not credential:
        return None
    found = None
    for scope, (env, _routes) in CLIENT_SCOPES.items():
        expected = _os.getenv(env, "")
        if len(expected) >= 32 and _hmac.compare_digest(credential.encode("utf-8"), expected.encode("utf-8")):
            found = scope
    return found


def _client_decision():
    """None when no client credential was sent; otherwise None to allow or (status, detail)."""
    credential, _tag = _request_client.get()
    if credential is None:
        return None
    scope = _client_scope(credential)
    if scope is None:
        return 401, "CLIENT_NOT_AUTHENTICATED"
    if _request_route.get() not in CLIENT_SCOPES[scope][1]:
        return 403, "CLIENT_SCOPE_DENIED"
    return None


def _loopback_mode() -> str:
    value = _os.getenv("LILITH_OS_TRUST_LOOPBACK", "")
    return "trusted" if value == "1" else "observe" if value == "observe" else "off"


def _observe_would_fail(status, detail) -> None:
    method, template = _request_route.get()
    _credential, tag = _request_client.get()
    record = {"event": "LOOPBACK_WOULD_FAIL", "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "method": method, "route": template or "UNMATCHED", "status": status, "detail": detail,
              "client_tag": tag if isinstance(tag, str) and _CLIENT_TAG.match(tag) else None}
    import sys as _sys
    print(json.dumps(record, sort_keys=True), file=_sys.stderr, flush=True)


def _loopback_allows(status, detail) -> bool:
    """Called only after the caller's credential failed. True when loopback trust lets the request through."""
    if _request_peer.get() not in ("127.0.0.1", "::1"):
        return False
    mode = _loopback_mode()
    if mode == "observe":
        _observe_would_fail(status, detail)
        return True
    return mode == "trusted"


def _trusted_local_caller() -> bool:
    """The on-host router. Off by default. A token adds nothing against a process that already runs as the same user and can read the database itself, and IAP arrives from its own range, never loopback."""
    return _loopback_mode() != "off" and _request_peer.get() in ("127.0.0.1", "::1")


def _write_auth_state() -> str:
    """enforced, open-acknowledged or refused. Anything unset or unknown is refused: a lost setting must not open writes."""
    mode = _os.getenv("LILITH_OS_WRITE_AUTH", "")
    if mode == "enforced":
        return "enforced" if len(_os.getenv("LILITH_OS_WRITE_TOKEN", "")) >= 32 else "refused"
    return "open-acknowledged" if mode == "open-acknowledged" else "refused"


def _require_write_auth(credential) -> None:
    """Fail-closed check for Goals, Tasks and Drafts writes. Runs before any DB access."""
    state = _write_auth_state()
    if state == "open-acknowledged":
        return
    if state == "refused":
        raise HTTPException(status_code=503, detail="WRITE_AUTH_UNCONFIGURED")
    if _request_client.get()[0] is not None:   # a scoped client is decided by its scope alone
        blocked = _client_decision()
        if blocked:
            raise HTTPException(status_code=blocked[0], detail=blocked[1])
        return
    if isinstance(credential, str) and _hmac.compare_digest(
        credential.encode("utf-8"), _os.getenv("LILITH_OS_WRITE_TOKEN", "").encode("utf-8")
    ):
        return
    if _loopback_allows(401, "WRITE_NOT_AUTHENTICATED"):
        return
    raise HTTPException(status_code=401, detail="WRITE_NOT_AUTHENTICATED")


# Owner-content reads. Deny by default: every GET is protected unless listed here, so a new route can't be left open by forgetting it.
_PUBLIC_READS = frozenset({"/health"})


def _read_auth_state() -> str:
    """Same three states as writes. Anything unset or unknown is refused: a lost setting must not open owner content."""
    mode = _os.getenv("LILITH_OS_READ_AUTH", "")
    if mode == "enforced":
        return "enforced" if len(_os.getenv("LILITH_OS_READ_TOKEN", "")) >= 32 else "refused"
    return "open-acknowledged" if mode == "open-acknowledged" else "refused"


def _read_auth_decision(path, credential, trust_local=True):
    """None to allow, or (status, detail). Pure, so it is tested without an HTTP client."""
    if path in _PUBLIC_READS:
        return None
    state = _read_auth_state()
    if state == "open-acknowledged":
        return None
    if state == "refused":
        return 503, "READ_AUTH_UNCONFIGURED"
    if trust_local and _request_client.get()[0] is not None:   # a scoped client is decided by its scope alone
        return _client_decision()
    if isinstance(credential, str) and _hmac.compare_digest(
        credential.encode("utf-8"), _os.getenv("LILITH_OS_READ_TOKEN", "").encode("utf-8")
    ):
        return None
    if trust_local and _loopback_allows(401, "READ_NOT_AUTHENTICATED"):
        return None
    return 401, "READ_NOT_AUTHENTICATED"


@app.middleware("http")
async def _owner_read_gate(request, call_next):
    _request_peer.set(request.client.host if request.client else None)
    scope = getattr(request, "scope", None) or {"type": "http", "method": request.method, "path": request.url.path,
                                                "root_path": ""}
    _request_route.set((request.method, _route_template(scope)))
    _request_client.set((request.headers.get(CLIENT_HEADER), request.headers.get(CLIENT_TAG_HEADER)))
    if request.method in ("GET", "HEAD"):
        if request.url.path in _LEARNING_READS:   # scoped: only the learning-read credential, never the general gate
            blocked = _learning_read_decision(request.headers.get(LEARNING_READ_HEADER))
        elif request.url.path in _CAREER_NOTIFY_READS:   # scoped: only the career-notify credential
            blocked = _career_notify_decision(request.headers.get(CAREER_NOTIFY_HEADER))
        else:
            blocked = _read_auth_decision(request.url.path, request.headers.get("x-lilith-os-read"))
        if blocked:
            return _JSONResponse(status_code=blocked[0], content={"detail": blocked[1]})
    return await call_next(request)


# ============================================================================
# LEARNING READS (Phase A3): background learning consumers read through the API
# ============================================================================
#
# The career learning worker and the commitment-outcome reading used to open lilith.db themselves. These two GET
# routes give them exactly the projections they read, behind their own credential:
#   * LILITH_OS_LEARNING_READ_TOKEN in header x-lilith-os-learning-read opens these two routes and nothing else;
#     the general read token, loopback trust and the open read mode do not open them;
#   * read-only connections (mode=ro, query_only); nothing is created or written;
#   * closed projections: career_events without confidence or payload, commitment goals without titles.
# Unset or short token: the routes refuse (503).

_LEARNING_READS = frozenset({"/learning/career-events", "/learning/commitments"})
LEARNING_READ_HEADER = "x-lilith-os-learning-read"
LEARNING_MAX_BATCH = 25                     # learning.MAX_BATCH_RECORDS
LEARNING_SOURCE_SCHEMA_VERSION = 1
# career_events as source version 1, including the columns this projection deliberately leaves out (learning.py).
LEARNING_CAREER_EVENTS_COLUMNS = (
    ("id", "INTEGER", 0, 1), ("event_type", "TEXT", 1, 0), ("entity_type", "TEXT", 1, 0),
    ("entity_id", "INTEGER", 0, 0), ("source", "TEXT", 0, 0), ("confidence", "REAL", 1, 0),
    ("payload_json", "TEXT", 0, 0), ("created_at", "TEXT", 1, 0), ("processed", "INTEGER", 1, 0),
)
LEARNING_COMMITMENT_TYPES = ("commitment.once", "commitment.routine")


def _learning_read_decision(credential):
    """None to allow, or (status, detail). Pure, so it is tested without an HTTP client."""
    expected = _os.getenv("LILITH_OS_LEARNING_READ_TOKEN", "")
    if len(expected) < 32:
        return 503, "LEARNING_READ_UNCONFIGURED"
    if not isinstance(credential, str) or not _hmac.compare_digest(credential.encode("utf-8"), expected.encode("utf-8")):
        return 401, "LEARNING_READ_NOT_AUTHENTICATED"
    return None


def _require_learning_read(credential) -> None:
    blocked = _learning_read_decision(credential)
    if blocked:
        raise HTTPException(status_code=blocked[0], detail=blocked[1])


def _learning_ro_conn():
    path = Path(DB)
    if not path.is_file():   # checked first, so mode=ro can never create the database
        raise HTTPException(status_code=503, detail="SOURCE_UNAVAILABLE")
    try:
        conn = sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro", uri=True, timeout=5.0)
        conn.execute("PRAGMA query_only = ON")
    except sqlite3.Error:
        raise HTTPException(status_code=503, detail="SOURCE_UNAVAILABLE")
    return conn


@app.get("/learning/career-events")
def learning_career_events(after: int = 0, limit: int = 10, x_lilith_os_learning_read: str = _Header(default=None)):
    """career_events after a cursor, as the closed six-field projection the learning worker reads."""
    _require_learning_read(x_lilith_os_learning_read)
    if isinstance(after, bool) or not isinstance(after, int) or after < 0:
        raise HTTPException(status_code=400, detail="INVALID_SOURCE_RECORD")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= LEARNING_MAX_BATCH:
        raise HTTPException(status_code=400, detail="SOURCE_TOO_LARGE")
    conn = _learning_ro_conn()
    try:
        schema = tuple((str(r[1]), str(r[2]).upper(), int(r[3]), int(r[5]))
                       for r in conn.execute("PRAGMA table_info(career_events)").fetchall())
        if schema != LEARNING_CAREER_EVENTS_COLUMNS:
            raise HTTPException(status_code=409, detail="SOURCE_SCHEMA_MISMATCH")
        idx = _cc_index(conn)
        if idx.empty:
            rows = conn.execute("SELECT id, event_type, entity_type, entity_id, source, created_at FROM career_events"
                                " WHERE id > ? ORDER BY id ASC LIMIT ?", (after, limit)).fetchall()
        else:
            # Owner-hidden applications and messages are not learned from (ADR-0017). Skipped rows are passed over
            # on the server, so a cursor never stalls on them.
            hidden = _cc_hidden_app_ids(conn, idx)
            rows, cursor = [], after
            while len(rows) < limit:
                batch = conn.execute("SELECT id, event_type, entity_type, entity_id, source, created_at, payload_json"
                                     " FROM career_events WHERE id > ? ORDER BY id ASC LIMIT ?",
                                     (cursor, 200)).fetchall()
                if not batch:
                    break
                for r in batch:
                    cursor = r[0]
                    try:
                        mid = (json.loads(r[6] or "{}") or {}).get("message_id")
                    except (ValueError, AttributeError):
                        mid = None
                    if r[3] in hidden or idx.message_hidden(mid):
                        continue
                    rows.append(r[:6])
                    if len(rows) == limit:
                        break
    except sqlite3.Error:
        raise HTTPException(status_code=503, detail="SOURCE_UNAVAILABLE")
    finally:
        conn.close()
    keys = ("id", "event_type", "entity_type", "entity_id", "source", "created_at")
    return {"sourceSchemaVersion": LEARNING_SOURCE_SCHEMA_VERSION, "rows": [dict(zip(keys, r)) for r in rows]}


@app.get("/learning/commitments")
def learning_commitments(x_lilith_os_learning_read: str = _Header(default=None)):
    """Commitment goals and their state transitions, for the E-7 reading. No titles or descriptions."""
    _require_learning_read(x_lilith_os_learning_read)
    conn = _learning_ro_conn()
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if not {"goal", "goal_trace"} <= tables:
            return {"goals": [], "traces": {}}
        goals = []
        for goal_type in LEARNING_COMMITMENT_TYPES:   # the same 200-per-type window the reading used through /os/goals
            goals += conn.execute("SELECT goal_id, type, lifecycle_state, created_at, target_json FROM goal"
                                  " WHERE type = ? ORDER BY created_at DESC LIMIT 200", (goal_type,)).fetchall()
        traces = {}
        ids = [g[0] for g in goals]
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            for gid, state, reason in conn.execute(
                    f"SELECT goal_id, new_state, reason FROM goal_trace WHERE goal_id IN ({','.join('?' * len(chunk))})"
                    " ORDER BY id", chunk):
                traces.setdefault(gid, []).append([state, reason])
    except sqlite3.Error:
        raise HTTPException(status_code=503, detail="SOURCE_UNAVAILABLE")
    finally:
        conn.close()

    def target(raw):
        try:
            value = json.loads(raw) if raw else None
        except ValueError:
            return None
        return {"id": value.get("id")} if isinstance(value, dict) and value.get("id") else None
    return {"goals": [{"goalId": g[0], "type": g[1], "lifecycleState": g[2], "createdAt": g[3], "target": target(g[4])}
                      for g in goals], "traces": traces}

# ============================================================================
# END LEARNING READS
# ============================================================================


def _require_capture_auth(credential) -> None:
    if not _capture_enabled():
        raise HTTPException(status_code=403, detail="CAPTURE_INACTIVE")
    expected = _os.getenv("LILITH_OS_OWNER_CAPTURE_TOKEN", "")
    if len(expected) < 32:
        raise HTTPException(status_code=503, detail="CAPTURE_CREDENTIAL_UNCONFIGURED")
    if not isinstance(credential, str) or not _hmac.compare_digest(
        credential.encode("utf-8"), expected.encode("utf-8")
    ):
        raise HTTPException(status_code=401, detail="CAPTURE_NOT_AUTHENTICATED")


def _capture_lock(session: str):
    with _capture_locks_guard:
        return _capture_locks.setdefault(session, _threading.Lock())


def _capture_refusal(exc) -> HTTPException:
    return HTTPException(status_code=_CAPTURE_REFUSAL_STATUS.get(exc.code, 409), detail=exc.code)


# F9-C hold-first: a durable FORGET intent (recorded by the governed Privacy FORGET runner before Privacy authorizes
# anything; removed only by root once Privacy proves the FORGET complete, or by an explicit operator cancel) refuses
# every conversation turn at once, before and while the gateway is being stopped. Only the file's existence is read.
# A host without the F9-C intent directory relays as before; one whose intent state cannot be read refuses.
_FORGET_INTENT_DEFAULT = "/var/lib/hermes-forget/intent/first-interaction.intent"


def _refuse_while_forget_pending() -> None:
    path = Path(_os.getenv("LILITH_FORGET_INTENT_PATH", _FORGET_INTENT_DEFAULT))
    unavailable = HTTPException(status_code=503, detail="FORGET_STATE_UNAVAILABLE")
    try:
        _os.lstat(path)
    except FileNotFoundError:
        for directory, installed in ((path.parent, True), (path.parent.parent, False)):
            try:
                _os.stat(directory)
            except FileNotFoundError:
                continue
            except OSError:
                raise unavailable
            if installed:
                return                                               # intent directory present: nothing pending
            raise unavailable                                        # F9-C host without its intent directory
        return                                                       # F9-C not installed on this host
    except OSError:
        raise unavailable
    raise HTTPException(status_code=503, detail="FORGET_HOLD_ACTIVE")


@app.post("/os/conversation")
def os_conversation(
    payload: dict = _Body(default=None),
    x_lilith_os_owner_capture: str = _Header(default=None),
    x_lilith_os_read: str = _Header(default=None),
):
    _refuse_while_forget_pending()
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    message = str(payload.get("message") or payload.get("text") or "").strip()
    session = str(
        payload.get("session") or payload.get("session_id") or "lilith-os"
    ).strip() or "lilith-os"
    if not message:
        raise HTTPException(status_code=400, detail="message is required")
    if session.startswith(_CAPTURE_PREFIX):
        return _captured_conversation(payload, message, session, x_lilith_os_owner_capture)
    blocked = _read_auth_decision("/os/conversation", x_lilith_os_read, trust_local=False)     # a turn returns owner context and spends the provider budget, so it is an owner read
    if blocked:
        raise HTTPException(status_code=blocked[0], detail=blocked[1])
    return _relay_conversation(message, session)


def _captured_conversation(payload, message, session, credential):
    """One OWNER turn and its LILITH reply, recorded exactly as relayed. Refused before relaying unless the request
    is authenticated, carries only {message, session} and the session is an open capture session."""
    _require_capture_auth(credential)
    if set(payload) != _CAPTURE_PAYLOAD_KEYS or payload.get("message") != message:
        raise HTTPException(status_code=400, detail="CAPTURE_PAYLOAD_INVALID")
    store = _capture_store()
    with _capture_lock(session):
        try:
            store.require_capturable(session)
        except CaptureRefused as exc:
            raise _capture_refusal(exc)
        owner_at = _capture_stamp(datetime.now(timezone.utc))
        try:
            relayed = _relay_conversation(message, session)
        except HTTPException as exc:
            # The console may still have kept this turn: the session can no longer be sealed.
            store.record_fault(session, f"RELAY_{exc.status_code}")
            raise
        lilith_at = _capture_stamp(datetime.now(timezone.utc))
        reply = relayed["reply"]
        try:
            store.record_exchange(session, owner_text=message, owner_at=owner_at,
                                  lilith_text=reply if isinstance(reply, str) else "", lilith_at=lilith_at)
        except CaptureRefused as exc:
            store.record_fault(session, exc.code)
            raise _capture_refusal(exc)
    return {**relayed, "session": session, "capture": {"state": "OPEN", "captured": True}}


@app.post("/os/conversation/evidence")
def os_conversation_evidence(
    payload: dict = _Body(default=None),
    x_lilith_os_owner_capture: str = _Header(default=None),
):
    """Open a capture session, seal it, or read its sealed transcript. Authenticated; never accepts memory."""
    _require_capture_auth(x_lilith_os_owner_capture)
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    action = payload.get("action")
    store = _capture_store()
    try:
        if action == "open" and set(payload) == {"action"}:
            return {"session": store.open_session(), "state": "OPEN", "firstMemoryAccepted": False}
        session = payload.get("session")
        if set(payload) != {"action", "session"} or not isinstance(session, str):
            raise HTTPException(status_code=400, detail="EVIDENCE_REQUEST_INVALID")
        if action == "seal":
            with _capture_lock(session):
                return store.seal(session)
        if action == "transcript":
            data = store.sealed_transcript(session)
            if data is None:
                raise HTTPException(status_code=404, detail="EVIDENCE_UNKNOWN")
            return {**store.evidence(session), "transcript": data.decode("utf-8")}
    except CaptureRefused as exc:
        raise _capture_refusal(exc)
    raise HTTPException(status_code=400, detail="EVIDENCE_REQUEST_INVALID")


def _relay_conversation(message, session):
    _refuse_while_forget_pending()
    port = _hermes_env("LILITH_OS_PORT", "9901")
    token = _hermes_env("LILITH_OS_TOKEN", "")
    url = f"http://127.0.0.1:{port}/"
    body = json.dumps({"message": message, "session": session}).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-LILITH-OS-Token"] = token

    req = _urlreq.Request(url, data=body, headers=headers, method="POST")
    try:
        with _urlreq.urlopen(req, timeout=175) as resp:
            data = json.loads(resp.read().decode("utf-8") or "{}")
    except _urlerr.HTTPError as exc:
        detail = "conversation error"
        try:
            detail = json.loads(exc.read().decode("utf-8")).get("error", detail)
        except Exception:
            pass
        code = 504 if getattr(exc, "code", 0) == 504 else 502
        raise HTTPException(status_code=code, detail=detail)
    except Exception:
        raise HTTPException(
            status_code=502, detail="LILITH conversation console unreachable"
        )

    return {
        "reply": data.get("reply", ""),
        "session": data.get("session", session),
        "state": data.get("state"),
    }


# ─────────────────────────────────────────────────────────────────────────
# LILITH OS durable Task Store  (Cognitive Core V2 — Vertical Slice 3)
#
# Backend-authoritative persistence for RealCommandCore task records. Storage
# is the existing SQLite lilith.db: a dedicated `tasks` table holding the
# canonical (already client-minimized) CoreTaskRecord as JSON, plus indexed
# columns, a monotonic `revision` for optimistic concurrency, and
# `last_operation_id` for idempotent replay. Read-only career/system/meeting
# /memory endpoints above are untouched. No secrets are stored or logged —
# the client persists only summarized context + evidence references.
# ─────────────────────────────────────────────────────────────────────────

TASK_SCHEMA_VERSION = 1

_TASK_STATUSES = {
    "created", "assembling_context", "planning", "capability_check", "running",
    "verifying", "cancel_requested", "succeeded", "partial", "failed",
    "cancelled", "blocked", "waiting_for_approval",
}
_TERMINAL_STATUSES = {"succeeded", "partial", "failed", "cancelled"}
_APPROVAL_STATES = {"not_required", "required", "approved", "denied", "expired"}
_MAX_RECORD_BYTES = 256 * 1024
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def _task_log(op, **fields):
    """Structured, secret-free observability line (captured by journald)."""
    try:
        print("lilith.tasks " + json.dumps({"op": op, **fields},
                                            separators=(",", ":")), flush=True)
    except Exception:
        pass


def _tasks_db():
    """Open the shared DB and ensure the tasks schema exists (idempotent)."""
    conn = db()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS tasks (
            task_id           TEXT PRIMARY KEY,
            schema_version    INTEGER NOT NULL,
            revision          INTEGER NOT NULL,
            source            TEXT NOT NULL,
            kind              TEXT,
            status            TEXT NOT NULL,
            title             TEXT,
            created_at        INTEGER NOT NULL,
            updated_at        INTEGER NOT NULL,
            ended_at          INTEGER,
            last_operation_id TEXT,
            record_json       TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_created ON tasks(created_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_kind ON tasks(kind)")
    conn.commit()
    return conn


def _row_to_task(row):
    rec = json.loads(row["record_json"])
    # Columns are authoritative for these two fields (guard against blob drift).
    rec["revision"] = row["revision"]
    rec["schemaVersion"] = row["schema_version"]
    return rec


def _validate_record(rec):
    if not isinstance(rec, dict):
        raise HTTPException(status_code=400, detail="record must be a JSON object")
    tid = rec.get("taskId")
    if not isinstance(tid, str) or not _TASK_ID_RE.match(tid):
        raise HTTPException(status_code=400, detail="invalid taskId")
    sv = rec.get("schemaVersion", TASK_SCHEMA_VERSION)
    if not isinstance(sv, int) or sv < 1:
        raise HTTPException(status_code=422, detail="invalid schemaVersion")
    if sv > TASK_SCHEMA_VERSION:
        # Unknown newer version must fail safely, never be silently accepted.
        raise HTTPException(status_code=422,
                            detail="unsupported schemaVersion %s" % sv)
    status = rec.get("status")
    if status not in _TASK_STATUSES:
        raise HTTPException(status_code=422, detail="invalid status")
    if rec.get("approvalState", "not_required") not in _APPROVAL_STATES:
        raise HTTPException(status_code=422, detail="invalid approvalState")
    for k in ("createdAt", "updatedAt"):
        if not isinstance(rec.get(k), (int, float)):
            raise HTTPException(status_code=422, detail="invalid %s" % k)
    return tid, sv, status


def _serialize(rec, revision, sv):
    rec["revision"] = revision
    rec["schemaVersion"] = sv
    blob = json.dumps(rec, separators=(",", ":"))
    if len(blob.encode("utf-8")) > _MAX_RECORD_BYTES:
        raise HTTPException(status_code=413, detail="record too large")
    return blob


def _transition_ok(old_status, old_attempt, new_status, new_attempt):
    """Reject terminal→active regressions unless it is an explicit new attempt
    (a retry bumps attemptCount, which is the only legal path back to active)."""
    if old_status in _TERMINAL_STATUSES and new_status not in _TERMINAL_STATUSES:
        return new_attempt > old_attempt
    return True


@app.post("/os/tasks")
def create_task(payload: dict = _Body(default=None), x_lilith_os_write: str = _Header(default=None)):
    _require_write_auth(x_lilith_os_write)
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    record = payload.get("record", payload)
    operation_id = payload.get("operationId")
    tid, sv, status = _validate_record(record)
    conn = _tasks_db()
    try:
        existing = conn.execute(
            "SELECT * FROM tasks WHERE task_id=?", (tid,)).fetchone()
        if existing is not None:
            # Idempotent create: return the existing row, never a duplicate.
            _task_log("create.idempotent", taskId=tid, revision=existing["revision"])
            return {"task": _row_to_task(existing),
                    "revision": existing["revision"], "created": False}
        blob = _serialize(record, 1, sv)
        conn.execute(
            "INSERT INTO tasks (task_id, schema_version, revision, source, kind, "
            "status, title, created_at, updated_at, ended_at, last_operation_id, "
            "record_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, sv, 1, record.get("source", "core"), record.get("scope"),
             status, record.get("title"), int(record["createdAt"]),
             int(record["updatedAt"]), record.get("endedAt"), operation_id, blob),
        )
        conn.commit()
        stored = conn.execute(
            "SELECT * FROM tasks WHERE task_id=?", (tid,)).fetchone()
        _task_log("create", taskId=tid, revision=1, status=status)
        return {"task": _row_to_task(stored), "revision": 1, "created": True}
    finally:
        conn.close()


@app.get("/os/tasks")
def list_tasks(limit: int = 50, status: str = None, kind: str = None):
    limit = max(1, min(int(limit or 50), 200))
    q = "SELECT * FROM tasks"
    clauses, args = [], []
    if status:
        clauses.append("status=?"); args.append(status)
    if kind:
        clauses.append("kind=?"); args.append(kind)
    if clauses:
        q += " WHERE " + " AND ".join(clauses)
    q += " ORDER BY created_at DESC LIMIT ?"
    args.append(limit)
    conn = _tasks_db()
    try:
        rows = conn.execute(q, args).fetchall()
        return {"tasks": [_row_to_task(r) for r in rows], "count": len(rows),
                "schemaVersion": TASK_SCHEMA_VERSION}
    finally:
        conn.close()


@app.get("/os/tasks/{task_id}")
def get_task(task_id: str):
    if not _TASK_ID_RE.match(task_id or ""):
        raise HTTPException(status_code=400, detail="invalid taskId")
    conn = _tasks_db()
    try:
        row = conn.execute(
            "SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="task not found")
        return {"task": _row_to_task(row), "revision": row["revision"]}
    finally:
        conn.close()


@app.patch("/os/tasks/{task_id}")
def update_task(task_id: str, payload: dict = _Body(default=None), x_lilith_os_write: str = _Header(default=None)):
    _require_write_auth(x_lilith_os_write)
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    record = payload.get("record", payload)
    expected_revision = payload.get("expectedRevision")
    operation_id = payload.get("operationId")
    if not _TASK_ID_RE.match(task_id or ""):
        raise HTTPException(status_code=400, detail="invalid taskId")
    if not isinstance(record, dict):
        raise HTTPException(status_code=400, detail="record must be a JSON object")
    if record.get("taskId") not in (None, task_id):
        raise HTTPException(status_code=400, detail="taskId mismatch")
    record["taskId"] = task_id
    tid, sv, status = _validate_record(record)
    conn = _tasks_db()
    try:
        existing = conn.execute(
            "SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if existing is None:
            raise HTTPException(status_code=404, detail="task not found")
        # Idempotent replay: the same operationId already applied → no-op.
        if operation_id and existing["last_operation_id"] == operation_id:
            _task_log("update.replay", taskId=task_id, revision=existing["revision"],
                      operationId=operation_id)
            return {"task": _row_to_task(existing),
                    "revision": existing["revision"], "applied": False}
        if expected_revision is not None and expected_revision != existing["revision"]:
            _task_log("update.conflict", taskId=task_id,
                      expected=expected_revision, actual=existing["revision"])
            raise HTTPException(status_code=409, detail={
                "error": "revision_conflict",
                "current": _row_to_task(existing),
                "revision": existing["revision"]})
        old_rec = json.loads(existing["record_json"])
        old_attempt = int(old_rec.get("attemptCount") or 0)
        new_attempt = int(record.get("attemptCount") or 0)
        if not _transition_ok(existing["status"], old_attempt, status, new_attempt):
            _task_log("update.illegal_transition", taskId=task_id,
                      **{"from": existing["status"], "to": status})
            raise HTTPException(status_code=409, detail={
                "error": "illegal_transition",
                "from": existing["status"], "to": status})
        new_rev = existing["revision"] + 1
        blob = _serialize(record, new_rev, sv)
        # Atomic optimistic-concurrency guard: the UPDATE only lands if the
        # revision is still the one we read, so a concurrent writer loses.
        guard = expected_revision if expected_revision is not None else existing["revision"]
        cur = conn.execute(
            "UPDATE tasks SET schema_version=?, revision=?, kind=?, status=?, "
            "title=?, updated_at=?, ended_at=?, last_operation_id=?, record_json=? "
            "WHERE task_id=? AND revision=?",
            (sv, new_rev, record.get("scope"), status, record.get("title"),
             int(record["updatedAt"]), record.get("endedAt"),
             operation_id or existing["last_operation_id"], blob, task_id, guard),
        )
        if cur.rowcount == 0:
            conn.rollback()
            fresh = conn.execute(
                "SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            _task_log("update.conflict.race", taskId=task_id, actual=fresh["revision"])
            raise HTTPException(status_code=409, detail={
                "error": "revision_conflict",
                "current": _row_to_task(fresh), "revision": fresh["revision"]})
        conn.commit()
        stored = conn.execute(
            "SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        _task_log("update", taskId=task_id, revision=new_rev, status=status)
        return {"task": _row_to_task(stored), "revision": new_rev, "applied": True}
    finally:
        conn.close()


# ──────────────────────────────────────────────────────────────────────────
# Follow-up drafts — Cognitive Core V2 Slice 4 (approval-gated internal write)
# An UNSENT internal draft record only. Nothing is emailed or sent anywhere.
# Reversible (soft-discard). Idempotent create keyed by idempotency_key.
# ──────────────────────────────────────────────────────────────────────────

import hashlib as _hashlib

DRAFT_SCHEMA_VERSION = 1
_DRAFT_KINDS = {"career_followup", "career_note"}
_DRAFT_STATUSES = {"created", "discarded"}
_DRAFT_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_IDEMPOTENCY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,200}$")
_MAX_DRAFT_BYTES = 64 * 1024


def _draft_log(op, **fields):
    """Structured, secret-free observability line (captured by journald)."""
    try:
        print("lilith.drafts " + json.dumps({"op": op, **fields},
                                             separators=(",", ":")), flush=True)
    except Exception:
        pass


def _drafts_db():
    """Open the shared DB and ensure the drafts schema exists (idempotent)."""
    conn = db()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS drafts (
            draft_id        TEXT PRIMARY KEY,
            schema_version  INTEGER NOT NULL,
            kind            TEXT NOT NULL,
            status          TEXT NOT NULL,
            target_type     TEXT NOT NULL,
            target_id       TEXT NOT NULL,
            subject         TEXT,
            body            TEXT NOT NULL,
            content_hash    TEXT NOT NULL,
            idempotency_key TEXT NOT NULL UNIQUE,
            task_id         TEXT,
            step_id         TEXT,
            created_at      INTEGER NOT NULL,
            updated_at      INTEGER NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_drafts_target ON drafts(target_type, target_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_drafts_task ON drafts(task_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_drafts_created ON drafts(created_at)")
    conn.commit()
    return conn


def _content_hash(subject, body):
    canonical = (subject or "") + "\n\n" + (body or "")
    return _hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _row_to_draft(row):
    return {
        "draftId": row["draft_id"],
        "schemaVersion": row["schema_version"],
        "kind": row["kind"],
        "status": row["status"],
        "target": {"type": row["target_type"], "id": row["target_id"]},
        "subject": row["subject"],
        "body": row["body"],
        "contentHash": row["content_hash"],
        "idempotencyKey": row["idempotency_key"],
        "taskId": row["task_id"],
        "stepId": row["step_id"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }


@app.post("/os/drafts")
def create_draft(payload: dict = _Body(default=None), x_lilith_os_write: str = _Header(default=None)):
    _require_write_auth(x_lilith_os_write)
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    draft_id = payload.get("draftId")
    idem = payload.get("idempotencyKey")
    kind = payload.get("kind", "career_followup")
    target = payload.get("target") or {}
    target_type = (target.get("type") if isinstance(target, dict) else None) or "application"
    target_id = target.get("id") if isinstance(target, dict) else None
    subject = payload.get("subject")
    body = payload.get("body")
    task_id = payload.get("taskId")
    step_id = payload.get("stepId")
    sv = payload.get("schemaVersion", DRAFT_SCHEMA_VERSION)
    if not isinstance(sv, int) or sv < 1:
        raise HTTPException(status_code=422, detail="invalid schemaVersion")
    if sv > DRAFT_SCHEMA_VERSION:
        raise HTTPException(status_code=422, detail="unsupported schemaVersion %s" % sv)
    if not isinstance(draft_id, str) or not _DRAFT_ID_RE.match(draft_id):
        raise HTTPException(status_code=400, detail="invalid draftId")
    if not isinstance(idem, str) or not _IDEMPOTENCY_RE.match(idem):
        raise HTTPException(status_code=400, detail="invalid idempotencyKey")
    if kind not in _DRAFT_KINDS:
        raise HTTPException(status_code=422, detail="invalid kind")
    if not isinstance(target_id, (str, int)) or str(target_id) == "":
        raise HTTPException(status_code=400, detail="invalid target id")
    target_id = str(target_id)
    if not isinstance(body, str) or not body.strip():
        raise HTTPException(status_code=400, detail="body required")
    if subject is not None and not isinstance(subject, str):
        raise HTTPException(status_code=400, detail="invalid subject")
    if len(body.encode("utf-8")) > _MAX_DRAFT_BYTES:
        raise HTTPException(status_code=413, detail="draft too large")
    chash = _content_hash(subject, body)
    now = int(_now_utc().timestamp() * 1000)
    conn = _drafts_db()
    try:
        # Idempotent create: dedupe on idempotency_key first — retry and
        # duplicate-approval both return the SAME row, never a second draft.
        existing = conn.execute(
            "SELECT * FROM drafts WHERE idempotency_key=?", (idem,)).fetchone()
        if existing is not None:
            _draft_log("create.idempotent", draftId=existing["draft_id"], idem=idem)
            return {"draft": _row_to_draft(existing), "created": False}
        # A different payload reusing an existing draftId is a hard conflict.
        clash = conn.execute(
            "SELECT draft_id FROM drafts WHERE draft_id=?", (draft_id,)).fetchone()
        if clash is not None:
            raise HTTPException(status_code=409, detail={"error": "draft_id_exists"})
        conn.execute(
            "INSERT INTO drafts (draft_id, schema_version, kind, status, target_type, "
            "target_id, subject, body, content_hash, idempotency_key, task_id, step_id, "
            "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (draft_id, sv, kind, "created", target_type, target_id, subject, body,
             chash, idem, task_id, step_id, now, now),
        )
        conn.commit()
        stored = conn.execute(
            "SELECT * FROM drafts WHERE draft_id=?", (draft_id,)).fetchone()
        _draft_log("create", draftId=draft_id, target=target_id, idem=idem,
                   hash=chash[:12])
        return {"draft": _row_to_draft(stored), "created": True}
    finally:
        conn.close()


@app.get("/os/drafts")
def list_drafts(limit: int = 50, target_id: str = None, task_id: str = None,
                idempotency_key: str = None):
    limit = max(1, min(int(limit or 50), 200))
    q = "SELECT * FROM drafts"
    clauses, args = [], []
    if target_id:
        clauses.append("target_id=?"); args.append(str(target_id))
    if task_id:
        clauses.append("task_id=?"); args.append(task_id)
    if idempotency_key:
        clauses.append("idempotency_key=?"); args.append(idempotency_key)
    if clauses:
        q += " WHERE " + " AND ".join(clauses)
    q += " ORDER BY created_at DESC LIMIT ?"
    args.append(limit)
    conn = _drafts_db()
    try:
        rows = conn.execute(q, args).fetchall()
        return {"drafts": [_row_to_draft(r) for r in rows], "count": len(rows),
                "schemaVersion": DRAFT_SCHEMA_VERSION}
    finally:
        conn.close()


@app.get("/os/drafts/{draft_id}")
def get_draft(draft_id: str):
    if not _DRAFT_ID_RE.match(draft_id or ""):
        raise HTTPException(status_code=400, detail="invalid draftId")
    conn = _drafts_db()
    try:
        row = conn.execute(
            "SELECT * FROM drafts WHERE draft_id=?", (draft_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="draft not found")
        return {"draft": _row_to_draft(row)}
    finally:
        conn.close()


@app.delete("/os/drafts/{draft_id}")
def discard_draft(draft_id: str, x_lilith_os_write: str = _Header(default=None)):
    _require_write_auth(x_lilith_os_write)
    # Reversibility: soft-discard keeps the audit row but flips status.
    if not _DRAFT_ID_RE.match(draft_id or ""):
        raise HTTPException(status_code=400, detail="invalid draftId")
    now = int(_now_utc().timestamp() * 1000)
    conn = _drafts_db()
    try:
        row = conn.execute(
            "SELECT * FROM drafts WHERE draft_id=?", (draft_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="draft not found")
        conn.execute(
            "UPDATE drafts SET status='discarded', updated_at=? WHERE draft_id=?",
            (now, draft_id))
        conn.commit()
        stored = conn.execute(
            "SELECT * FROM drafts WHERE draft_id=?", (draft_id,)).fetchone()
        _draft_log("discard", draftId=draft_id)
        return {"draft": _row_to_draft(stored)}
    finally:
        conn.close()


# ============================================================================
# BEGIN SLICE 7 — WORLD MODEL + WORKING MEMORY (Phase B)  [additive; append-only]
# Uses existing module globals: app, DB, db, sqlite3, json, datetime, timezone,
# HTTPException. No changes to Slice 1-6 code above this marker.
# ============================================================================

WORLD_SCHEMA_VERSION = 1

_WORLD_EPISTEMIC = ("OBSERVED", "USER_ASSERTED", "INFERRED", "VERIFIED")
_EPI_RANK = {"INFERRED": 1, "OBSERVED": 2, "USER_ASSERTED": 2, "VERIFIED": 3}
_EPI_BASE = {"VERIFIED": 0.98, "OBSERVED": 0.80, "USER_ASSERTED": 0.80, "INFERRED": 0.45}
_EPI_WEIGHT = {"VERIFIED": 1.0, "OBSERVED": 0.7, "USER_ASSERTED": 0.7, "INFERRED": 0.4}
_LIFECYCLE_WEIGHT = {"ACTIVE": 1.0, "CONFLICTED": 0.6, "STALE": 0.4, "SUPERSEDED": 0.0}
_ACTIVE_CONFIDENCE_FLOOR = 0.15
_DEFAULT_WORKING_CAPACITY = 12
_world_schema_ready = False


def _wm_now():
    return datetime.now(timezone.utc).isoformat()


def _world_key(entity_type, entity_id, predicate):
    return "%s:%s:%s" % (entity_type, entity_id, predicate)


def _ensure_world_schema(conn):
    """Idempotent inline bootstrap — production has no migration runner."""
    global _world_schema_ready
    if _world_schema_ready:
        return
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS world_belief (
          key TEXT PRIMARY KEY, entity_type TEXT NOT NULL, entity_id TEXT NOT NULL,
          predicate TEXT NOT NULL, value_json TEXT NOT NULL,
          lifecycle_state TEXT NOT NULL, epistemic_state TEXT NOT NULL,
          confidence REAL NOT NULL, confidence_tier TEXT NOT NULL, confidence_basis TEXT NOT NULL,
          observed_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
          expires_at TEXT, revision INTEGER NOT NULL DEFAULT 1);
        CREATE INDEX IF NOT EXISTS ix_world_belief_entity ON world_belief(entity_type, entity_id);
        CREATE INDEX IF NOT EXISTS ix_world_belief_lifecycle ON world_belief(lifecycle_state);
        CREATE TABLE IF NOT EXISTS world_belief_evidence (
          id INTEGER PRIMARY KEY AUTOINCREMENT, belief_key TEXT NOT NULL,
          source_class TEXT NOT NULL, source_id TEXT, source_type TEXT, correlation_id TEXT,
          value_json TEXT NOT NULL, epistemic_state TEXT NOT NULL, confidence REAL NOT NULL,
          observed_at TEXT, ingested_at TEXT NOT NULL, origin_ref TEXT, content_hash TEXT,
          note TEXT, superseded INTEGER NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS ix_world_evidence_key ON world_belief_evidence(belief_key, ingested_at);
        CREATE TABLE IF NOT EXISTS world_belief_conflict (
          belief_key TEXT NOT NULL, conflict_ref TEXT NOT NULL, detected_at TEXT NOT NULL,
          reason TEXT NOT NULL, resolved_at TEXT, PRIMARY KEY (belief_key, conflict_ref));
        CREATE TABLE IF NOT EXISTS world_belief_trace (
          id INTEGER PRIMARY KEY AUTOINCREMENT, correlation_id TEXT NOT NULL,
          belief_key TEXT NOT NULL, at TEXT NOT NULL, prev_lifecycle TEXT,
          new_lifecycle TEXT NOT NULL, prev_epistemic TEXT, new_epistemic TEXT NOT NULL,
          confidence REAL NOT NULL, confidence_basis TEXT NOT NULL, source_class TEXT NOT NULL,
          reconciliation_reason TEXT NOT NULL, superseded_keys TEXT, conflict_keys TEXT);
        CREATE INDEX IF NOT EXISTS ix_world_trace_key ON world_belief_trace(belief_key, at);
        CREATE INDEX IF NOT EXISTS ix_world_trace_corr ON world_belief_trace(correlation_id);
        CREATE TABLE IF NOT EXISTS world_working_seed (
          session_id TEXT PRIMARY KEY, task_id TEXT, focus_json TEXT,
          capacity INTEGER NOT NULL DEFAULT 12, updated_at TEXT NOT NULL);
        """
    )
    conn.commit()
    _world_schema_ready = True


def _world_ro_conn():
    """Read-only connection (mode=ro + busy_timeout) — safe under rollback journal."""
    conn = sqlite3.connect("file:" + str(DB) + "?mode=ro", uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=2000")
    except sqlite3.OperationalError:
        pass
    return conn


def _world_confidence(epistemic, corroborations, lifecycle):
    """Explainable, rule-derived confidence (spec S7). Returns (value, tier, basis)."""
    base = _EPI_BASE.get(epistemic, 0.45)
    basis = epistemic.lower()
    adj = 0.0
    if corroborations > 0:
        adj += min(0.15, 0.05 * corroborations)
        basis = "%s+%dcorrob" % (epistemic.lower(), corroborations)
    if lifecycle == "CONFLICTED":
        adj -= 0.20
        basis = "conflicted_penalty"
    elif lifecycle == "STALE":
        adj -= 0.15
        basis = "stale_penalty"
    val = max(0.0, min(1.0, base + adj))
    tier = ("high" if val >= 0.80 else "medium" if val >= 0.55
            else "low" if val >= _ACTIVE_CONFIDENCE_FLOOR else "unknown")
    return round(val, 4), tier, basis


def _world_trace(conn, corr, key, at, prev_life, new_life, prev_epi, new_epi,
                 conf, basis, source_class, reason, superseded=None, conflict=None):
    conn.execute(
        "INSERT INTO world_belief_trace (correlation_id, belief_key, at, prev_lifecycle,"
        " new_lifecycle, prev_epistemic, new_epistemic, confidence, confidence_basis,"
        " source_class, reconciliation_reason, superseded_keys, conflict_keys)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (corr, key, at, prev_life, new_life, prev_epi, new_epi, conf, basis,
         source_class, reason, json.dumps(superseded or []), json.dumps(conflict or [])),
    )


def _world_reconcile(conn, entity_type, entity_id, predicate, value, epistemic,
                     source_class, source_id=None, source_type=None,
                     correlation_id=None, observed_at=None, origin_ref=None,
                     note=None, expires_at=None):
    """Deterministic reconciliation R0-R8. INTERNAL ONLY (no HTTP surface)."""
    if epistemic not in _WORLD_EPISTEMIC:
        raise ValueError("bad epistemic state")
    _ensure_world_schema(conn)
    key = _world_key(entity_type, str(entity_id), predicate)
    now = _wm_now()
    corr = correlation_id or ("wm_" + now)
    vjson = json.dumps(value, sort_keys=True, ensure_ascii=False)

    conn.execute(
        "INSERT INTO world_belief_evidence (belief_key, source_class, source_id, source_type,"
        " correlation_id, value_json, epistemic_state, confidence, observed_at, ingested_at,"
        " origin_ref, note, superseded) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0)",
        (key, source_class, source_id, source_type, corr, vjson, epistemic,
         _EPI_BASE.get(epistemic, 0.45), observed_at, now, origin_ref, note),
    )
    row = conn.execute("SELECT * FROM world_belief WHERE key=?", (key,)).fetchone()

    # Owner corrections govern new career evidence before any rule (ADR-0017 D-9): a retracted or hidden belief is not
    # revived, a disputed one stays disputed, and evidence contradicting an owner confirmation becomes a conflict.
    if entity_type == "career.application" and source_class not in ("OWNER_CONFIRMATION", "CORRECTED_PROJECTION"):
        hold = _cc_hold(conn, str(entity_id), predicate, vjson)
        if hold is not None:
            result = _cc_held(conn, hold, key, corr, now, source_class, epistemic, row)
            conn.commit()
            return result

    # R0 — no current belief
    if row is None:
        conf, tier, basis = _world_confidence(epistemic, 0, "ACTIVE")
        conn.execute(
            "INSERT INTO world_belief (key, entity_type, entity_id, predicate, value_json,"
            " lifecycle_state, epistemic_state, confidence, confidence_tier, confidence_basis,"
            " observed_at, created_at, updated_at, expires_at, revision)"
            " VALUES (?,?,?,?,?, 'ACTIVE', ?,?,?,?,?,?,?,?, 1)",
            (key, entity_type, str(entity_id), predicate, vjson, epistemic, conf, tier,
             basis, observed_at, now, now, expires_at),
        )
        _world_trace(conn, corr, key, now, None, "ACTIVE", None, epistemic, conf, basis,
                     source_class, "first_evidence")
        conn.commit()
        return {"key": key, "action": "created", "revision": 1, "reason": "first_evidence"}

    cur_life, cur_epi, cur_val, rev = (row["lifecycle_state"], row["epistemic_state"],
                                       row["value_json"], row["revision"])
    new_rank, cur_rank = _EPI_RANK[epistemic], _EPI_RANK.get(cur_epi, 1)

    # R1 — identical value: idempotent corroboration
    if vjson == cur_val:
        corrob = conn.execute(
            "SELECT COUNT(*) c FROM world_belief_evidence WHERE belief_key=? AND value_json=?",
            (key, vjson)).fetchone()["c"] - 1
        # Repetition never clears an owner conflict (EP-8, ADR-0017 D-9): only the owner resolves those.
        owner_open = conn.execute("SELECT 1 FROM world_belief_conflict WHERE belief_key=? AND resolved_at IS NULL"
                                  " AND reason LIKE 'owner_%' LIMIT 1", (key,)).fetchone() is not None
        life = ("ACTIVE" if cur_life in ("STALE", "CONFLICTED") and not owner_open else cur_life)
        eff_epi = epistemic if new_rank >= cur_rank else cur_epi
        conf, tier, basis = _world_confidence(eff_epi, corrob, life)
        conn.execute("UPDATE world_belief SET lifecycle_state=?, epistemic_state=?, confidence=?,"
                     " confidence_tier=?, confidence_basis=?, updated_at=? WHERE key=?",
                     (life, eff_epi, conf, tier, basis, now, key))
        if life != cur_life:
            conn.execute("UPDATE world_belief_conflict SET resolved_at=? WHERE belief_key=?"
                         " AND resolved_at IS NULL AND reason NOT LIKE 'owner_%'", (now, key))
        _world_trace(conn, corr, key, now, cur_life, life, cur_epi, eff_epi, conf, basis,
                     source_class, "idempotent_corroboration")
        conn.commit()
        return {"key": key, "action": "updated" if life != cur_life else "noop",
                "revision": rev, "reason": "idempotent_corroboration"}

    # R2 — new higher authority supersedes
    if new_rank > cur_rank:
        conn.execute("UPDATE world_belief_evidence SET superseded=1 WHERE belief_key=? AND id <"
                     " (SELECT MAX(id) FROM world_belief_evidence WHERE belief_key=?)", (key, key))
        rev += 1
        conf, tier, basis = _world_confidence(epistemic, 0, "ACTIVE")
        reason = ("verified_outranks_%s" % cur_epi.lower() if epistemic == "VERIFIED"
                  else "higher_authority_supersedes")
        conn.execute("UPDATE world_belief SET value_json=?, lifecycle_state='ACTIVE',"
                     " epistemic_state=?, confidence=?, confidence_tier=?, confidence_basis=?,"
                     " observed_at=?, updated_at=?, expires_at=?, revision=? WHERE key=?",
                     (vjson, epistemic, conf, tier, basis, observed_at, now, expires_at, rev, key))
        conn.execute("UPDATE world_belief_conflict SET resolved_at=? WHERE belief_key=?"
                     " AND resolved_at IS NULL AND reason NOT LIKE 'owner_%'", (now, key))
        _world_trace(conn, corr, key, now, cur_life, "ACTIVE", cur_epi, epistemic, conf, basis,
                     source_class, reason, superseded=[key])
        conn.commit()
        return {"key": key, "action": "superseded", "revision": rev, "reason": reason}

    # R5 — new lower authority, disagreeing: current stands; keep evidence (superseded)
    if new_rank < cur_rank:
        conn.execute("UPDATE world_belief_evidence SET superseded=1 WHERE belief_key=? AND"
                     " value_json=?", (key, vjson))
        _world_trace(conn, corr, key, now, cur_life, cur_life, cur_epi, cur_epi,
                     row["confidence"], row["confidence_basis"], source_class,
                     "lower_authority_ignored_kept")
        conn.commit()
        return {"key": key, "action": "noop", "revision": rev, "reason": "lower_authority_ignored_kept"}

    # equal authority, differing value
    # R3 — newer comparable observation supersedes (recency ONLY at equal authority)
    if observed_at and (row["observed_at"] is None or observed_at > row["observed_at"]):
        rev += 1
        conf, tier, basis = _world_confidence(epistemic, 0, "ACTIVE")
        conn.execute("UPDATE world_belief SET value_json=?, lifecycle_state='ACTIVE',"
                     " epistemic_state=?, confidence=?, confidence_tier=?, confidence_basis=?,"
                     " observed_at=?, updated_at=?, revision=? WHERE key=?",
                     (vjson, epistemic, conf, tier, basis, observed_at, now, rev, key))
        _world_trace(conn, corr, key, now, cur_life, "ACTIVE", cur_epi, epistemic, conf, basis,
                     source_class, "newer_comparable_supersedes", superseded=[key])
        conn.commit()
        return {"key": key, "action": "superseded", "revision": rev, "reason": "newer_comparable_supersedes"}

    # R4 — equal authority, disagreeing, not clearly newer -> CONFLICTED (retain both)
    rev += 1
    conf, tier, basis = _world_confidence(cur_epi, 0, "CONFLICTED")
    conn.execute("UPDATE world_belief SET lifecycle_state='CONFLICTED', confidence=?,"
                 " confidence_tier=?, confidence_basis=?, updated_at=?, revision=? WHERE key=?",
                 (conf, tier, basis, now, rev, key))
    conn.execute("INSERT OR IGNORE INTO world_belief_conflict (belief_key, conflict_ref,"
                 " detected_at, reason) VALUES (?,?,?, 'equal_authority_disagree')",
                 (key, "evidence:" + now, now))
    _world_trace(conn, corr, key, now, cur_life, "CONFLICTED", cur_epi, cur_epi, conf, basis,
                 source_class, "equal_authority_disagree", conflict=[key])
    conn.commit()
    return {"key": key, "action": "conflicted", "revision": rev, "reason": "equal_authority_disagree"}


# ---- Controlled ingestion boundary (INTERNAL functions; NO generic setBelief) ----
# R7 (source unavailable) and R8 (unknown) are enforced HERE: never call reconcile
# with a None/empty value from a failed/absent source.

def submit_observation(entity_type, entity_id, predicate, value,
                       source_class="LIVE_CONNECTOR", conn=None, **kw):
    if value is None:  # R7 — emptiness is never evidence of a value
        return {"key": _world_key(entity_type, str(entity_id), predicate),
                "action": "noop", "reason": "source_unavailable_noop"}
    own = conn is None
    conn = conn or db()
    try:
        return _world_reconcile(conn, entity_type, entity_id, predicate, value, "OBSERVED",
                                source_class, **kw)
    finally:
        if own:
            conn.close()


def submit_user_assertion(entity_type, entity_id, predicate, value, conn=None, **kw):
    own = conn is None
    conn = conn or db()
    try:
        return _world_reconcile(conn, entity_type, entity_id, predicate, value,
                                "USER_ASSERTED", "USER", **kw)
    finally:
        if own:
            conn.close()


def submit_inference_candidate(entity_type, entity_id, predicate, value, basis=None,
                               conn=None, **kw):
    own = conn is None
    conn = conn or db()
    kw.setdefault("note", basis or "inference")
    try:
        return _world_reconcile(conn, entity_type, entity_id, predicate, value, "INFERRED",
                                "INFERENCE", **kw)
    finally:
        if own:
            conn.close()


def apply_verified_delta(entity_type, entity_id, predicate, value, verification_ref=None,
                         mirror_audit=False, conn=None, **kw):
    # VERIFIED is independent external verification only (ADR-0017 D-5/D-6): an owner approval, a correction or a
    # missing reference never makes a fact VERIFIED.
    if not (isinstance(verification_ref, str) and verification_ref.startswith("EXTERNAL:")
            and len(verification_ref) > len("EXTERNAL:")
            and not any(m in verification_ref for m in ("wco.", "wcp.", "OWNER", "owner"))):
        raise ValueError("VERIFIED_NEEDS_EXTERNAL_REFERENCE")
    own = conn is None
    conn = conn or db()
    kw.setdefault("origin_ref", verification_ref)
    try:
        res = _world_reconcile(conn, entity_type, entity_id, predicate, value, "VERIFIED",
                               "VERIFICATION", **kw)
        if mirror_audit:  # optional convenience mirror; world trace stays authoritative
            conn.execute(
                "INSERT INTO os_audit_log (app, action, entity_type, entity_id, actor,"
                " confidence, reason, before_json, after_json, reversible)"
                " VALUES ('world-model','belief.verified',?,?, 'verification', 0.98, ?, NULL, ?, 0)",
                (entity_type, str(entity_id), res.get("reason"), json.dumps(value)))
            conn.commit()
        return res
    finally:
        if own:
            conn.close()


def world_freshness_sweep(now=None):
    """R6 — mark ACTIVE beliefs past expires_at as STALE (value retained)."""
    now = now or _wm_now()
    conn = db()
    try:
        _ensure_world_schema(conn)
        rows = conn.execute("SELECT key, epistemic_state FROM world_belief WHERE"
                            " expires_at IS NOT NULL AND expires_at < ? AND lifecycle_state='ACTIVE'",
                            (now,)).fetchall()
        for r in rows:
            conf, tier, basis = _world_confidence(r["epistemic_state"], 0, "STALE")
            conn.execute("UPDATE world_belief SET lifecycle_state='STALE', confidence=?,"
                         " confidence_tier=?, confidence_basis=?, updated_at=? WHERE key=?",
                         (conf, tier, basis, now, r["key"]))
            _world_trace(conn, "sweep_" + now, r["key"], now, "ACTIVE", "STALE",
                         r["epistemic_state"], r["epistemic_state"], conf, basis, "SYSTEM",
                         "freshness_expired")
        conn.commit()
        return {"staled": len(rows)}
    finally:
        conn.close()


def _world_erasure_guard():
    """None without a configured ledger. Otherwise the tombstones FORGET left. Raises on anything it can't read or trust, and the caller then ingests nothing."""
    path = _os.getenv("LILITH_WORLD_ERASURE_LEDGER", "")
    if not path:
        return None
    key = Path(_os.environ["LILITH_WORLD_ERASURE_KEY"]).read_bytes().strip()
    if len(key) < 32:
        raise ValueError("weak_key")
    lines = [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line] if Path(path).exists() else []
    finished = {e["erasure_id"] for e in lines if e.get("state") in ("COMPLETE", "ABORTED")}
    if {e["erasure_id"] for e in lines if e.get("state") == "PENDING"} - finished:
        raise ValueError("erasure_in_progress")
    done = [e for e in lines if e.get("state") == "COMPLETE"]
    return {"key": key, "through": max([e["through_event_id"] for e in done], default=0),
            "tombstones": {t for e in done for t in e["tombstones"]}}


def _world_tombstoned(guard, entity_type, entity_id):
    if guard is None:
        return False
    return _hmac.new(guard["key"], ("%s|%s" % (entity_type, entity_id)).encode("utf-8"), _hashlib.sha256).hexdigest() in guard["tombstones"]


def world_ingest_career(limit=200):
    """First live domain. Reads job_applications (+companies). NULL fields skipped
    (R7/R8 — never ingest emptiness). follow_up is NOT emitted here (no column)."""
    try:
        guard = _world_erasure_guard()
    except Exception:
        return {"refused": "erasure_ledger_unreadable", "applications": 0, "observations": 0}
    conn = db()
    try:
        _ensure_world_schema(conn)
        _cc_relabel_career_inferences(conn)
        idx = _cc_index(conn)
        apps = conn.execute(
            "SELECT ja.id, ja.role_title, ja.stage, ja.status, ja.last_activity,"
            " ja.source_account, c.name AS company FROM job_applications ja"
            " LEFT JOIN companies c ON c.id = ja.company_id LIMIT ?", (limit,)).fetchall()
        n = 0
        for a in apps:
            eid = a["id"]
            if _world_tombstoned(guard, "career.application", eid):
                continue
            proj = _cc_projection(conn, idx, eid, a["stage"])
            if proj is None and idx.app(eid)[0] is None:
                continue                  # every message of it was retracted: nothing of it is current evidence
            prov = dict(source_type="career.application", source_id="career-store",
                        origin_ref="job_applications/%s" % eid, observed_at=a["last_activity"],
                        note=("acct:%s" % a["source_account"]) if a["source_account"] else None)
            # stage, role and company are the classifier's interpretation (INFERRED); the activity time is observed
            for pred, val, epi in (("status", proj[0] if proj else a["stage"], "INFERRED"),
                                   ("role", a["role_title"], "INFERRED"), ("company", a["company"], "INFERRED"),
                                   ("last_activity", a["last_activity"], "OBSERVED")):
                if val is not None:
                    _world_reconcile(conn, "career.application", eid, pred, val, epi,
                                     CC_CLASSIFIER_SOURCE if epi == "INFERRED" else "LIVE_CONNECTOR", **prov)
                    n += 1
        return {"applications": len(apps), "observations": n}
    finally:
        conn.close()


# ---- Working Memory reconstruction (mirrors src/lib/world/working-memory.ts) ----

def _wm_recency(iso, now_ts):
    if not iso:
        return 0.0
    try:
        t = datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0
    return 0.5 ** (max(0.0, (now_ts - t) / 86400.0) / 14.0)


def _wm_score(b, focus_entities, focus_predicates, now_ts):
    if b["lifecycle_state"] == "SUPERSEDED" or b["confidence"] < _ACTIVE_CONFIDENCE_FLOOR:
        return 0.0
    rel = 0.0
    if (b["entity_type"], str(b["entity_id"])) in focus_entities:
        rel += 1.0
    if b["predicate"] in focus_predicates:
        rel += 0.5
    return (3.0 * rel + 1.5 * _EPI_WEIGHT.get(b["epistemic_state"], 0.4)
            + 1.2 * b["confidence"] + 0.8 * _wm_recency(b["updated_at"] or b["observed_at"], now_ts)
            + 0.5 * _LIFECYCLE_WEIGHT.get(b["lifecycle_state"], 0.4))


def build_working_set(session_id, focus_entities=None, focus_predicates=None,
                      capacity=_DEFAULT_WORKING_CAPACITY, task_id=None):
    """Ephemeral, reconstructible. Reads durable beliefs read-only; no WM persistence."""
    fe = set((et, str(eid)) for et, eid in (focus_entities or []))
    fp = set(focus_predicates or [])
    now = _wm_now()
    now_ts = datetime.now(timezone.utc).timestamp()
    conn = _world_ro_conn()
    try:
        rows = conn.execute("SELECT * FROM world_belief WHERE lifecycle_state != 'SUPERSEDED'").fetchall()
    except sqlite3.OperationalError:
        rows = []
    finally:
        conn.close()
    scored = [(r, _wm_score(r, fe, fp, now_ts)) for r in rows]
    scored = sorted([s for s in scored if s[1] > 0], key=lambda s: (-s[1], s[0]["key"]))
    active = scored[:max(0, int(capacity))]
    return {"sessionId": session_id, "taskId": task_id,
            "activeBeliefIds": [r["key"] for r, _ in active],
            "activeEntities": [{"entityType": r["entity_type"], "entityId": r["entity_id"]}
                               for r, _ in active],
            "capacity": int(capacity), "createdAt": now, "updatedAt": now}


# ---- Read API (GET only; snake_case wire matching src/lib/world/client.ts) ----

def _world_ensure_once():
    global _world_schema_ready
    if not _world_schema_ready:
        c = db()
        try:
            _ensure_world_schema(c)
        finally:
            c.close()


def _cc_belief_correction(idx, r):
    """The owner's correction governing a career belief, or None (ADR-0017): CONFIRMED / DISPUTED / RETRACTED /
    QUARANTINED, at application or field level."""
    if idx is None or idx.empty or r["entity_type"] != "career.application":
        return None
    app_state, app_cid = idx.app(r["entity_id"])
    field = {v: k for k, v in CC_FIELDS.items()}.get(r["predicate"])
    fstate, _v, fcid = idx.field(r["entity_id"], field) if field else (None, None, None)
    if fstate:
        return {"state": fstate, "scope": "field", "correction_id": fcid}
    if app_state:
        return {"state": app_state, "scope": "application", "correction_id": app_cid}
    return None


def _belief_to_wire(r, conn, idx=None):
    ev = conn.execute("SELECT source_class, source_id, source_type, correlation_id, observed_at,"
                      " confidence, origin_ref, note FROM world_belief_evidence WHERE belief_key=?"
                      " AND superseded=0 ORDER BY id DESC", (r["key"],)).fetchall()
    contradicted = [c["conflict_ref"] for c in conn.execute(
        "SELECT conflict_ref FROM world_belief_conflict WHERE belief_key=? AND resolved_at IS NULL",
        (r["key"],)).fetchall()]
    return {
        "key": r["key"], "entity_type": r["entity_type"], "entity_id": r["entity_id"],
        "predicate": r["predicate"], "value": json.loads(r["value_json"]),
        "lifecycle_state": r["lifecycle_state"], "epistemic_state": r["epistemic_state"],
        "confidence": {"value": r["confidence"], "tier": r["confidence_tier"], "basis": r["confidence_basis"]},
        "provenance": [{"source_class": e["source_class"], "source_id": e["source_id"],
                        "source_type": e["source_type"], "correlation_id": e["correlation_id"],
                        "observed_at": e["observed_at"], "confidence": e["confidence"],
                        "origin_ref": e["origin_ref"], "note": e["note"]} for e in ev],
        "observed_at": r["observed_at"], "created_at": r["created_at"], "updated_at": r["updated_at"],
        "expires_at": r["expires_at"], "revision": r["revision"],
        "supersedes": [], "contradicted_by": contradicted,
        "owner_correction": _cc_belief_correction(idx, r),
    }


@app.get("/os/world")
def os_world(entity_type: str = None, entity_id: str = None,
             include_superseded: int = 0, limit: int = 200):
    _world_ensure_once()
    conn = _world_ro_conn()
    try:
        q, args = "SELECT * FROM world_belief WHERE 1=1", []
        if not include_superseded:
            q += " AND lifecycle_state != 'SUPERSEDED'"
        if entity_type:
            q += " AND entity_type=?"; args.append(entity_type)
        else:   # owner-approved memories are owner context: only on an explicit entity_type request
            q += " AND entity_type != 'owner'"
        if entity_id:
            q += " AND entity_id=?"; args.append(str(entity_id))
        q += " ORDER BY entity_type, entity_id, predicate LIMIT ?"; args.append(int(limit))
        rows = conn.execute(q, args).fetchall()
        idx = _cc_index(conn)
        beliefs = [_belief_to_wire(r, conn, idx) for r in rows]
        by_life, by_epi = {}, {}
        for r in conn.execute("SELECT lifecycle_state, epistemic_state, COUNT(*) c FROM world_belief"
                              " GROUP BY lifecycle_state, epistemic_state").fetchall():
            by_life[r["lifecycle_state"]] = by_life.get(r["lifecycle_state"], 0) + r["c"]
            by_epi[r["epistemic_state"]] = by_epi.get(r["epistemic_state"], 0) + r["c"]
        last = conn.execute("SELECT MAX(updated_at) m FROM world_belief").fetchone()["m"]
        meta = {"total": sum(by_life.values()), "by_lifecycle": by_life, "by_epistemic": by_epi,
                "conflicted": by_life.get("CONFLICTED", 0), "stale": by_life.get("STALE", 0),
                "last_reconciled_at": last, "correction_revision": idx.revision}
        return {"beliefs": beliefs, "meta": meta}
    finally:
        conn.close()


@app.get("/os/world/{key}")
def os_world_key(key: str, history: int = 0):
    _world_ensure_once()
    conn = _world_ro_conn()
    try:
        r = conn.execute("SELECT * FROM world_belief WHERE key=?", (key,)).fetchone()
        if r is None:
            raise HTTPException(status_code=404, detail="no belief for key")  # honest UNKNOWN
        wire = _belief_to_wire(r, conn, _cc_index(conn))
        if history:
            wire["history"] = _belief_history(conn, r, wire.get("owner_correction"))
        return wire
    finally:
        conn.close()


BELIEF_HISTORY_MAX = 20


def _belief_history(conn, r, correction):
    """CI2 PR-4: how a belief came to hold its value, read-only: the values its evidence recorded (oldest first, each
    with its epistemic state and source class, and whether it is the current value) and its reconciliation trace
    (state changes and reasons; no values). What the owner hid stays hidden (ADR-0017): a belief whose field or
    application the owner retracted or quarantined gets no history, and evidence from a hidden message or a revoked
    correction is left out and counted."""
    if correction and correction.get("state") in CC_HIDING:
        return {"withheld": "owner_%s" % correction["state"].lower(), "values": [], "trace": []}
    values, withheld = [], 0
    for e in conn.execute("SELECT value_json, epistemic_state, source_class, observed_at, ingested_at, superseded, note"
                          " FROM world_belief_evidence WHERE belief_key = ? ORDER BY id", (r["key"],)).fetchall():
        note = e["note"] or ""
        if "[owner_hidden:" in note or "[owner_revoked:" in note:
            withheld += 1
            continue
        values.append({"value": json.loads(e["value_json"]), "epistemic_state": e["epistemic_state"],
                       "source_class": e["source_class"], "observed_at": e["observed_at"],
                       "recorded_at": e["ingested_at"], "current": e["value_json"] == r["value_json"],
                       "superseded": bool(e["superseded"])})
    trace = [{"at": t["at"], "prev_epistemic": t["prev_epistemic"], "new_epistemic": t["new_epistemic"],
              "prev_lifecycle": t["prev_lifecycle"], "new_lifecycle": t["new_lifecycle"],
              "source_class": t["source_class"], "reason": t["reconciliation_reason"]}
             for t in conn.execute("SELECT at, prev_epistemic, new_epistemic, prev_lifecycle, new_lifecycle,"
                                   " source_class, reconciliation_reason FROM world_belief_trace WHERE belief_key = ?"
                                   " ORDER BY id", (r["key"],)).fetchall()]
    return {"values": values[-BELIEF_HISTORY_MAX:], "trace": trace[-BELIEF_HISTORY_MAX:],
            "withheld": withheld or None}

# ============================================================================
# END SLICE 7 — WORLD MODEL + WORKING MEMORY (Phase B)
# ============================================================================


# ============================================================================
# BEGIN SLICE 7.1 — WORLD MODEL OPERATIONALIZATION  [additive; append-only]
# Automatic event-driven ingestion from career_events + scheduled freshness.
# Reuses Slice 7 primitives (submit_observation, world_freshness_sweep,
# _ensure_world_schema, _world_key, _wm_now, db, DB, json). No Slice 1-6 changes;
# no new HTTP mutation surface; no schema change to existing tables (adds one
# additive world_* table: world_ingest_cursor). NOT Goal/Executive/Workspace/
# Motivation/Ethics/Reasoning — pure maintenance of the existing belief store.
# ============================================================================

def _ensure_world_ingest_schema(conn):
    conn.executescript(
        "CREATE TABLE IF NOT EXISTS world_ingest_cursor ("
        " name TEXT PRIMARY KEY, last_id INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL);"
    )
    conn.commit()


def _world_cursor_get(conn, name):
    r = conn.execute("SELECT last_id FROM world_ingest_cursor WHERE name=?", (name,)).fetchone()
    return r["last_id"] if r else 0


def _world_cursor_set(conn, name, last_id):
    conn.execute(
        "INSERT INTO world_ingest_cursor (name, last_id, updated_at) VALUES (?,?,?) "
        "ON CONFLICT(name) DO UPDATE SET last_id=excluded.last_id, updated_at=excluded.updated_at",
        (name, int(last_id), _wm_now()))


def _world_ingest_one(conn, entity_type, entity_id, predicate, value, prov, epistemic="OBSERVED"):
    """Idempotent single-observation ingest. Skips when identical evidence for the
    same (belief_key, origin_ref, value) already exists (defence-in-depth beyond
    the cursor), and skips None values (unavailable field never overwrites).
    Returns True iff an observation was actually submitted."""
    if value is None:
        return False
    key = _world_key(entity_type, str(entity_id), predicate)
    origin = prov.get("origin_ref")
    vj = json.dumps(value, sort_keys=True, ensure_ascii=False)
    if origin:
        dup = conn.execute(
            "SELECT 1 FROM world_belief_evidence WHERE belief_key=? AND origin_ref=? AND value_json=? LIMIT 1",
            (key, origin, vj)).fetchone()
        if dup:
            return False
    if epistemic == "INFERRED":     # a model's classification is an interpretation (ADR-0017 D-7)
        _world_reconcile(conn, entity_type, entity_id, predicate, value, "INFERRED", CC_CLASSIFIER_SOURCE, **prov)
    else:
        submit_observation(entity_type, entity_id, predicate, value, conn=conn, **prov)
    return True


def world_ingest_from_events(limit=1000):
    """Event-driven World Model ingestion. Consumes NEW career_events (id > cursor)
    and refreshes the affected application beliefs from job_applications (the
    watcher's reconciled current state), then advances the cursor. Idempotent and
    restart-safe: the cursor marks progress; per-evidence dedup guarantees no
    duplicate evidence even if the same events are reprocessed after a crash before
    the cursor advanced. Never fabricates predicates; a missing application or NULL
    field is skipped, never written as an empty value."""
    try:
        guard = _world_erasure_guard()
    except Exception:
        return {"refused": "erasure_ledger_unreadable", "new_events": 0, "beliefs_touched": 0}
    conn = db()
    try:
        _ensure_world_schema(conn)
        _ensure_world_ingest_schema(conn)
        _cc_relabel_career_inferences(conn)
        idx = _cc_index(conn)
        last = _world_cursor_get(conn, "career_events")
        if guard is not None:
            last = max(last, guard["through"])      # a restored cursor must not replay events FORGET already covered
        events = conn.execute(
            "SELECT id, entity_type, entity_id, source, confidence, created_at, %s AS payload_json "
            "FROM career_events WHERE id > ? ORDER BY id LIMIT ?" % _cc_col(conn, "career_events", "payload_json"),
            (last, limit)).fetchall()
        if not events:
            return {"new_events": 0, "beliefs_touched": 0, "cursor": last}
        max_id = last
        latest_evt = {}  # application id -> (event_id, source, confidence, created_at)
        for e in events:
            if e["id"] > max_id:
                max_id = e["id"]
            et = (e["entity_type"] or "").lower()
            if et in ("job_application", "application", "job_applications") and e["entity_id"] is not None:
                try:
                    payload = json.loads(e["payload_json"] or "{}")
                except ValueError:
                    payload = {}
                payload = payload if isinstance(payload, dict) else {}
                if idx.message_hidden(payload.get("message_id")):
                    continue          # a retracted or quarantined message is not evidence (ADR-0017 D-10)
                latest_evt[e["entity_id"]] = (e["id"], e["source"], e["confidence"], e["created_at"],
                                              payload.get("classification_source"))
        touched = 0
        for aid, (evid, src, conf, cat, classified_by) in latest_evt.items():
            if _world_tombstoned(guard, "career.application", aid):
                continue
            row = conn.execute(
                "SELECT ja.id, ja.role_title, ja.stage, ja.last_activity, ja.source_account, "
                "c.name AS company FROM job_applications ja LEFT JOIN companies c ON c.id = ja.company_id "
                "WHERE ja.id=?", (aid,)).fetchone()
            if row is None:
                continue  # event referenced an application not present -> skip (no fabrication)
            proj = _cc_projection(conn, idx, aid, row["stage"])
            if proj is None and idx.app(aid)[0] is None:
                continue          # every message of it was retracted: nothing of it is current evidence
            prov = dict(source_type="career.application", source_id="career-events",
                        origin_ref="career_events/%s" % evid,
                        observed_at=cat or row["last_activity"],
                        correlation_id="evt_%s" % evid,
                        note=" ".join(x for x in ("acct" if row["source_account"] else None,
                                                  "classified_by:%s" % classified_by if classified_by else None)
                                      if x) or None)
            for pred, val, epi in (("status", proj[0] if proj else row["stage"], "INFERRED"),
                                   ("role", row["role_title"], "INFERRED"), ("company", row["company"], "INFERRED"),
                                   ("last_activity", row["last_activity"], "OBSERVED")):
                if _world_ingest_one(conn, "career.application", aid, pred, val, prov, epi):
                    touched += 1
        _world_cursor_set(conn, "career_events", max_id)
        conn.commit()
        return {"new_events": len(events), "beliefs_touched": touched, "cursor": max_id}
    finally:
        conn.close()


def _world_maint_tick():
    """One maintenance tick: event ingestion + freshness sweep. Each guarded so a
    failure in one step neither aborts the other nor corrupts the store."""
    out = {}
    try:
        out["ingest"] = world_ingest_from_events()
    except Exception as e:
        out["ingest_error"] = repr(e)
    try:
        out["sweep"] = world_freshness_sweep()
    except Exception as e:
        out["sweep_error"] = repr(e)
    return out


def _world_maintenance_loop():
    import os, time
    try:
        interval = max(15, int(_os.environ.get("WORLD_MAINT_INTERVAL_SEC", "120")))
    except Exception:
        interval = 120
    while True:
        res = _world_maint_tick()
        try:
            print("[world-maint] " + json.dumps(res), flush=True)
        except Exception:
            pass
        time.sleep(interval)


_world_maint_thread = None


@app.on_event("startup")
def _world_maint_start():
    """Start the in-process maintenance scheduler when the ASGI app starts (under
    uvicorn). Not started on a bare `import app`, so tests/one-offs never spawn it.
    Smallest production-compatible scheduler: a daemon thread inside the existing
    single-worker uvicorn process — no systemd/cron changes, restart-safe, and
    failures are visible in the service journal."""
    global _world_maint_thread
    if _world_maint_thread is not None:
        return
    import threading
    _world_maint_thread = threading.Thread(target=_world_maintenance_loop, name="world-maint", daemon=True)
    _world_maint_thread.start()
    print("[world-maint] scheduler started", flush=True)

# ============================================================================
# END SLICE 7.1 — WORLD MODEL OPERATIONALIZATION
# ============================================================================


# ============================================================================
# BEGIN SLICE 8 — GOAL / EXECUTIVE SYSTEM V1  [additive; append-only]
# Uses existing module globals: app, db, DB, sqlite3, json, re, datetime,
# timezone, HTTPException, _Body, _world_ro_conn (Slice 7). No changes to
# Slice 1-7.1 code above this marker.
#
# Executive decides WHAT should be pursued now. Planning (HOW) is out of scope.
# Goal != Task: the `tasks` table (Slice 3) is the execution substrate and is
# NOT touched here; a Goal is a durable continuity object that LINKS tasks/drafts
# and owns lifecycle + focus. Focus is DERIVED (never stored). Arbitration is
# deterministic (typed ranks; no LLM, no opaque scores).
#
# WORLD MODEL OWNERSHIP BOUNDARY (strict): this block READS beliefs only, via the
# read-only connection helper `_world_ro_conn()`. It NEVER calls, imports, or
# references any World Model belief-write or reconciliation helper. A conformance
# test asserts those mutation symbols are absent from this block. The Executive
# also invokes no external integration or tool, and performs no external send.
# ============================================================================

GOAL_SCHEMA_VERSION = 1

_GOAL_LIFECYCLE = (
    "PENDING", "ACTIVE", "BLOCKED", "SUSPENDED", "COMPLETED", "CANCELLED", "FAILED",
)
_GOAL_TERMINAL = frozenset(("COMPLETED", "CANCELLED", "FAILED"))
_GOAL_NONTERMINAL = frozenset(("PENDING", "ACTIVE", "BLOCKED", "SUSPENDED"))
_GOAL_SOURCES = ("USER_REQUESTED", "TASK_DERIVED", "SYSTEM_MAINTENANCE", "SCHEDULED")
_GOAL_PRIORITIES = ("URGENT", "HIGH", "NORMAL", "LOW")
_GOAL_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_GOAL_OP_RE = re.compile(r"^[A-Za-z0-9._:-]{1,200}$")
_MAX_GOAL_BYTES = 64 * 1024

# action -> (allowed_from_states, target_state, timestamp_column)
# Explicit, validated FSM. Terminal -> active never happens implicitly; the only
# terminal exit is `reopen` and it lands in PENDING (never directly ACTIVE).
_GOAL_ACTIONS = {
    "activate": (frozenset(("PENDING",)), "ACTIVE", "started_at"),
    "block":    (frozenset(("PENDING", "ACTIVE")), "BLOCKED", "blocked_at"),
    "unblock":  (frozenset(("BLOCKED",)), "ACTIVE", "started_at"),
    "suspend":  (frozenset(("ACTIVE",)), "SUSPENDED", "suspended_at"),
    "resume":   (frozenset(("SUSPENDED",)), "ACTIVE", "started_at"),
    "complete": (frozenset(("ACTIVE",)), "COMPLETED", "completed_at"),
    "fail":     (frozenset(("ACTIVE", "BLOCKED")), "FAILED", "failed_at"),
    "cancel":   (frozenset(("PENDING", "ACTIVE", "BLOCKED", "SUSPENDED")), "CANCELLED", "cancelled_at"),
    "reopen":   (frozenset(("COMPLETED", "CANCELLED", "FAILED")), "PENDING", None),
}

# Arbitration rank tables (lower = preferred). Deterministic + explainable.
_GOAL_LIFE_RANK = {"ACTIVE": 0, "PENDING": 1}
_GOAL_PRIO_RANK = {p: i for i, p in enumerate(_GOAL_PRIORITIES)}
_GOAL_SOURCE_RANK = {
    "USER_REQUESTED": 0, "TASK_DERIVED": 1, "SCHEDULED": 2, "SYSTEM_MAINTENANCE": 3,
}
# Ordered arbitration rules (index = precedence). Used for explainable traces.
_GOAL_ARB_RULES = ("lifecycle", "priority", "deadline", "source", "recency", "id")

_goal_schema_ready = False


def _goal_now():
    return datetime.now(timezone.utc).isoformat()


def _goal_log(op, **fields):
    """Structured, secret-free observability line (captured by journald)."""
    try:
        print("lilith.goals " + json.dumps({"op": op, **fields},
                                            separators=(",", ":")), flush=True)
    except Exception:
        pass


def _goals_db():
    """Open the shared DB and ensure the goal schema exists (idempotent inline
    bootstrap — production has no migration runner; mirrors tasks/drafts)."""
    global _goal_schema_ready
    conn = db()
    if not _goal_schema_ready:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS goal (
                goal_id           TEXT PRIMARY KEY,
                schema_version    INTEGER NOT NULL,
                type              TEXT NOT NULL,
                title             TEXT NOT NULL,
                description       TEXT,
                source            TEXT NOT NULL,
                owner             TEXT NOT NULL,
                lifecycle_state   TEXT NOT NULL,
                priority          TEXT NOT NULL,
                parent_goal_id    TEXT,
                linked_task_ids   TEXT NOT NULL DEFAULT '[]',
                target_json       TEXT,
                target_key        TEXT NOT NULL DEFAULT '',
                deadline          TEXT,
                blocked_reason    TEXT,
                blocked_by_json   TEXT,
                resume_conditions TEXT,
                created_at        TEXT NOT NULL,
                updated_at        TEXT NOT NULL,
                started_at        TEXT,
                blocked_at        TEXT,
                suspended_at      TEXT,
                completed_at      TEXT,
                cancelled_at      TEXT,
                failed_at         TEXT,
                provenance_json   TEXT,
                revision          INTEGER NOT NULL DEFAULT 1,
                last_operation_id TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_goal_lifecycle ON goal(lifecycle_state);
            CREATE INDEX IF NOT EXISTS idx_goal_parent ON goal(parent_goal_id);
            CREATE INDEX IF NOT EXISTS idx_goal_type ON goal(type);
            CREATE INDEX IF NOT EXISTS idx_goal_dedup ON goal(type, owner, target_key);
            CREATE TABLE IF NOT EXISTS goal_trace (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                correlation_id TEXT NOT NULL,
                goal_id        TEXT,
                at             TEXT NOT NULL,
                kind           TEXT NOT NULL,
                prior_state    TEXT,
                new_state      TEXT,
                action         TEXT,
                reason         TEXT NOT NULL,
                source         TEXT,
                arbitration_winner        TEXT,
                arbitration_alternatives_json TEXT,
                priority_inputs_json      TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_goal_trace_goal ON goal_trace(goal_id, at);
            CREATE INDEX IF NOT EXISTS idx_goal_trace_corr ON goal_trace(correlation_id);
            """
        )
        conn.commit()
        _goal_schema_ready = True
    return conn


def _goal_target_key(target):
    """Canonical dedup key for a typed target (sorted-keys JSON, '' when none)."""
    if not target or not isinstance(target, dict):
        return ""
    return json.dumps(target, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _goal_trace_insert(conn, correlation_id, goal_id, kind, reason,
                       prior_state=None, new_state=None, action=None, source=None,
                       arb_winner=None, arb_alternatives=None, priority_inputs=None):
    conn.execute(
        "INSERT INTO goal_trace (correlation_id, goal_id, at, kind, prior_state,"
        " new_state, action, reason, source, arbitration_winner,"
        " arbitration_alternatives_json, priority_inputs_json)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (correlation_id or ("g_" + _goal_now()), goal_id, _goal_now(), kind,
         prior_state, new_state, action, reason, source, arb_winner,
         json.dumps(arb_alternatives) if arb_alternatives is not None else None,
         json.dumps(priority_inputs) if priority_inputs is not None else None),
    )


def _row_to_goal(row):
    return {
        "goalId": row["goal_id"],
        "schemaVersion": row["schema_version"],
        "type": row["type"],
        "title": row["title"],
        "description": row["description"],
        "source": row["source"],
        "owner": row["owner"],
        "lifecycleState": row["lifecycle_state"],
        "priority": row["priority"],
        "parentGoalId": row["parent_goal_id"],
        "linkedTaskIds": json.loads(row["linked_task_ids"] or "[]"),
        "target": json.loads(row["target_json"]) if row["target_json"] else None,
        "deadline": row["deadline"],
        "blockedReason": row["blocked_reason"],
        "blockedBy": json.loads(row["blocked_by_json"]) if row["blocked_by_json"] else None,
        "resumeConditions": row["resume_conditions"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
        "startedAt": row["started_at"],
        "blockedAt": row["blocked_at"],
        "suspendedAt": row["suspended_at"],
        "completedAt": row["completed_at"],
        "cancelledAt": row["cancelled_at"],
        "failedAt": row["failed_at"],
        "provenance": json.loads(row["provenance_json"]) if row["provenance_json"] else None,
        "revision": row["revision"],
    }


def _goal_by_id(conn, goal_id):
    return conn.execute("SELECT * FROM goal WHERE goal_id=?", (goal_id,)).fetchone()


# ── World Model READ boundary (strict, read-only) ───────────────────────────
# The Executive may READ belief state to inform decisions. This helper uses the
# Slice-7 read-only connection (mode=ro) and only ever runs SELECT statements, so
# it is structurally incapable of mutating a belief. It must remain the ONLY way
# the Executive touches the World Model.

def _exec_read_beliefs(entity_type=None, entity_id=None):
    """Return current beliefs (read-only) for optional entity focus. Never writes."""
    try:
        conn = _world_ro_conn()
    except Exception:
        return []
    try:
        q = "SELECT key, entity_type, entity_id, predicate, value_json,"           " lifecycle_state, epistemic_state, confidence FROM world_belief"           " WHERE lifecycle_state != 'SUPERSEDED'"
        args = []
        if entity_type:
            q += " AND entity_type=?"; args.append(str(entity_type))
        if entity_id:
            q += " AND entity_id=?"; args.append(str(entity_id))
        rows = conn.execute(q, args).fetchall()
        out = []
        for r in rows:
            out.append({
                "key": r["key"], "entity_type": r["entity_type"],
                "entity_id": r["entity_id"], "predicate": r["predicate"],
                "value": json.loads(r["value_json"]),
                "lifecycle_state": r["lifecycle_state"],
                "epistemic_state": r["epistemic_state"],
                "confidence": r["confidence"],
            })
        return out
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def _exec_world_conflicted(entity_type, entity_id):
    """True when any belief for this entity is CONFLICTED — the Executive must
    then block/escalate rather than silently progress (design §6)."""
    for b in _exec_read_beliefs(entity_type, entity_id):
        if b.get("lifecycle_state") == "CONFLICTED":
            return True
    return False


def _exec_unresolved_followups(conn, app_id):
    """Read-only: created (UNSENT) career_followup drafts for an application.
    Reuses the durable drafts substrate (Slice 4). Real blocker evidence for the
    application-14 duplicate-draft case."""
    try:
        rows = conn.execute(
            "SELECT draft_id FROM drafts WHERE target_type='application' AND"
            " target_id=? AND kind='career_followup' AND status='created'"
            " ORDER BY created_at", (str(app_id),)).fetchall()
        return [r["draft_id"] for r in rows]
    except sqlite3.OperationalError:
        return []


# ── Controlled create (with deterministic USER_REQUESTED de-dup) ────────────

def _goal_validate_create(payload):
    gtype = payload.get("type")
    title = payload.get("title")
    source = payload.get("source", "USER_REQUESTED")
    owner = payload.get("owner", "user")
    priority = payload.get("priority", "NORMAL")
    if not isinstance(gtype, str) or not gtype.strip():
        raise HTTPException(status_code=400, detail="type required")
    if not isinstance(title, str) or not title.strip():
        raise HTTPException(status_code=400, detail="title required")
    if source not in _GOAL_SOURCES:
        raise HTTPException(status_code=422, detail="invalid source")
    if priority not in _GOAL_PRIORITIES:
        raise HTTPException(status_code=422, detail="invalid priority")
    if not isinstance(owner, str) or not owner.strip():
        raise HTTPException(status_code=400, detail="owner required")
    sv = payload.get("schemaVersion", GOAL_SCHEMA_VERSION)
    if not isinstance(sv, int) or sv < 1:
        raise HTTPException(status_code=422, detail="invalid schemaVersion")
    if sv > GOAL_SCHEMA_VERSION:
        raise HTTPException(status_code=422, detail="unsupported schemaVersion %s" % sv)
    return gtype, title, source, owner, priority, sv


def _create_goal_impl(conn, payload):
    """Internal controlled create. Returns (goal_dict, created_bool). Applies the
    deterministic (type,target,owner) de-dup for USER_REQUESTED goals."""
    gtype, title, source, owner, priority, sv = _goal_validate_create(payload)
    operation_id = payload.get("operationId")
    target = payload.get("target")
    target_key = _goal_target_key(target)
    now = _goal_now()

    # Idempotent replay by operation_id (exact retry -> same row).
    if operation_id:
        prev = conn.execute(
            "SELECT * FROM goal WHERE last_operation_id=?", (operation_id,)).fetchone()
        if prev is not None:
            return _row_to_goal(prev), False

    # Deterministic semantic de-dup for USER_REQUESTED goals (design §4):
    # exact (type,target_key,owner) match among NON-TERMINAL goals.
    if source == "USER_REQUESTED":
        rows = conn.execute(
            "SELECT * FROM goal WHERE type=? AND owner=? AND target_key=? AND"
            " lifecycle_state IN ('PENDING','ACTIVE','BLOCKED','SUSPENDED')"
            " ORDER BY created_at", (gtype, owner, target_key)).fetchall()
        if len(rows) == 1:
            _goal_log("create.reused", goalId=rows[0]["goal_id"], type=gtype)
            return _row_to_goal(rows[0]), False
        if len(rows) > 1:
            ids = [r["goal_id"] for r in rows]
            _goal_log("create.reconciliation_required", type=gtype, count=len(ids))
            raise HTTPException(status_code=409, detail={
                "error": "reconciliation_required",
                "reason": "multiple equivalent non-terminal goals exist",
                "goalIds": ids})

    import uuid as _uuid
    goal_id = payload.get("goalId") or ("g." + _uuid.uuid4().hex)
    if not _GOAL_ID_RE.match(goal_id):
        raise HTTPException(status_code=400, detail="invalid goalId")
    corr = payload.get("correlationId") or ("g_" + now)
    provenance = {
        "source": source,
        "sourceChannel": payload.get("sourceChannel"),
        "correlationId": corr,
        "createdVia": payload.get("createdVia", "api"),
    }
    deadline = payload.get("deadline")  # only if genuinely provided; never invented
    conn.execute(
        "INSERT INTO goal (goal_id, schema_version, type, title, description, source,"
        " owner, lifecycle_state, priority, parent_goal_id, linked_task_ids,"
        " target_json, target_key, deadline, created_at, updated_at, provenance_json,"
        " revision, last_operation_id) VALUES (?,?,?,?,?,?,?, 'PENDING', ?,?, '[]',"
        " ?,?,?,?,?,?, 1, ?)",
        (goal_id, sv, gtype, title, payload.get("description"), source, owner,
         priority, payload.get("parentGoalId"),
         json.dumps(target) if target else None, target_key, deadline, now, now,
         json.dumps(provenance), operation_id),
    )
    _goal_trace_insert(conn, corr, goal_id, "transition", "goal_created",
                       prior_state=None, new_state="PENDING", action="create",
                       source=source)
    conn.commit()
    _goal_log("create", goalId=goal_id, type=gtype, source=source)
    stored = _goal_by_id(conn, goal_id)
    return _row_to_goal(stored), True


# ── Controlled transition (FSM-validated, revision-guarded, idempotent) ──────

def _goal_completion_block(conn, goal):
    """Evidence gate for `complete` (design §3 completion is evidence-based).
    Returns a human reason string when completion must be REFUSED, else None.
    Honest: a `career.followup` (a SEND objective) can never be system-completed
    because no send capability exists; a `career.prepare_followup` completes only
    when a durable follow-up draft actually exists for its target."""
    gtype = goal["type"]
    target = json.loads(goal["target_json"]) if goal["target_json"] else None
    app_id = (target or {}).get("id") if isinstance(target, dict) else None
    if gtype == "career.followup":
        return ("no send capability exists, so an external follow-up cannot be"
                " verified as sent — completion is not evidence-backed")
    if gtype == "career.prepare_followup":
        if not app_id:
            return "no target application to check for a prepared draft"
        drafts = _exec_unresolved_followups(conn, app_id)
        if not drafts:
            return "no prepared follow-up draft exists for the target yet"
        return None
    return None  # generic goals: no special evidence rule in V1


def _transition_goal_impl(conn, goal_id, payload):
    action = payload.get("action")
    operation_id = payload.get("operationId")
    expected_revision = payload.get("expectedRevision")
    row = _goal_by_id(conn, goal_id)
    if row is None:
        raise HTTPException(status_code=404, detail="goal not found")
    # Idempotent replay: same operationId already applied -> no-op.
    if operation_id and row["last_operation_id"] == operation_id:
        _goal_log("transition.replay", goalId=goal_id, operationId=operation_id)
        return _row_to_goal(row), False
    if action not in _GOAL_ACTIONS:
        raise HTTPException(status_code=400, detail="unknown action")
    allowed_from, target_state, ts_col = _GOAL_ACTIONS[action]
    if expected_revision is not None and expected_revision != row["revision"]:
        raise HTTPException(status_code=409, detail={
            "error": "revision_conflict", "current": _row_to_goal(row),
            "revision": row["revision"]})
    cur_state = row["lifecycle_state"]
    if cur_state not in allowed_from:
        _goal_log("transition.illegal", goalId=goal_id,
                  **{"from": cur_state, "action": action})
        raise HTTPException(status_code=409, detail={
            "error": "illegal_transition", "from": cur_state, "action": action,
            "allowedFrom": sorted(allowed_from)})
    # Evidence-based completion gate.
    if action == "complete":
        block = _goal_completion_block(conn, row)
        if block:
            raise HTTPException(status_code=409, detail={
                "error": "evidence_required", "reason": block})
    now = _goal_now()
    corr = payload.get("correlationId") or ("g_" + now)
    reason = payload.get("reason") or ("action:" + action)
    new_rev = row["revision"] + 1

    sets = ["lifecycle_state=?", "updated_at=?", "revision=?", "last_operation_id=?"]
    args = [target_state, now, new_rev, operation_id or row["last_operation_id"]]
    if ts_col:
        sets.append(ts_col + "=?"); args.append(now)
    if action == "block":
        sets.append("blocked_reason=?"); args.append(payload.get("blockedReason") or reason)
        bb = payload.get("blockedBy")
        sets.append("blocked_by_json=?"); args.append(json.dumps(bb) if bb is not None else None)
        sets.append("resume_conditions=?"); args.append(payload.get("resumeConditions"))
    if action in ("unblock", "resume"):
        # Clear the blocker annotations on an explicit return to ACTIVE.
        sets.append("blocked_reason=?"); args.append(None)
        sets.append("blocked_by_json=?"); args.append(None)
        sets.append("resume_conditions=?"); args.append(payload.get("resumeConditions"))
    # Optimistic-concurrency guard: only lands if revision unchanged.
    args += [goal_id, row["revision"]]
    cur = conn.execute(
        "UPDATE goal SET " + ", ".join(sets) + " WHERE goal_id=? AND revision=?", args)
    if cur.rowcount == 0:
        conn.rollback()
        fresh = _goal_by_id(conn, goal_id)
        raise HTTPException(status_code=409, detail={
            "error": "revision_conflict", "current": _row_to_goal(fresh),
            "revision": fresh["revision"]})
    _goal_trace_insert(conn, corr, goal_id, "transition", reason,
                       prior_state=cur_state, new_state=target_state, action=action,
                       source=row["source"])
    conn.commit()
    _goal_log("transition", goalId=goal_id, action=action,
              **{"from": cur_state, "to": target_state, "revision": new_rev})
    return _row_to_goal(_goal_by_id(conn, goal_id)), True


def _goal_autoblock_followup(conn, goal_id):
    """Evidence-derived, traced auto-block for a career.followup goal whose target
    has >=2 unresolved (UNSENT) follow-up drafts — the real application-14 case.
    Deterministic; performs an explicit PENDING/ACTIVE -> BLOCKED transition with
    an explainable reason. Does NOT touch or delete the drafts."""
    row = _goal_by_id(conn, goal_id)
    if row is None or row["type"] != "career.followup":
        return None
    if row["lifecycle_state"] not in ("PENDING", "ACTIVE"):
        return None
    target = json.loads(row["target_json"]) if row["target_json"] else None
    app_id = (target or {}).get("id") if isinstance(target, dict) else None
    if not app_id:
        return None
    drafts = _exec_unresolved_followups(conn, app_id)
    if len(drafts) < 2:
        return None
    return _transition_goal_impl(conn, goal_id, {
        "action": "block",
        "reason": "duplicate_unsent_followup_drafts_require_reconciliation",
        "blockedReason": ("%d unresolved unsent follow-up drafts for application %s"
                          " require reconciliation before this goal can proceed"
                          % (len(drafts), app_id)),
        "blockedBy": ["draft:" + d for d in drafts],
        "resumeConditions": ("reconcile to a single unresolved follow-up draft for"
                             " application %s (keep one, discard the rest)" % app_id),
    })[0]


# ── Deterministic arbitration + derived focus (design §5) ───────────────────

def _goal_epoch(iso):
    if not iso:
        return 0.0
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _goal_sort_key(g):
    life = _GOAL_LIFE_RANK.get(g["lifecycle_state"], 9)
    prio = _GOAL_PRIO_RANK.get(g["priority"], 9)
    has_deadline = 0 if g["deadline"] else 1
    deadline = g["deadline"] or ""
    src = _GOAL_SOURCE_RANK.get(g["source"], 9)
    recency = -_goal_epoch(g["updated_at"])
    return (life, prio, has_deadline, deadline, src, recency, g["goal_id"])


def _goal_rule_values(g):
    return {
        "lifecycle": g["lifecycle_state"],
        "priority": g["priority"],
        "deadline": g["deadline"],
        "source": g["source"],
        "recency": g["updated_at"],
        "id": g["goal_id"],
    }


def _goal_first_distinguishing_rule(winner, loser):
    """Return the first arbitration rule (by precedence) whose comparison places
    winner strictly ahead of loser — the reason winner beats this loser."""
    wk = _goal_sort_key(winner)
    lk = _goal_sort_key(loser)
    for i, rule in enumerate(_GOAL_ARB_RULES):
        if wk[i] != lk[i]:
            return rule
    return "id"


def _arbitrate(conn):
    """Compute the single current-focus goal deterministically from durable rows.
    Candidates = ACTIVE or PENDING (BLOCKED/SUSPENDED/terminal excluded)."""
    rows = conn.execute(
        "SELECT * FROM goal WHERE lifecycle_state IN ('ACTIVE','PENDING')").fetchall()
    cands = sorted(rows, key=_goal_sort_key)
    if not cands:
        return {"focus": None, "candidates": [], "arbitration": {
            "winner": None, "ruleFired": None, "alternatives": [],
            "reason": "no active or pending goals"}}
    winner = cands[0]
    alternatives = []
    for l in cands[1:]:
        alternatives.append({
            "goalId": l["goal_id"],
            "eliminatedBy": _goal_first_distinguishing_rule(winner, l),
            "lifecycle": l["lifecycle_state"], "priority": l["priority"],
            "source": l["source"],
        })
    return {
        "focus": _row_to_goal(winner),
        "candidates": [_row_to_goal(c) for c in cands],
        "arbitration": {
            "winner": winner["goal_id"],
            "ruleFired": _GOAL_ARB_RULES[0],
            "priorityInputs": _goal_rule_values(winner),
            "alternatives": alternatives,
            "reason": ("deterministic rank over %s" % ", ".join(_GOAL_ARB_RULES)),
        },
    }


def _record_focus_trace(conn, result):
    """Write an arbitration trace only when the computed winner changes vs the
    last recorded arbitration winner (avoids trace spam; focus stays derived)."""
    winner = result["arbitration"]["winner"]
    last = conn.execute(
        "SELECT arbitration_winner FROM goal_trace WHERE kind='arbitration'"
        " ORDER BY id DESC LIMIT 1").fetchone()
    last_winner = last["arbitration_winner"] if last else None
    if winner != last_winner:
        _goal_trace_insert(
            conn, "g_arb_" + _goal_now(), winner, "arbitration",
            result["arbitration"]["reason"], arb_winner=winner,
            arb_alternatives=result["arbitration"]["alternatives"],
            priority_inputs=result["arbitration"].get("priorityInputs"))
        conn.commit()


# ── Read API (GET) ──────────────────────────────────────────────────────────

@app.get("/os/goals")
def list_goals(limit: int = 50, state: str = None, type: str = None, owner: str = None):
    limit = max(1, min(int(limit or 50), 200))
    conn = _goals_db()
    try:
        q = "SELECT * FROM goal"
        clauses, args = [], []
        if state:
            clauses.append("lifecycle_state=?"); args.append(state)
        if type:
            clauses.append("type=?"); args.append(type)
        if owner:
            clauses.append("owner=?"); args.append(owner)
        if clauses:
            q += " WHERE " + " AND ".join(clauses)
        q += " ORDER BY created_at DESC LIMIT ?"
        args.append(limit)
        rows = conn.execute(q, args).fetchall()
        return {"goals": [_row_to_goal(r) for r in rows], "count": len(rows),
                "schemaVersion": GOAL_SCHEMA_VERSION}
    finally:
        conn.close()


@app.get("/os/goals/focus")
def goal_focus():
    conn = _goals_db()
    try:
        result = _arbitrate(conn)
        if _os.getenv("LILITH_OS_FOCUS_READ_ONLY") != "1":      # off until the owner decides: PROD has goals, so today every changed focus read writes a trace
            _record_focus_trace(conn, result)
        return result
    finally:
        conn.close()


@app.get("/os/goals/{goal_id}")
def get_goal(goal_id: str):
    if not _GOAL_ID_RE.match(goal_id or ""):
        raise HTTPException(status_code=400, detail="invalid goalId")
    conn = _goals_db()
    try:
        row = _goal_by_id(conn, goal_id)
        if row is None:
            raise HTTPException(status_code=404, detail="goal not found")
        return {"goal": _row_to_goal(row)}
    finally:
        conn.close()


# ── Controlled write API (typed operations; NO generic setGoal/setState) ────

@app.post("/os/goals")
def post_goal(payload: dict = _Body(default=None),
              x_lilith_os_write: str = _Header(default=None)):
    _require_write_auth(x_lilith_os_write)
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    conn = _goals_db()
    try:
        goal, created = _create_goal_impl(conn, payload)
        # Optional evidence-derived auto-block for career.followup (design §12):
        # reflects the REAL duplicate-draft blocker; explicit + traced, drafts
        # untouched. Only when the caller asks (the cognitive lane sets this).
        if created and payload.get("evaluateBlock") and goal["type"] == "career.followup":
            blocked = _goal_autoblock_followup(conn, goal["goalId"])
            if blocked is not None:
                goal = blocked
        return {"goal": goal, "created": created}
    finally:
        conn.close()


@app.post("/os/goals/{goal_id}/transition")
def post_goal_transition(goal_id: str, payload: dict = _Body(default=None),
                         x_lilith_os_write: str = _Header(default=None)):
    _require_write_auth(x_lilith_os_write)
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    if not _GOAL_ID_RE.match(goal_id or ""):
        raise HTTPException(status_code=400, detail="invalid goalId")
    op = payload.get("operationId")
    if op is not None and not _GOAL_OP_RE.match(str(op)):
        raise HTTPException(status_code=400, detail="invalid operationId")
    conn = _goals_db()
    try:
        goal, applied = _transition_goal_impl(conn, goal_id, payload)
        return {"goal": goal, "applied": applied}
    finally:
        conn.close()


@app.post("/os/goals/{goal_id}/link_task")
def post_goal_link_task(goal_id: str, payload: dict = _Body(default=None),
                        x_lilith_os_write: str = _Header(default=None)):
    _require_write_auth(x_lilith_os_write)
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    if not _GOAL_ID_RE.match(goal_id or ""):
        raise HTTPException(status_code=400, detail="invalid goalId")
    task_id = payload.get("taskId")
    operation_id = payload.get("operationId")
    if not isinstance(task_id, str) or not _TASK_ID_RE.match(task_id):
        raise HTTPException(status_code=400, detail="invalid taskId")
    conn = _goals_db()
    try:
        row = _goal_by_id(conn, goal_id)
        if row is None:
            raise HTTPException(status_code=404, detail="goal not found")
        if operation_id and row["last_operation_id"] == operation_id:
            return {"goal": _row_to_goal(row), "applied": False}
        # Validate the task exists (read-only; tasks table is NOT mutated here).
        texists = conn.execute("SELECT 1 FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if texists is None:
            raise HTTPException(status_code=404, detail="task not found")
        links = json.loads(row["linked_task_ids"] or "[]")
        if task_id in links:
            return {"goal": _row_to_goal(row), "applied": False}
        links.append(task_id)
        now = _goal_now()
        new_rev = row["revision"] + 1
        conn.execute(
            "UPDATE goal SET linked_task_ids=?, updated_at=?, revision=?,"
            " last_operation_id=? WHERE goal_id=? AND revision=?",
            (json.dumps(links), now, new_rev, operation_id or row["last_operation_id"],
             goal_id, row["revision"]))
        _goal_trace_insert(conn, "g_" + now, goal_id, "transition",
                           "task_linked:" + task_id, prior_state=row["lifecycle_state"],
                           new_state=row["lifecycle_state"], action="link_task",
                           source=row["source"])
        conn.commit()
        _goal_log("link_task", goalId=goal_id, taskId=task_id)
        return {"goal": _row_to_goal(_goal_by_id(conn, goal_id)), "applied": True}
    finally:
        conn.close()

# ============================================================================
# END SLICE 8 — GOAL / EXECUTIVE SYSTEM V1
# ============================================================================


# ============================================================================
# BEGIN OWNER MEMORY — World Model record of owner-approved memories  [additive; append-only]
# Owner decision 2026-11-06: LILITH OS (not Hermes) holds every memory the owner approved, so a new agent runtime,
# model or VM can recover them. Compatibility batch 1: Hermes' USER.md / MEMORY.md entries are mirrored here with
# honest provenance. Each memory is its own World Model belief (entity owner/owner, predicate memory.<store>.<id>),
# so different memories never overwrite each other; conflicts stay visible. A belief only stops being current through
# an explicit owner-approved replace or removal (lifecycle SUPERSEDED, with evidence and trace), never because a file
# entry went missing. Reuses _world_reconcile / _world_trace; owner beliefs are left out of the default /os/world
# overview (see os_world), so they reach no lane prompt unless asked for by entity_type.
# ============================================================================

OWNER_MEMORY_ENTITY = "owner"
OWNER_MEMORY_STORES = ("user", "memory")
OWNER_MEMORY_KINDS = ("HERMES_PREEXISTING_IMPORT", "OWNER_APPROVED_PROPOSAL")
OWNER_MEMORY_SOURCE_CLASS = "OWNER_MEMORY"
_OWNER_MEMORY_PROPOSAL = re.compile(r"[A-Za-z0-9._:-]{1,64}\Z")
_OWNER_MEMORY_ID = re.compile(r"om_[0-9a-f]{20}\Z")
_OWNER_MEMORY_MAX_TEXT = 2000


def owner_memory_id(store: str, text: str) -> str:
    """Stable identifier: the same store + text (whitespace-normalised) is always the same memory."""
    norm = " ".join(str(text).split())
    return "om_" + _hashlib.sha256((store + "\n" + norm).encode("utf-8")).hexdigest()[:20]


def _owner_memory_key(store: str, entry_id: str) -> str:
    return _world_key(OWNER_MEMORY_ENTITY, OWNER_MEMORY_ENTITY, "memory.%s.%s" % (store, entry_id))


def _owner_memory_provenance(prov):
    if not isinstance(prov, dict):
        raise HTTPException(status_code=400, detail="provenance must be an object")
    kind = prov.get("kind")
    if kind not in OWNER_MEMORY_KINDS:
        raise HTTPException(status_code=400, detail="provenance.kind must be one of %s" % (OWNER_MEMORY_KINDS,))
    pid = prov.get("proposal_id")
    if kind == "OWNER_APPROVED_PROPOSAL" and not (isinstance(pid, str) and _OWNER_MEMORY_PROPOSAL.match(pid)):
        raise HTTPException(status_code=400, detail="an approved memory needs its proposal_id")
    if kind == "HERMES_PREEXISTING_IMPORT" and pid is not None:
        raise HTTPException(status_code=400, detail="a pre-existing import has no proposal")
    approved_at = prov.get("approved_at")
    if approved_at is not None:
        if kind != "OWNER_APPROVED_PROPOSAL" or not isinstance(approved_at, str):
            raise HTTPException(status_code=400, detail="approved_at only for an approved memory")
        try:
            datetime.fromisoformat(approved_at.replace("Z", "+00:00"))
        except ValueError:
            raise HTTPException(status_code=400, detail="approved_at must be ISO 8601")
    channel, note = prov.get("channel"), prov.get("note")
    for name, v in (("channel", channel), ("note", note)):
        if v is not None and not (isinstance(v, str) and len(v) <= 300):
            raise HTTPException(status_code=400, detail="%s must be a short string" % name)
    origin = "%s:%s" % (kind, pid or "import")
    return kind, pid, approved_at, channel, note, origin


def _owner_memory_supersede(conn, key, reason, origin, pid, note):
    row = conn.execute("SELECT * FROM world_belief WHERE key=?", (key,)).fetchone()
    if row is None:
        raise HTTPException(status_code=409, detail="unknown owner memory: %s" % key.rsplit(".", 1)[-1])
    if row["lifecycle_state"] == "SUPERSEDED":
        return False
    now = _wm_now()
    conn.execute(
        "INSERT INTO world_belief_evidence (belief_key, source_class, source_id, source_type, correlation_id,"
        " value_json, epistemic_state, confidence, observed_at, ingested_at, origin_ref, note, superseded)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0)",
        (key, OWNER_MEMORY_SOURCE_CLASS, pid, "OWNER_APPROVED_PROPOSAL", origin, row["value_json"],
         row["epistemic_state"], row["confidence"], None, now, origin, reason + (": " + note if note else "")))
    conn.execute("UPDATE world_belief SET lifecycle_state='SUPERSEDED', updated_at=? WHERE key=?", (now, key))
    _world_trace(conn, origin, key, now, row["lifecycle_state"], "SUPERSEDED", row["epistemic_state"],
                 row["epistemic_state"], row["confidence"], row["confidence_basis"], OWNER_MEMORY_SOURCE_CLASS, reason)
    return True


@app.post("/os/owner-memory")
def post_owner_memory(payload: dict = _Body(default=None), x_lilith_os_write: str = _Header(default=None)):
    """Record one owner-approved memory (assert) or an owner-approved removal (retract). Idempotent per provenance."""
    _require_write_auth(x_lilith_os_write)
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    action = payload.get("action", "assert")
    store = payload.get("store")
    if store not in OWNER_MEMORY_STORES:
        raise HTTPException(status_code=400, detail="store must be user or memory")
    kind, pid, approved_at, channel, note, origin = _owner_memory_provenance(payload.get("provenance"))
    _world_ensure_once()
    conn = db()
    try:
        _ensure_world_schema(conn)
        if action == "retract":
            if kind != "OWNER_APPROVED_PROPOSAL":
                raise HTTPException(status_code=400, detail="only an owner-approved removal retracts")
            entry_id = payload.get("entry_id")
            if not (isinstance(entry_id, str) and _OWNER_MEMORY_ID.match(entry_id)):
                raise HTTPException(status_code=400, detail="entry_id required")
            changed = _owner_memory_supersede(conn, _owner_memory_key(store, entry_id), "owner_approved_removal",
                                              origin, pid, note)
            _ensure_l18_schema(conn)
            _l18_event(conn, "RETRACTED", proposal_id=pid, store=store, entry_id=entry_id, source=channel)
            conn.commit()
            return {"entry_id": entry_id, "action": "retracted" if changed else "noop"}
        if action != "assert":
            raise HTTPException(status_code=400, detail="action must be assert or retract")
        text = payload.get("text")
        if not (isinstance(text, str) and text.strip() and len(text) <= _OWNER_MEMORY_MAX_TEXT):
            raise HTTPException(status_code=400, detail="text must be 1..%d characters" % _OWNER_MEMORY_MAX_TEXT)
        text = text.strip()
        supersedes = payload.get("supersedes") or []
        if not (isinstance(supersedes, list) and all(isinstance(s, str) and _OWNER_MEMORY_ID.match(s) for s in supersedes)):
            raise HTTPException(status_code=400, detail="supersedes must be a list of entry ids")
        if supersedes and kind != "OWNER_APPROVED_PROPOSAL":
            raise HTTPException(status_code=400, detail="only an owner-approved change supersedes")
        entry_id = owner_memory_id(store, text)
        if entry_id in supersedes:
            raise HTTPException(status_code=400, detail="a memory cannot supersede itself")
        key = _owner_memory_key(store, entry_id)
        for old in supersedes:                       # validate every target before writing anything
            if conn.execute("SELECT 1 FROM world_belief WHERE key=?", (_owner_memory_key(store, old),)).fetchone() is None:
                raise HTTPException(status_code=409, detail="unknown owner memory: %s" % old)
        seen = conn.execute("SELECT 1 FROM world_belief_evidence WHERE belief_key=? AND origin_ref=? LIMIT 1",
                            (key, origin)).fetchone()
        if seen:
            result = {"key": key, "action": "noop", "reason": "already_recorded"}
        else:
            result = _world_reconcile(
                conn, OWNER_MEMORY_ENTITY, OWNER_MEMORY_ENTITY, "memory.%s.%s" % (store, entry_id),
                {"entry_id": entry_id, "store": store, "text": text}, "USER_ASSERTED",
                OWNER_MEMORY_SOURCE_CLASS, source_id=pid, source_type=kind, correlation_id=origin,
                observed_at=approved_at, origin_ref=origin, note=" | ".join(x for x in (channel, note) if x) or None)
        superseded = [old for old in supersedes
                      if _owner_memory_supersede(conn, _owner_memory_key(store, old), "owner_approved_replace",
                                                 origin, pid, "superseded by %s" % entry_id)]
        _ensure_l18_schema(conn)          # L18: the learning event for this write (replays restore a missing one)
        _l18_event(conn, "APPROVED" if kind == "OWNER_APPROVED_PROPOSAL" else "IMPORTED", proposal_id=pid,
                   store=store, entry_id=entry_id, text=text, source=channel, at=approved_at)
        for old in supersedes:
            _l18_event(conn, "SUPERSEDED", proposal_id=pid, store=store, entry_id=old, detail="superseded by " + entry_id)
        conn.commit()
        return {"entry_id": entry_id, "action": result.get("action"), "superseded": superseded}
    finally:
        conn.close()


@app.get("/os/owner-memory")
def get_owner_memory(include_superseded: int = 0):
    """Export: every owner-approved memory LILITH OS holds, with its provenance. Needs no Hermes file."""
    _world_ensure_once()
    conn = _world_ro_conn()
    try:
        q = "SELECT * FROM world_belief WHERE entity_type=? AND entity_id=? AND predicate LIKE 'memory.%'"
        if not include_superseded:
            q += " AND lifecycle_state != 'SUPERSEDED'"
        rows = conn.execute(q + " ORDER BY created_at, key", (OWNER_MEMORY_ENTITY, OWNER_MEMORY_ENTITY)).fetchall()
        entries = []
        for r in rows:
            value = json.loads(r["value_json"])
            ev = conn.execute("SELECT source_type, source_id, origin_ref, observed_at, ingested_at, note FROM"
                              " world_belief_evidence WHERE belief_key=? ORDER BY id", (r["key"],)).fetchall()
            entries.append({
                "entry_id": value.get("entry_id"), "store": value.get("store"), "text": value.get("text"),
                "lifecycle_state": r["lifecycle_state"], "epistemic_state": r["epistemic_state"],
                "created_at": r["created_at"], "updated_at": r["updated_at"],
                "provenance": [{"kind": e["source_type"], "proposal_id": e["source_id"], "origin_ref": e["origin_ref"],
                                "approved_at": e["observed_at"], "recorded_at": e["ingested_at"], "note": e["note"]}
                               for e in ev]})
        return {"entries": entries, "count": len(entries)}
    finally:
        conn.close()

# ============================================================================
# END OWNER MEMORY
# ============================================================================


# ============================================================================
# BEGIN L18 LEARNING EVENTS — owner-memory learning stream  [additive; append-only]
# Owner decision 2026-11-06: L18 owns learning events and provenance; the World Model owns the resulting beliefs.
# Every owner-memory write records its event in the SAME transaction (APPROVED / IMPORTED / SUPERSEDED / RETRACTED);
# PROPOSED and REJECTED come from the runtime (snapshot job, /memory reject) through POST /os/learning-events.
# Events are idempotent (stable event_id). Separate from the closed Slice 15A career ledger (learning_store.py).
# ============================================================================

L18_EVENT_KINDS = ("PROPOSED", "REJECTED", "APPROVED", "IMPORTED", "SUPERSEDED", "RETRACTED")
L18_RUNTIME_KINDS = ("PROPOSED", "REJECTED")
_l18_schema_ready = False


def _ensure_l18_schema(conn):
    global _l18_schema_ready
    if _l18_schema_ready:
        return
    conn.executescript(
        "CREATE TABLE IF NOT EXISTS l18_learning_event ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,"
        " proposal_id TEXT, store TEXT, entry_id TEXT, text TEXT, source TEXT, at TEXT NOT NULL, detail TEXT);"
        "CREATE INDEX IF NOT EXISTS ix_l18_event_kind ON l18_learning_event(kind, at);"
        "CREATE INDEX IF NOT EXISTS ix_l18_event_proposal ON l18_learning_event(proposal_id);")
    conn.commit()
    _l18_schema_ready = True


def _l18_event(conn, kind, *, proposal_id=None, store=None, entry_id=None, text=None, source=None, detail=None, at=None):
    """Insert one learning event unless the same one exists. Does not commit (the caller's transaction does)."""
    norm = " ".join(str(text).split()) if text else ""
    event_id = "l18_" + _hashlib.sha256("|".join((kind, proposal_id or "", store or "", entry_id or "", norm))
                                         .encode("utf-8")).hexdigest()[:24]
    conn.execute(
        "INSERT OR IGNORE INTO l18_learning_event (event_id, kind, proposal_id, store, entry_id, text, source, at, detail)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (event_id, kind, proposal_id, store, entry_id, text, source, at or _wm_now(), detail))
    return event_id


@app.post("/os/learning-events")
def post_learning_events(payload: dict = _Body(default=None), x_lilith_os_write: str = _Header(default=None)):
    """Runtime learning events: a proposal was staged (PROPOSED) or the owner rejected it (REJECTED)."""
    _require_write_auth(x_lilith_os_write)
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    kind, pid = payload.get("kind"), payload.get("proposal_id")
    if kind not in L18_RUNTIME_KINDS:
        raise HTTPException(status_code=400, detail="kind must be PROPOSED or REJECTED")
    if not (isinstance(pid, str) and _OWNER_MEMORY_PROPOSAL.match(pid)):
        raise HTTPException(status_code=400, detail="proposal_id required")
    items = payload.get("items")
    if not (isinstance(items, list) and 0 < len(items) <= 20):
        raise HTTPException(status_code=400, detail="items must list 1..20 writes")
    clean = []
    for it in items:
        if not isinstance(it, dict) or it.get("store") not in OWNER_MEMORY_STORES:
            raise HTTPException(status_code=400, detail="each item needs store user or memory")
        action, text = it.get("action"), it.get("text")
        if action not in ("add", "replace", "remove"):
            raise HTTPException(status_code=400, detail="item action must be add, replace or remove")
        if not (isinstance(text, str) and text.strip() and len(text) <= _OWNER_MEMORY_MAX_TEXT):
            raise HTTPException(status_code=400, detail="item text must be 1..%d characters" % _OWNER_MEMORY_MAX_TEXT)
        clean.append((it["store"], action, text.strip()))
    source = payload.get("source")
    if source is not None and not (isinstance(source, str) and len(source) <= 100):
        raise HTTPException(status_code=400, detail="source must be a short string")
    conn = db()
    try:
        _ensure_l18_schema(conn)
        ids = [_l18_event(conn, kind, proposal_id=pid, store=s, text=t, source=source, detail=a) for s, a, t in clean]
        conn.commit()
        return {"recorded": ids}
    finally:
        conn.close()


@app.get("/os/learning-events")
def get_learning_events(kind: str = None, limit: int = 500):
    """Export the learning stream (oldest first). Needs no Hermes file. A read never writes (no schema creation)."""
    conn = _world_ro_conn()
    try:
        q, args = "SELECT * FROM l18_learning_event", []
        if kind:
            q += " WHERE kind=?"; args.append(kind)
        q += " ORDER BY id LIMIT ?"; args.append(max(1, min(int(limit), 5000)))
        try:
            rows = conn.execute(q, args).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc):
                raise
            rows = []
        return {"events": [{k: r[k] for k in ("event_id", "kind", "proposal_id", "store", "entry_id", "text", "source",
                                              "at", "detail")} for r in rows], "count": len(rows)}
    finally:
        conn.close()

# ============================================================================
# END L18 LEARNING EVENTS
# ============================================================================


# ============================================================================
# CAREER NOTIFY (Phase A4-c1a): stage-change notifications for a separate sender
# ============================================================================
#
# The career watcher sends the Discord message for a stage change itself today, so it holds the Discord credential.
# A4 runs the watcher as its own identity, without that credential. These two routes let a separate sender deliver
# the same messages:
#   * one scoped credential, LILITH_OS_CAREER_NOTIFY_TOKEN, in header x-lilith-os-career-notify. It opens these two
#     routes and nothing else. No other credential opens them: not the career-intake or general tokens, not loopback
#     trust, not the open read or write modes. It cannot record, merge or read anything else;
#   * GET /career/notifications/pending: a closed projection of pending career stage-change audit rows (the fields of
#     today's Discord message), over a read-only connection. Rows older than CAREER_NOTIFY_WINDOW_HOURS are expired:
#     never offered, never changed, so a backlog the old watcher left pending is not delivered late. Rows whose
#     application no longer exists are skipped, as the old watcher skipped them. Applications erased by FORGET are
#     never offered; an unreadable or in-progress erasure ledger refuses (503);
#   * POST /career/notifications/sent: marks pending rows sent, by exact audit id, as /career/intake/notified does.
#     Only pending career stage-change rows change; a replay changes nothing.
# Unset or short token: the routes refuse (503) and touch nothing.

CAREER_NOTIFY_HEADER = "x-lilith-os-career-notify"
_CAREER_NOTIFY_READS = frozenset({"/career/notifications/pending"})
CAREER_NOTIFY_WINDOW_HOURS = 48
CAREER_NOTIFY_MAX = 50
CAREER_NOTIFY_FIELDS = ("audit_id", "application_id", "company", "role", "previous_stage", "new_stage", "confidence",
                        "created_at")
_CAREER_NOTIFY_PENDING = ("app = 'career' AND action = 'stage_change'"
                          " AND json_extract(metadata_json, '$.notification_pending') = 1"
                          " AND COALESCE(json_extract(metadata_json, '$.notification_sent'), 0) != 1")


def _career_notify_decision(credential):
    """None to allow, or (status, detail). Pure, so it is tested without an HTTP client."""
    expected = _os.getenv("LILITH_OS_CAREER_NOTIFY_TOKEN", "")
    if len(expected) < 32:
        return 503, "CAREER_NOTIFY_UNCONFIGURED"
    if not isinstance(credential, str) or not _hmac.compare_digest(credential.encode("utf-8"), expected.encode("utf-8")):
        return 401, "CAREER_NOTIFY_NOT_AUTHENTICATED"
    return None


def _require_career_notify(credential) -> None:
    blocked = _career_notify_decision(credential)
    if blocked:
        raise HTTPException(status_code=blocked[0], detail=blocked[1])


def _career_notify_row(row, guard):
    """One audit row as a notification, or None to skip it."""
    audit_id, entity_id, created_at, confidence, before_json, after_json = row
    try:
        app_id = int(entity_id)
        before, after = json.loads(before_json or "{}"), json.loads(after_json or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(before, dict) or not isinstance(after, dict):
        return None
    if _world_tombstoned(guard, "career.application", app_id):
        return None
    new_stage = after.get("stage")
    if new_stage not in CAREER_VALID_STAGES:
        return None
    previous = before.get("stage")
    return {"audit_id": audit_id, "application_id": app_id,
            "company": str(after.get("company") or "Unknown")[:200], "role": str(after.get("role") or "")[:300],
            "previous_stage": previous if previous in CAREER_VALID_STAGES else None, "new_stage": new_stage,
            "confidence": float(confidence or 0.0), "created_at": created_at}


@app.get("/career/notifications/pending")
def career_notifications_pending(x_lilith_os_career_notify: str = _Header(default=None)):
    """Pending career stage-change notifications, oldest first."""
    _require_career_notify(x_lilith_os_career_notify)
    try:
        guard = _world_erasure_guard()
    except Exception:
        raise HTTPException(status_code=503, detail="CAREER_NOTIFY_ERASURE_UNAVAILABLE")
    conn = _learning_ro_conn()
    try:
        rows = conn.execute(
            "SELECT a.id, a.entity_id, a.timestamp, a.confidence, a.before_json, a.after_json FROM os_audit_log a"
            f" WHERE {_CAREER_NOTIFY_PENDING}"
            " AND julianday(a.timestamp) >= julianday('now', ?)"
            " AND EXISTS (SELECT 1 FROM job_applications ja WHERE CAST(ja.id AS TEXT) = a.entity_id)"
            " ORDER BY a.id LIMIT ?", (f"-{CAREER_NOTIFY_WINDOW_HOURS} hours", CAREER_NOTIFY_MAX)).fetchall()
    except sqlite3.Error:
        raise HTTPException(status_code=503, detail="SOURCE_UNAVAILABLE")
    finally:
        conn.close()
    out = [n for n in (_career_notify_row(r, guard) for r in rows) if n is not None]
    conn = _learning_ro_conn()
    try:                                   # never announce an owner-hidden application (ADR-0017)
        idx = _cc_index(conn)
        hidden = _cc_hidden_app_ids(conn, idx) if not idx.empty else set()
    except sqlite3.Error:
        raise HTTPException(status_code=503, detail="SOURCE_UNAVAILABLE")
    finally:
        conn.close()
    out = [n for n in out if n["application_id"] not in hidden]
    return {"notifications": out, "window_hours": CAREER_NOTIFY_WINDOW_HOURS}


@app.post("/career/notifications/sent")
def career_notifications_sent(payload: dict = _Body(default=None), x_lilith_os_career_notify: str = _Header(default=None)):
    """Mark delivered notifications sent, by exact audit id. Only pending career stage-change rows change."""
    _require_career_notify(x_lilith_os_career_notify)
    ids = payload.get("audit_ids") if isinstance(payload, dict) else None
    if not (isinstance(ids, list) and 0 < len(ids) <= CAREER_NOTIFY_MAX
            and all(isinstance(i, int) and not isinstance(i, bool) and i > 0 for i in ids)):
        raise HTTPException(status_code=400, detail=f"audit_ids must list 1..{CAREER_NOTIFY_MAX} positive integers")
    if not Path(DB).is_file():   # never create the store
        raise HTTPException(status_code=503, detail="SOURCE_UNAVAILABLE")
    conn = _career_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        n = 0
        for audit_id in sorted(set(ids)):
            n += conn.execute(
                "UPDATE os_audit_log SET metadata_json = json_set(COALESCE(metadata_json, '{}'),"
                " '$.notification_pending', 0, '$.notification_sent', 1)"
                f" WHERE id = ? AND {_CAREER_NOTIFY_PENDING}", (audit_id,)).rowcount
        conn.execute("COMMIT")
        return {"updated": n}
    except sqlite3.Error:
        conn.execute("ROLLBACK") if conn.in_transaction else None
        raise HTTPException(status_code=503, detail="SOURCE_UNAVAILABLE")
    finally:
        conn.close()

# ============================================================================
# END CAREER NOTIFY
# ============================================================================


# ============================================================================
# CAREER INTAKE (Phase A2): the career watcher's only write path into lilith.db
# ============================================================================
#
# The watcher used to open lilith.db itself. These routes reproduce its writes exactly
# (career_extractor_v2.save_classification and career_watcher.audit_stage_changes /
# notify_stage_changes), so its data semantics are unchanged, but they run inside the Core API:
#   * one narrowly scoped credential, LILITH_OS_CAREER_INTAKE_TOKEN, in header x-lilith-os-career-intake;
#     no other credential is accepted here (not the general write token), and loopback trust does NOT apply;
#   * a batch is one BEGIN IMMEDIATE transaction: all of it commits or none of it does;
#   * idempotent on the Gmail message id (the same key the extractor used); a replayed or concurrent batch
#     records each message at most once;
#   * stage-change audit rows are written in the same transaction as the change they describe.
# Unset or short token: the routes refuse (503) and touch nothing.

CAREER_INTAKE_HEADER = "x-lilith-os-career-intake"
CAREER_VALID_STAGES = frozenset({"discovered", "applied", "recruiter_contact", "screening", "assessment", "interview",
                                 "final_interview", "offer", "rejected", "withdrawn", "closed"})
CAREER_IMPORTANT_STAGES = frozenset({"recruiter_contact", "screening", "assessment", "interview", "final_interview",
                                     "offer", "rejected"})
CAREER_STAGE_ORDER = {"discovered": 0, "applied": 1, "recruiter_contact": 2, "screening": 3, "assessment": 4,
                      "interview": 5, "final_interview": 6, "offer": 7, "rejected": 100, "withdrawn": 100, "closed": 100}
CAREER_ALWAYS_ADVANCE = frozenset({"rejected", "withdrawn", "closed", "offer"})
_CAREER_MAX_ITEMS = 200
_CAREER_MAX_IDS = 500


def _require_career_intake_auth(credential) -> None:
    expected = _os.getenv("LILITH_OS_CAREER_INTAKE_TOKEN", "")
    if len(expected) < 32:
        raise HTTPException(status_code=503, detail="CAREER_INTAKE_UNCONFIGURED")
    if not isinstance(credential, str) or not _hmac.compare_digest(credential.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="CAREER_INTAKE_NOT_AUTHENTICATED")


def _career_str(value, limit, *, required=False, name="value"):
    if value is None or value == "":
        if required:
            raise HTTPException(status_code=400, detail=f"{name} required")
        return None
    if not isinstance(value, str) or len(value) > limit:
        raise HTTPException(status_code=400, detail=f"{name} must be a string of at most {limit} characters")
    return value


def _career_item(raw) -> dict:
    """Validate one classified message. Shapes follow career_extractor_v2 exactly."""
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail="each item must be an object")
    msg, cls, party = raw.get("message"), raw.get("classification"), raw.get("counterparty") or {}
    if not isinstance(msg, dict) or not isinstance(cls, dict) or not isinstance(party, dict):
        raise HTTPException(status_code=400, detail="item needs message, classification and counterparty objects")
    stage = cls.get("stage")
    if stage not in CAREER_VALID_STAGES:
        raise HTTPException(status_code=400, detail="classification.stage is not a valid career stage")
    conf = cls.get("confidence")
    if isinstance(conf, bool) or not isinstance(conf, (int, float)) or not 0.0 <= float(conf) <= 1.0:
        raise HTTPException(status_code=400, detail="classification.confidence must be a number from 0 to 1")
    source = cls.get("source")
    if source not in ("python", "lilith"):
        raise HTTPException(status_code=400, detail="classification.source must be python or lilith")
    return {
        "message": {
            "account": _career_str(msg.get("account"), 40, required=True, name="message.account"),
            "message_id": _career_str(msg.get("message_id"), 200, required=True, name="message.message_id"),
            "thread_id": _career_str(msg.get("thread_id"), 200, name="message.thread_id"),
            "subject": _career_str(msg.get("subject"), 1000, name="message.subject"),
            "snippet": _career_str(msg.get("snippet"), 4000, name="message.snippet"),
        },
        "classification": {
            "company": _career_str(cls.get("company"), 500, name="classification.company"),
            "domain": _career_str(cls.get("domain"), 255, name="classification.domain"),
            "role": _career_str(cls.get("role"), 500, name="classification.role"),
            "recruiter_name": _career_str(cls.get("recruiter_name"), 300, name="classification.recruiter_name"),
            "stage": stage, "confidence": float(conf), "source": source,
        },
        "counterparty": {
            "name": _career_str(party.get("name"), 300, name="counterparty.name"),
            "email": _career_str(party.get("email"), 320, name="counterparty.email"),
        },
    }


def _career_should_advance(current, new) -> bool:
    if current == new:
        return False
    if new in CAREER_ALWAYS_ADVANCE:
        return True
    return CAREER_STAGE_ORDER.get(new, 0) > CAREER_STAGE_ORDER.get(current, 0)


def _career_ensure_company(conn, name, domain):
    if not name:
        return None
    row = conn.execute("SELECT id FROM companies WHERE lower(name) = lower(?) LIMIT 1", (name,)).fetchone()
    if row:
        return row[0]
    return conn.execute("INSERT INTO companies(name, domain) VALUES (?, ?)", (name[:160], domain)).lastrowid


def _career_ensure_person(conn, name, email, company_id):
    if not email:
        return None
    row = conn.execute("SELECT id FROM people WHERE lower(email) = lower(?) LIMIT 1", (email,)).fetchone()
    if row:
        conn.execute("UPDATE people SET name = COALESCE(name, ?), company_id = COALESCE(company_id, ?),"
                     " updated_at = CURRENT_TIMESTAMP WHERE id = ?", (name, company_id, row[0]))
        return row[0]
    return conn.execute("INSERT INTO people(name, email, company_id) VALUES (?, ?, ?)", (name, email, company_id)).lastrowid


def _career_already_processed(conn, message_id) -> bool:
    return conn.execute("SELECT 1 FROM career_activities WHERE source_message_id = ? LIMIT 1",
                        (message_id,)).fetchone() is not None


def _career_save(conn, item) -> dict:
    """career_extractor_v2.save_classification, statement for statement."""
    msg, cls, party = item["message"], item["classification"], item["counterparty"]
    company_id = _career_ensure_company(conn, cls["company"], cls["domain"])
    recruiter_id = _career_ensure_person(conn, cls["recruiter_name"] or party["name"], party["email"], company_id)
    existing = None
    if company_id and cls["role"]:
        existing = conn.execute("SELECT id, stage FROM job_applications WHERE company_id = ? AND lower(role_title) = lower(?)"
                                " AND status = 'active' ORDER BY last_activity DESC LIMIT 1",
                                (company_id, cls["role"])).fetchone()
    previous_stage = None
    if existing:
        app_id, previous_stage = existing[0], existing[1]
        stage_changed = _career_should_advance(previous_stage, cls["stage"])
        if stage_changed:
            conn.execute("UPDATE job_applications SET stage = ?, confidence = MAX(confidence, ?),"
                         " recruiter_id = COALESCE(recruiter_id, ?), last_activity = CURRENT_TIMESTAMP WHERE id = ?",
                         (cls["stage"], cls["confidence"], recruiter_id, app_id))
        else:
            conn.execute("UPDATE job_applications SET recruiter_id = COALESCE(recruiter_id, ?),"
                         " last_activity = CURRENT_TIMESTAMP WHERE id = ?", (recruiter_id, app_id))
        status = "updated"
    else:
        app_id = conn.execute("INSERT INTO job_applications(company_id, role_title, stage, source, source_account,"
                              " confidence, recruiter_id, status) VALUES (?, ?, ?, 'gmail', ?, ?, ?, 'active')",
                              (company_id, cls["role"] or "Unknown Role", cls["stage"], msg["account"], cls["confidence"],
                               recruiter_id)).lastrowid
        stage_changed = cls["stage"] in CAREER_IMPORTANT_STAGES
        status = "created"
    conn.execute("INSERT INTO career_activities(application_id, activity_type, title, details, source, source_message_id,"
                 " source_thread_id, confidence) VALUES (?, ?, ?, ?, 'gmail', ?, ?, ?)",
                 (app_id, cls["stage"], msg["subject"], msg["snippet"], msg["message_id"], msg["thread_id"],
                  cls["confidence"]))
    payload = {"account": msg["account"], "message_id": msg["message_id"], "thread_id": msg["thread_id"],
               "classification_source": cls["source"]}
    conn.execute("INSERT INTO career_events(event_type, entity_type, entity_id, source, confidence, payload_json)"
                 " VALUES (?, 'job_application', ?, 'gmail', ?, ?)",
                 (f"career.{cls['stage']}", app_id, cls["confidence"], json.dumps(payload, ensure_ascii=False)))
    out = {"message_id": msg["message_id"], "status": status, "application_id": app_id, "stage_changed": stage_changed}
    if stage_changed:
        out["change"] = _career_audit_stage_change(conn, app_id, previous_stage, cls)
    return out


def _career_audit_stage_change(conn, app_id, previous_stage, cls) -> dict:
    """career_watcher.audit_stage_changes, now inside the same transaction as the change."""
    row = conn.execute("SELECT ja.id, COALESCE(c.name, 'Unknown') AS company, ja.role_title, ja.stage, ja.source_account"
                       " FROM job_applications ja LEFT JOIN companies c ON c.id = ja.company_id WHERE ja.id = ?",
                       (app_id,)).fetchone()
    company, role, source_account = row[1], row[2], row[4]
    metadata = {"source": cls["source"], "source_account": source_account, "external_action": False,
                "notification_pending": True}
    audit_id = conn.execute(
        "INSERT INTO os_audit_log(app, action, entity_type, entity_id, actor, confidence, reason, before_json, after_json,"
        " reversible, metadata_json) VALUES('career', 'stage_change', 'job_application', ?, ?, ?, ?, ?, ?, 1, ?)",
        (str(app_id), "python" if cls["source"] == "python" else "lilith", cls["confidence"],
         f"Career stage changed from {previous_stage or 'new'} to {cls['stage']}",
         json.dumps({"stage": previous_stage}, ensure_ascii=False),
         json.dumps({"stage": cls["stage"], "company": company, "role": role}, ensure_ascii=False),
         json.dumps(metadata, ensure_ascii=False))).lastrowid
    return {"audit_id": audit_id, "application_id": app_id, "previous_stage": previous_stage, "new_stage": cls["stage"],
            "source": cls["source"], "confidence": cls["confidence"], "company": company, "role": role}


def _career_conn():
    conn = sqlite3.connect(DB, timeout=30, isolation_level=None)
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


@app.post("/career/intake/seen")
def career_intake_seen(payload: dict = _Body(default=None), x_lilith_os_career_intake: str = _Header(default=None)):
    """Which of these Gmail message ids are already recorded (lets the watcher skip model calls)."""
    _require_career_intake_auth(x_lilith_os_career_intake)
    ids = payload.get("message_ids") if isinstance(payload, dict) else None
    if not (isinstance(ids, list) and len(ids) <= _CAREER_MAX_IDS
            and all(isinstance(i, str) and 0 < len(i) <= 200 for i in ids)):
        raise HTTPException(status_code=400, detail=f"message_ids must list at most {_CAREER_MAX_IDS} ids")
    conn = _career_conn()
    try:
        idx = _cc_index(conn)
        quarantined = sorted({i for i in ids if idx.message_hidden(i)})   # CI-3: never classified, never recorded
        return {"seen": sorted({i for i in ids if _career_already_processed(conn, i)} | set(quarantined)),
                "quarantined": quarantined}
    finally:
        conn.close()


@app.post("/career/intake")
def career_intake(payload: dict = _Body(default=None), x_lilith_os_career_intake: str = _Header(default=None)):
    """Record a batch of classified career messages in one transaction."""
    _require_career_intake_auth(x_lilith_os_career_intake)
    raw = payload.get("items") if isinstance(payload, dict) else None
    if not (isinstance(raw, list) and 0 < len(raw) <= _CAREER_MAX_ITEMS):
        raise HTTPException(status_code=400, detail=f"items must list 1..{_CAREER_MAX_ITEMS} classified messages")
    items = [_career_item(r) for r in raw]  # validate everything before touching the database
    conn = _career_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            results, seen_now = [], set()
            idx = _cc_index(conn)
            for item in items:
                mid = item["message"]["message_id"]
                if idx.message_hidden(mid):          # CI-3: an owner-quarantined (or retracted) message is refused
                    results.append({"message_id": mid, "status": "quarantined"})
                    continue
                if mid in seen_now or _career_already_processed(conn, mid):
                    results.append({"message_id": mid, "status": "duplicate"})
                    continue
                seen_now.add(mid)
                results.append(_career_save(conn, item))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    except sqlite3.Error:
        raise HTTPException(status_code=503, detail="CAREER_INTAKE_STORE_UNAVAILABLE")
    finally:
        conn.close()
    changes = [r.pop("change") for r in results if "change" in r]
    return {"results": results, "stage_changes": changes,
            "recorded": sum(r["status"] not in ("duplicate", "quarantined") for r in results),
            "duplicates": sum(r["status"] == "duplicate" for r in results),
            "quarantined": sum(r["status"] == "quarantined" for r in results)}


@app.post("/career/intake/notified")
def career_intake_notified(payload: dict = _Body(default=None), x_lilith_os_career_intake: str = _Header(default=None)):
    """Mark stage-change audit rows as notified (career_watcher.notify_stage_changes)."""
    _require_career_intake_auth(x_lilith_os_career_intake)
    ids = payload.get("audit_ids") if isinstance(payload, dict) else None
    if not (isinstance(ids, list) and 0 < len(ids) <= _CAREER_MAX_ITEMS
            and all(isinstance(i, int) and not isinstance(i, bool) and i > 0 for i in ids)):
        raise HTTPException(status_code=400, detail="audit_ids must list positive integers")
    conn = _career_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        n = 0
        for audit_id in ids:  # only career stage-change rows can be marked through this route
            n += conn.execute(
                "UPDATE os_audit_log SET metadata_json = json_set(COALESCE(metadata_json, '{}'),"
                " '$.notification_pending', 0, '$.notification_sent', 1)"
                " WHERE id = ? AND app = 'career' AND action = 'stage_change'", (audit_id,)).rowcount
        conn.execute("COMMIT")
        return {"updated": n}
    except sqlite3.Error:
        conn.execute("ROLLBACK") if conn.in_transaction else None
        raise HTTPException(status_code=503, detail="CAREER_INTAKE_STORE_UNAVAILABLE")
    finally:
        conn.close()

# ============================================================================
# END CAREER INTAKE
# ============================================================================

# ============================================================================
# CAREER RESOLVER (Phase A2b): the entity resolver's only route into lilith.db
# ============================================================================
#
# entity_resolver.py used to open lilith.db itself, read every application, and (with --apply) merge duplicate
# applications in one transaction per pass. Its candidate search and model check stay in the resolver; reading and
# merging move here, and the API decides independently whether a merge is allowed:
#   * one narrowly scoped credential, LILITH_OS_CAREER_RESOLVER_TOKEN, in header x-lilith-os-career-resolver; it is
#     not the career-intake credential, not the general write token, and loopback trust does NOT apply;
#   * the snapshot is a closed projection of the columns the resolver reads, over a read-only connection, with one
#     revision digest per application;
#   * TRUST BOUNDARY. The caller's confidence and reason are recorded as its claim, never as authorization. Only
#     strong deterministic matches, evaluated independently here, can be merged automatically:
#       - both records must still have the revisions the decision was made on (else 409, stale: decide again);
#       - source must be python: model-derived (medium-evidence) matches stay reviewable proposals (403 if sent);
#       - at least one record is ambiguous, the recomputed score is >= 8 and the keeper is the one the resolver's
#         keeper rule chooses (else 403: an honest resolver never sends it);
#       - then the API's own, stricter policy, under which a merge is applied or HELD (reported, nothing changed):
#         the erasure ledger is configured (FORGET can be checked); neither record is protected (FORGET tombstone, owner-asserted or verified belief); neither has World Model
#         beliefs (identity supersession does not exist yet, so a merge would orphan them); the companies and roles
#         do not conflict; the evidence is anchored (same thread in the same account, or the same company) and is
#         still >= 8 without the recruiter signal or a cross-account thread match; and the ambiguous record has no
#         competing candidate that also scores >= 8;
#     so arbitrary or unrelated applications cannot be merged, whatever the caller claims;
#   * a merge batch (one resolver pass) is one BEGIN IMMEDIATE transaction; the erasure guard is read under the write
#     lock and again before COMMIT, and any change rolls the whole pass back;
#   * each merge does what merge_apps() did (activities and application events move to the keeper; the keeper takes
#     the furthest stage; the duplicate application row is removed) and writes the same entity_merge audit row in the
#     same transaction. The audit row's metadata also records the evidence the API recomputed and a reversal record:
#     the removed row in full, the keeper's prior stage and last_activity, the moved activity and event ids, and
#     digests of the keeper's full post-merge state. Activities (the source evidence) and events are moved, never
#     deleted. The internal reversal (no route) refuses unless that post-merge state is unchanged;
#   * a replayed merge whose audit row already exists is reported as already_applied and not repeated.
# Unset or short token: the routes refuse (503) and touch nothing.

CAREER_RESOLVER_HEADER = "x-lilith-os-career-resolver"
# entity_resolver.STAGE_ORDER (it differs from the intake order: terminal stages are 99, unknown stages 0).
_RESOLVER_STAGE_ORDER = {"discovered": 0, "applied": 1, "recruiter_contact": 2, "screening": 3, "assessment": 4,
                         "interview": 5, "final_interview": 6, "offer": 7, "rejected": 99, "withdrawn": 99, "closed": 99}
_RESOLVER_AMBIGUOUS_COMPANIES = {None, "", "Unknown"}
_RESOLVER_GENERIC_ROLES = {None, "", "Unknown Role", "DevOps", "your application", "application", "position",
                           "opportunity"}
_RESOLVER_OCCUPATIONS = {"analyst": "analyst", "architect": "architect", "engineer": "engineer",
                         "developer": "developer", "consultant": "consultant", "administrator": "administrator",
                         "specialist": "specialist"}
_RESOLVER_SUBJECT_STOP = {"the", "a", "an", "and", "for", "to", "your", "application", "job", "role", "position",
                          "interview", "recruitment"}
RESOLVER_AUTO_APPLY_CONFIDENCE = 0.95
_RESOLVER_PYTHON_SCORE = 8
_RESOLVER_RECRUITER_POINTS = 4   # entity_resolver.deterministic_score's weight for same_recruiter
_RESOLVER_THREAD_POINTS = 6      # ... and for same_thread
_RESOLVER_MAX_MERGES = 50
_RESOLVER_MAX_APPLICATIONS = 2000
_RESOLVER_APPLICATION_FIELDS = ("id", "role_title", "stage", "company_id", "company", "source_account",
                                "recruiter_id", "recruiter_email", "recruiter_name")
_RESOLVER_ACTIVITY_FIELDS = ("id", "activity_type", "title", "source_message_id", "source_thread_id", "confidence")
_RESOLVER_PROTECTED_EPISTEMIC = ("USER_ASSERTED", "VERIFIED")


def _require_career_resolver_auth(credential) -> None:
    expected = _os.getenv("LILITH_OS_CAREER_RESOLVER_TOKEN", "")
    if len(expected) < 32:
        raise HTTPException(status_code=503, detail="CAREER_RESOLVER_UNCONFIGURED")
    if not isinstance(credential, str) or not _hmac.compare_digest(credential.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="CAREER_RESOLVER_NOT_AUTHENTICATED")


# ---- the resolver's deterministic evidence, recomputed here (entity_resolver.py, function for function) ----

def _resolver_norm(value):
    return re.sub(r"\s+", " ", (value or "").strip().lower())


def _resolver_norm_role(value):
    value = _resolver_norm(value).replace("/", " ").replace("-", " ")
    value = re.sub(r"\b(senior|sr|junior|jr)\b", "", value)
    value = re.sub(r"\b(engineer|engineering)\b", "", value)
    return re.sub(r"\s+", " ", value).strip()


def _resolver_occupation(original):
    lower = _resolver_norm(original)
    for token, family in _RESOLVER_OCCUPATIONS.items():
        if token in lower:
            return family
    if "site reliability" in lower or lower == "sre":
        return "sre"
    return None


def _resolver_role_compatible(a, b):
    if not a or not b or a in _RESOLVER_GENERIC_ROLES or b in _RESOLVER_GENERIC_ROLES:
        return False
    na, nb = _resolver_norm_role(a), _resolver_norm_role(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    oa, ob = _resolver_occupation(a), _resolver_occupation(b)
    if oa and ob and oa != ob:
        return False
    for family in ("devops", "cloud", "security"):
        if family in na and family in nb:
            return bool(oa and ob and oa == ob)
    return False


def _resolver_overlap_score(a, b):
    if not a or not b:
        return 0
    overlap = ((set(re.findall(r"[a-z0-9]+", _resolver_norm(a))) - _RESOLVER_SUBJECT_STOP)
               & (set(re.findall(r"[a-z0-9]+", _resolver_norm(b))) - _RESOLVER_SUBJECT_STOP))
    return 2 if len(overlap) >= 3 else 1 if overlap else 0


def _resolver_score(app_a, act_a, app_b, act_b):
    """entity_resolver.deterministic_score."""
    score, reasons = 0, []
    ta = {x["source_thread_id"] for x in act_a if x.get("source_thread_id")}
    tb = {x["source_thread_id"] for x in act_b if x.get("source_thread_id")}
    if ta and tb and ta & tb:
        score += 6
        reasons.append("same_thread")
    ea, eb = _resolver_norm(app_a.get("recruiter_email")), _resolver_norm(app_b.get("recruiter_email"))
    if ea and eb and ea == eb:
        score += 4
        reasons.append("same_recruiter")
    if _resolver_role_compatible(app_a.get("role_title"), app_b.get("role_title")):
        score += 3
        reasons.append("compatible_role")
    sa = {_resolver_norm(x["title"]) for x in act_a if x.get("title")}
    sb = {_resolver_norm(x["title"]) for x in act_b if x.get("title")}
    best = max([_resolver_overlap_score(x, y) for x in sa for y in sb] or [0])
    if best:
        score += best
        reasons.append("subject_overlap")
    sta, stb = app_a.get("stage"), app_b.get("stage")
    if sta and stb and abs(_RESOLVER_STAGE_ORDER.get(sta, 0) - _RESOLVER_STAGE_ORDER.get(stb, 0)) <= 3:
        score += 1
        reasons.append("stage_progression")
    if app_a.get("company_id") and app_b.get("company_id") and app_a["company_id"] == app_b["company_id"]:
        score += 5
        reasons.append("same_company")
    return score, reasons


def _resolver_ambiguous(app_row):
    return app_row.get("company") in _RESOLVER_AMBIGUOUS_COMPANIES or app_row.get("role_title") in _RESOLVER_GENERIC_ROLES


def _resolver_quality(app_row, activities):
    return ((5 if app_row.get("company") not in _RESOLVER_AMBIGUOUS_COMPANIES else 0)
            + (4 if app_row.get("role_title") not in _RESOLVER_GENERIC_ROLES else 0)
            + (2 if app_row.get("recruiter_email") else 0) + min(len(activities), 5))


def _resolver_keeper(a, aa, b, bb):
    """entity_resolver.choose_keeper: (keep_id, remove_id)."""
    qa, qb = _resolver_quality(a, aa), _resolver_quality(b, bb)
    if qa != qb:
        return (a["id"], b["id"]) if qa > qb else (b["id"], a["id"])
    return min(a["id"], b["id"]), max(a["id"], b["id"])


# ---- reads ----

def _resolver_applications(conn, ids=None) -> list:
    """entity_resolver.load_apps, column for column."""
    where, args = ("", ()) if ids is None else (" WHERE ja.id IN (%s)" % ",".join("?" * len(ids)), tuple(ids))
    rows = conn.execute(
        "SELECT ja.id, ja.role_title, ja.stage, ja.company_id, c.name AS company, ja.source_account, ja.recruiter_id,"
        " p.email AS recruiter_email, p.name AS recruiter_name FROM job_applications ja"
        " LEFT JOIN companies c ON c.id = ja.company_id LEFT JOIN people p ON p.id = ja.recruiter_id" + where +
        " ORDER BY ja.id", args).fetchall()
    return [dict(zip(_RESOLVER_APPLICATION_FIELDS, r)) for r in rows]


def _resolver_activities(conn, app_id) -> list:
    """entity_resolver.load_activities, column for column."""
    rows = conn.execute(
        "SELECT id, activity_type, title, source_message_id, source_thread_id, confidence FROM career_activities"
        " WHERE application_id = ? ORDER BY occurred_at ASC, id ASC", (app_id,)).fetchall()
    return [dict(zip(_RESOLVER_ACTIVITY_FIELDS, r)) for r in rows]


def _resolver_revision(app_row, activities) -> str:
    """Digest of exactly what the resolver decides on. Any change to the record or its activities changes it."""
    body = json.dumps({"application": app_row, "activities": activities}, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)
    return _hashlib.sha256(body.encode("utf-8")).hexdigest()


def _resolver_safe_summary(app_row, activities) -> dict:
    """entity_resolver.safe_summary, so the audit "before" payload is unchanged."""
    return {
        "id": app_row["id"], "company": app_row.get("company"), "role": app_row.get("role_title"),
        "stage": app_row.get("stage"), "inbox": app_row.get("source_account"),
        "recruiter_email": app_row.get("recruiter_email"), "recruiter_name": app_row.get("recruiter_name"),
        "threads": sorted({a["source_thread_id"] for a in activities if a.get("source_thread_id")}),
        "subjects": [a["title"] for a in activities[:5] if a.get("title")],
    }


# ---- protection: Privacy/FORGET and owner-asserted state ----

def _resolver_erasure_guard():
    try:
        return _world_erasure_guard()
    except Exception:
        raise HTTPException(status_code=503, detail="CAREER_RESOLVER_ERASURE_LEDGER_UNREADABLE")


def _resolver_protection(conn, guard, app_id):
    """Why this application may not take part in a merge, or None."""
    if _world_tombstoned(guard, "career.application", app_id):
        return "erased by FORGET"
    has_world = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'world_belief'").fetchone()
    if has_world and conn.execute(
            "SELECT 1 FROM world_belief WHERE entity_type = 'career.application' AND entity_id = ?"
            " AND epistemic_state IN (?, ?) LIMIT 1", (str(app_id), *_RESOLVER_PROTECTED_EPISTEMIC)).fetchone():
        return "owner-asserted or verified"
    return None


# ---- merge ----

_REVISION_RE = re.compile(r"^[0-9a-f]{64}$")


def _resolver_merge_item(raw) -> dict:
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail="each merge must be an object")
    keep, remove = raw.get("keep_id"), raw.get("remove_id")
    for name, value in (("keep_id", keep), ("remove_id", remove)):
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise HTTPException(status_code=400, detail=f"{name} must be a positive integer")
    if keep == remove:
        raise HTTPException(status_code=400, detail="keep_id and remove_id must differ")
    for name in ("keep_revision", "remove_revision"):
        if not isinstance(raw.get(name), str) or not _REVISION_RE.match(raw[name]):
            raise HTTPException(status_code=400, detail=f"{name} must be the snapshot's revision digest")
    if raw.get("source") not in ("python", "lilith"):
        raise HTTPException(status_code=400, detail="source must be python or lilith")
    conf = raw.get("confidence")
    if isinstance(conf, bool) or not isinstance(conf, (int, float)) or not 0.0 <= float(conf) <= 1.0:
        raise HTTPException(status_code=400, detail="confidence must be a number from 0 to 1")
    if float(conf) < RESOLVER_AUTO_APPLY_CONFIDENCE:
        raise HTTPException(status_code=400, detail="only auto-apply merges (claimed confidence >= 0.95) are accepted")
    reason = raw.get("reason")
    if not isinstance(reason, str) or len(reason) > 300:
        raise HTTPException(status_code=400, detail="reason must be a string of at most 300 characters")
    return {"keep_id": keep, "remove_id": remove, "keep_revision": raw["keep_revision"],
            "remove_revision": raw["remove_revision"], "source": raw["source"], "confidence": float(conf),
            "reason": reason}


def _resolver_merge_record(keep_id, remove_id) -> str:
    return json.dumps({"kept_application_id": keep_id, "removed_application_id": remove_id}, ensure_ascii=False)


class _ResolverConflict(Exception):
    pass


class _ResolverRefused(Exception):
    pass


def _resolver_world_beliefs(conn, app_id) -> bool:
    has_world = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'world_belief'").fetchone()
    return bool(has_world and conn.execute(
        "SELECT 1 FROM world_belief WHERE entity_type = 'career.application' AND entity_id = ? LIMIT 1",
        (str(app_id),)).fetchone())


def _resolver_all_activities(conn) -> dict:
    """Every application's compared activities, in load_activities order, in one query."""
    out = {}
    for r in conn.execute("SELECT application_id, id, activity_type, title, source_message_id, source_thread_id,"
                          " confidence FROM career_activities ORDER BY application_id, occurred_at ASC, id ASC"):
        out.setdefault(r[0], []).append(dict(zip(_RESOLVER_ACTIVITY_FIELDS, r[1:])))
    return out


def _resolver_check(conn, guard, merge, apps, acts):
    """The API's own decision on one merge.

    Raises _ResolverConflict (stale: decide again) or _ResolverRefused (a request an honest resolver never sends).
    Returns (score, reasons, held): held is None when the merge may be applied automatically, otherwise the reason it
    stays a reviewable proposal. A held merge changes nothing."""
    keep_id, remove_id = merge["keep_id"], merge["remove_id"]
    if (_resolver_revision(apps[keep_id], acts[keep_id]) != merge["keep_revision"]
            or _resolver_revision(apps[remove_id], acts[remove_id]) != merge["remove_revision"]):
        raise _ResolverConflict(f"merge {remove_id} -> {keep_id}: records changed since the snapshot")
    a, b = apps[keep_id], apps[remove_id]
    if merge["source"] != "python":
        raise _ResolverRefused(f"merge {remove_id} -> {keep_id}: model-derived matches are reviewable proposals, "
                               "never automatic merges")
    if not (_resolver_ambiguous(a) or _resolver_ambiguous(b)):
        raise _ResolverRefused(f"merge {remove_id} -> {keep_id}: neither record is ambiguous")
    score, reasons = _resolver_score(a, acts[keep_id], b, acts[remove_id])
    if score < _RESOLVER_PYTHON_SCORE:
        raise _ResolverRefused(f"merge {remove_id} -> {keep_id}: recomputed evidence too weak "
                               f"(score {score}, {'+'.join(reasons) or 'none'})")
    if _resolver_keeper(a, acts[keep_id], b, acts[remove_id]) != (keep_id, remove_id):
        raise _ResolverRefused(f"merge {remove_id} -> {keep_id}: the keeper rule keeps the other record")

    # From here on the request is what the resolver would send; the API's stricter policy decides whether it is
    # applied automatically or stays a reviewable proposal.
    if guard is None:
        return score, reasons, ("the World Model erasure ledger is not configured, so FORGET cannot be checked; "
                                "no automatic merge")
    for app_id in (keep_id, remove_id):
        why = _resolver_protection(conn, guard, app_id)
        if why:
            return score, reasons, f"application {app_id} is protected ({why})"
    for app_id in (keep_id, remove_id):
        if _resolver_world_beliefs(conn, app_id):
            return score, reasons, (f"application {app_id} has World Model beliefs; identity supersession is not "
                                    "available yet, so a merge would orphan them")
    acct_a, acct_b = _resolver_norm(a.get("source_account")), _resolver_norm(b.get("source_account"))
    same_account = bool(acct_a) and acct_a == acct_b
    independent = score
    if "same_recruiter" in reasons:
        independent -= _RESOLVER_RECRUITER_POINTS        # a recruiter or sender address handles many applications
    if "same_thread" in reasons and not same_account:
        independent -= _RESOLVER_THREAD_POINTS           # thread ids are per mailbox: a match across accounts is chance
    anchored = ("same_thread" in reasons and same_account) or "same_company" in reasons
    if a.get("company_id") and b.get("company_id") and a["company_id"] != b["company_id"]:
        return score, reasons, "the two records name different companies"
    roles = (a.get("role_title"), b.get("role_title"))
    if (all(r not in _RESOLVER_GENERIC_ROLES for r in roles)
            and not _resolver_role_compatible(*roles)):
        return score, reasons, "the two records name conflicting roles"
    if not anchored or independent < _RESOLVER_PYTHON_SCORE:
        return score, reasons, (f"independent evidence too weak for an automatic merge (score {score}, "
                                f"{independent} without recruiter or cross-account signals)")
    everyone = _resolver_applications(conn)
    every_act = _resolver_all_activities(conn)
    for x in (a, b):
        if not _resolver_ambiguous(x):
            continue
        for y in everyone:
            if y["id"] in (keep_id, remove_id):
                continue
            other, _ = _resolver_score(x, every_act.get(x["id"], []), y, every_act.get(y["id"], []))
            if other >= _RESOLVER_PYTHON_SCORE:
                return score, reasons, f"application {x['id']} has a competing candidate ({y['id']})"
    return score, reasons, None


def _resolver_rows_digest(conn, sql, args) -> str:
    rows = conn.execute(sql, args).fetchall()
    return _hashlib.sha256(json.dumps(rows, default=str, ensure_ascii=False).encode("utf-8")).hexdigest()


def _resolver_keeper_state(conn, keep_id) -> dict:
    """Digests of the keeper's full row, every activity and every application event it holds (all columns)."""
    return {
        "keeper_row": _resolver_rows_digest(conn, "SELECT * FROM job_applications WHERE id = ?", (keep_id,)),
        "keeper_activities": _resolver_rows_digest(
            conn, "SELECT * FROM career_activities WHERE application_id = ? ORDER BY id", (keep_id,)),
        "keeper_events": _resolver_rows_digest(
            conn, "SELECT * FROM career_events WHERE entity_type = 'job_application' AND entity_id = ? ORDER BY id",
            (keep_id,)),
    }


def _resolver_apply_merge(conn, merge, guard=None) -> tuple:
    """(status, reason): applied, already_applied, or held (nothing changed)."""
    keep_id, remove_id = merge["keep_id"], merge["remove_id"]
    present = {r[0] for r in conn.execute("SELECT id FROM job_applications WHERE id IN (?, ?)", (keep_id, remove_id))}
    if present == {keep_id}:
        done = conn.execute(
            "SELECT 1 FROM os_audit_log WHERE app = 'career' AND action = 'entity_merge'"
            " AND entity_type = 'job_application' AND entity_id = ? AND after_json = ? LIMIT 1",
            (str(keep_id), _resolver_merge_record(keep_id, remove_id))).fetchone()
        if done:
            return "already_applied", None
    if present != {keep_id, remove_id}:
        raise _ResolverConflict(f"merge {remove_id} -> {keep_id}: application missing")
    apps = {a["id"]: a for a in _resolver_applications(conn, (keep_id, remove_id))}
    acts = {i: _resolver_activities(conn, i) for i in (keep_id, remove_id)}
    score, reasons, held = _resolver_check(conn, guard, merge, apps, acts)
    if held:
        return "held", held
    before_payload = json.dumps({
        "keep_id": keep_id, "remove_id": remove_id,
        "keep": _resolver_safe_summary(apps[keep_id], acts[keep_id]),
        "remove": _resolver_safe_summary(apps[remove_id], acts[remove_id]),
    }, ensure_ascii=False)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(job_applications)")]
    removed_row = dict(zip(cols, conn.execute("SELECT * FROM job_applications WHERE id = ?", (remove_id,)).fetchone()))
    keeper_before = dict(zip(("stage", "last_activity"), conn.execute(
        "SELECT stage, last_activity FROM job_applications WHERE id = ?", (keep_id,)).fetchone()))
    moved_activities = [r[0] for r in conn.execute(
        "SELECT id FROM career_activities WHERE application_id = ? ORDER BY id", (remove_id,))]
    moved_events = [r[0] for r in conn.execute(
        "SELECT id FROM career_events WHERE entity_type = 'job_application' AND entity_id = ? ORDER BY id", (remove_id,))]
    stages = [r[0] for r in conn.execute("SELECT stage FROM job_applications WHERE id IN (?, ?)", (keep_id, remove_id))]
    best_stage = max(stages, key=lambda x: _RESOLVER_STAGE_ORDER.get(x, 0))
    conn.execute("UPDATE career_activities SET application_id = ? WHERE application_id = ?", (keep_id, remove_id))
    conn.execute("UPDATE career_events SET entity_id = ? WHERE entity_type = 'job_application' AND entity_id = ?",
                 (keep_id, remove_id))
    conn.execute("UPDATE job_applications SET stage = ?, last_activity = CURRENT_TIMESTAMP WHERE id = ?",
                 (best_stage, keep_id))
    conn.execute("DELETE FROM job_applications WHERE id = ?", (remove_id,))
    metadata = {"resolver": "entity_resolver", "merge_source": merge["source"],
                "verified": {"score": score, "reasons": reasons, "claimed_confidence": merge["confidence"]},
                "reversal": {"removed_row": removed_row, "keeper_before": keeper_before,
                             "moved_activity_ids": moved_activities, "moved_event_ids": moved_events,
                             "post_merge": _resolver_keeper_state(conn, keep_id)}}
    conn.execute(
        "INSERT INTO os_audit_log(app, action, entity_type, entity_id, actor, confidence, reason, before_json, after_json,"
        " reversible, metadata_json) VALUES ('career', 'entity_merge', 'job_application', ?, ?, ?, ?, ?, ?, 1, ?)",
        (str(keep_id), merge["source"], merge["confidence"], merge["reason"], before_payload,
         _resolver_merge_record(keep_id, remove_id), json.dumps(metadata, ensure_ascii=False)))
    return "applied", None


def _resolver_reverse_merge(conn, audit_id, guard=None) -> dict:
    """Undo one entity_merge exactly, inside the caller's write transaction. Internal only: no route, no new authority.

    It refuses, changing nothing, unless the world is exactly as the merge left it:
      * the merge was not already reversed and no later merge involves either application;
      * the keeper's full row, every activity and every application event it holds still match the digests taken
        when the merge committed (so a later stage change, new activity, edited activity or changed event refuses);
      * the moved activities and events are still on the keeper;
      * neither application was erased by FORGET or has an owner-asserted or verified belief (owner confirmation or
        independent verification after the merge refuses).
    A reversal therefore never overwrites newer information and never restores erased data."""
    row = conn.execute("SELECT entity_id, after_json, metadata_json FROM os_audit_log WHERE id = ? AND app = 'career'"
                       " AND action = 'entity_merge'", (audit_id,)).fetchone()
    if not row:
        raise _ResolverConflict(f"audit {audit_id} is not an entity merge")
    if conn.execute("SELECT 1 FROM os_audit_log WHERE app = 'career' AND action = 'entity_merge_reversed'"
                    " AND entity_id = ? LIMIT 1", (str(audit_id),)).fetchone():
        raise _ResolverConflict(f"audit {audit_id} was already reversed")
    rev = json.loads(row[2] or "{}").get("reversal")
    if not rev or "post_merge" not in rev:
        raise _ResolverConflict(f"audit {audit_id} carries no complete reversal record")
    record = json.loads(row[1])
    keep_id, remove_id = record["kept_application_id"], record["removed_application_id"]
    if guard is None:
        raise _ResolverRefused("the World Model erasure ledger is not configured, so FORGET cannot be checked")
    for app_id in (keep_id, remove_id):
        why = _resolver_protection(conn, guard, app_id)
        if why:
            raise _ResolverRefused(f"application {app_id} is protected ({why}); the merge is not reversed")
    for later in conn.execute("SELECT entity_id, after_json FROM os_audit_log WHERE app = 'career'"
                              " AND action = 'entity_merge' AND id > ?", (audit_id,)):
        ids = set(json.loads(later[1]).values()) if later[1] else set()
        if {keep_id, remove_id} & ids:
            raise _ResolverConflict(f"a later merge involves application {keep_id} or {remove_id}")
    if conn.execute("SELECT 1 FROM job_applications WHERE id = ?", (remove_id,)).fetchone():
        raise _ResolverConflict(f"application {remove_id} exists again")
    if not conn.execute("SELECT 1 FROM job_applications WHERE id = ?", (keep_id,)).fetchone():
        raise _ResolverConflict(f"keeper {keep_id} is gone")
    if _resolver_keeper_state(conn, keep_id) != rev["post_merge"]:
        raise _ResolverConflict(f"keeper {keep_id} changed since the merge (its row, activities or events)")
    ids, evs = rev["moved_activity_ids"], rev["moved_event_ids"]
    removed = rev["removed_row"]
    cols = list(removed)
    conn.execute("INSERT INTO job_applications(%s) VALUES (%s)" % (",".join(cols), ",".join("?" * len(cols))),
                 tuple(removed[c] for c in cols))
    if ids:
        conn.execute("UPDATE career_activities SET application_id = ? WHERE id IN (%s)" % ",".join("?" * len(ids)),
                     (remove_id, *ids))
    if evs:
        conn.execute("UPDATE career_events SET entity_id = ? WHERE id IN (%s)" % ",".join("?" * len(evs)),
                     (remove_id, *evs))
    kb = rev["keeper_before"]
    conn.execute("UPDATE job_applications SET stage = ?, last_activity = ? WHERE id = ?",
                 (kb["stage"], kb["last_activity"], keep_id))
    conn.execute(
        "INSERT INTO os_audit_log(app, action, entity_type, entity_id, actor, reason, before_json, after_json,"
        " reversible, metadata_json) VALUES ('career', 'entity_merge_reversed', 'os_audit_log', ?, 'operator', ?, ?, ?,"
        " 0, ?)", (str(audit_id), f"Reversed entity merge {remove_id} -> {keep_id}", row[1],
                   json.dumps({"restored_application_id": remove_id}), json.dumps({"reversed_audit_id": audit_id})))
    return {"restored_application_id": remove_id, "keeper_id": keep_id}


def _resolver_guarded(work):
    """Run work(conn, guard) in one BEGIN IMMEDIATE transaction under a consistent erasure guard.

    The guard is read after the write lock is held and read again just before COMMIT. If an erasure started or
    completed in between (the guard changed, became unreadable or shows a pending erasure), everything rolls back."""
    conn = _career_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            guard = _resolver_erasure_guard()
            out = work(conn, guard)
            if _resolver_erasure_guard() != guard:
                raise HTTPException(status_code=409, detail="CAREER_RESOLVER_ERASURE_CHANGED")
            conn.execute("COMMIT")
            return out
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def _resolver_reverse(audit_id) -> dict:
    """Internal entry point for one reversal (no route). Who may reverse a merge is a separate decision."""
    return _resolver_guarded(lambda conn, guard: _resolver_reverse_merge(conn, audit_id, guard))


@app.post("/career/resolver/snapshot")
def career_resolver_snapshot(payload: dict = _Body(default=None),
                             x_lilith_os_career_resolver: str = _Header(default=None)):
    """Every application with the activities the resolver compares, as a closed projection, plus one revision digest
    per application. Read-only."""
    _require_career_resolver_auth(x_lilith_os_career_resolver)
    if not DB.exists():
        raise HTTPException(status_code=503, detail="CAREER_RESOLVER_STORE_UNAVAILABLE")
    try:
        conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
        try:
            conn.execute("PRAGMA query_only = ON")
            apps = _resolver_applications(conn)
            if len(apps) > _RESOLVER_MAX_APPLICATIONS:
                raise HTTPException(status_code=400, detail="SOURCE_TOO_LARGE")
            acts = {a["id"]: _resolver_activities(conn, a["id"]) for a in apps}
            return {"applications": apps, "activities": {str(k): v for k, v in acts.items()},
                    "revisions": {str(a["id"]): _resolver_revision(a, acts[a["id"]]) for a in apps}}
        finally:
            conn.close()
    except sqlite3.Error:
        raise HTTPException(status_code=503, detail="CAREER_RESOLVER_STORE_UNAVAILABLE")


@app.post("/career/resolver/merge")
def career_resolver_merge(payload: dict = _Body(default=None),
                          x_lilith_os_career_resolver: str = _Header(default=None)):
    """Apply one resolver pass's merges in one transaction, each one decided independently by the API. Merges that
    the API's policy does not allow automatically are reported as held and change nothing."""
    _require_career_resolver_auth(x_lilith_os_career_resolver)
    raw = payload.get("merges") if isinstance(payload, dict) else None
    if not (isinstance(raw, list) and 0 < len(raw) <= _RESOLVER_MAX_MERGES):
        raise HTTPException(status_code=400, detail=f"merges must list 1..{_RESOLVER_MAX_MERGES} merges")
    merges = [_resolver_merge_item(r) for r in raw]  # validate everything before touching the database
    used = [i for m in merges for i in (m["keep_id"], m["remove_id"])]
    if len(used) != len(set(used)):
        raise HTTPException(status_code=400, detail="an application may take part in only one merge per pass")

    def work(conn, guard):
        out = []
        for m in merges:
            status, reason = _resolver_apply_merge(conn, m, guard)
            out.append({"keep_id": m["keep_id"], "remove_id": m["remove_id"], "status": status,
                        **({"reason": reason} if reason else {})})
        return out

    try:
        results = _resolver_guarded(work)
    except _ResolverConflict as exc:
        raise HTTPException(status_code=409, detail=f"CAREER_RESOLVER_CONFLICT: {exc}")
    except _ResolverRefused as exc:
        raise HTTPException(status_code=403, detail=f"CAREER_RESOLVER_REFUSED: {exc}")
    except sqlite3.Error:
        raise HTTPException(status_code=503, detail="CAREER_RESOLVER_STORE_UNAVAILABLE")
    return {"results": results, "applied": sum(r["status"] == "applied" for r in results),
            "already_applied": sum(r["status"] == "already_applied" for r in results),
            "held": sum(r["status"] == "held" for r in results)}

# ============================================================================
# END CAREER RESOLVER
# ============================================================================


# ============================================================================
# BEGIN CAREER CORRECTIONS — owner corrections to owner-personal career information  [additive]
# Cognitive Integrity CI-1 (correction core, epistemic separation), CI-3 (message quarantine), CI-4 (read views).
# ADR-0017: the owner is the sole acceptor; owner evidence comes only from the existing K-ROOT signer (D-12). Agents may
# PROPOSE (pending rows only, D-13). Apply is refused until an owner-evidence verifier is installed (`_cc_authority`,
# CI-2). A correction never deletes or tombstones (D-11): CRM rows are never modified (ADR-0007); every view reads a
# corrected projection; beliefs keep their evidence and history, and a correction is undone only by an owner revoke.
#
#   confirm     an application is genuine, or one field value (stage, role, company) -> USER_ASSERTED / OWNER_CONFIRMATION
#   dispute     an application or a field -> CONFLICTED with an owner conflict that only the owner resolves (D-9)
#   retract     an application, a field, or one message's evidence (the rest of the record stays, D-10)
#   quarantine  one message is a test email: intake refuses it and every view hides it (CI-3)
#   revoke      an earlier correction (the rollback of a correction)
#
# Three kinds of knowledge stay apart (D-4..D-7): a received message is OBSERVED evidence; a model-classified stage,
# role or company is INFERRED; an owner confirmation is USER_ASSERTED; VERIFIED needs an `EXTERNAL:` reference.
# ============================================================================

CC_PURPOSE = "OWNER_CAREER_CORRECTION"
CC_IDENTITY = ("OWNER_CAREER_CORRECTION", "lilith.core.career", "correction.batch")
CC_VALUE_SCHEMA = "CareerCorrectionBatchV1"
CC_DOC_PROTOCOL = "LILITH_CAREER_CORRECTION_BATCH"
CC_ACTIONS = ("confirm", "dispute", "retract", "quarantine", "revoke")
CC_FIELDS = {"stage": "status", "role": "role", "company": "company"}      # correction field -> world predicate
CC_TARGET_ACTIONS = {
    "application": frozenset({"confirm", "dispute", "retract"}),
    "field": frozenset({"confirm", "dispute", "retract"}),
    "message": frozenset({"retract", "quarantine"}),
    "correction": frozenset({"revoke"}),
}
CC_STATE = {"confirm": "CONFIRMED", "dispute": "DISPUTED", "retract": "RETRACTED", "quarantine": "QUARANTINED"}
CC_HIDING = frozenset({"RETRACTED", "QUARANTINED"})
CC_MAX_TARGETS = 50
CC_TTL_HOURS = 72
CC_OWNER_SOURCE = "OWNER_CONFIRMATION"
CC_PROJECTION_SOURCE = "CORRECTED_PROJECTION"
CC_CLASSIFIER_SOURCE = "CAREER_CLASSIFIER"
CC_ENTITY = "career.application"
_CC_APP_REF = re.compile(r"[1-9][0-9]{0,17}\Z")
_CC_MESSAGE_REF = re.compile(r"[\x21-\x7e]{1,200}\Z")
_CC_CORRECTION_REF = re.compile(r"wco\.[0-9a-f]{24}\Z")
_CC_PROPOSAL_ID = re.compile(r"wcp\.[0-9a-f]{24}\Z")

# CI-2 installs the owner-evidence verifier here (an object with verify / reserve / confirm / abandon). While it is
# None every apply is refused: proposals can be made and reviewed, nothing is accepted.
_cc_authority = None
_cc_fault = None          # tests only: a callable(point) that raises, to prove an apply rolls back whole


class CorrectionRefused(Exception):
    """A closed refusal; the code never carries career values."""

    def __init__(self, code, status=409):
        self.code, self.status = code, status
        super().__init__(code)


def _cc_canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _cc_digest(value):
    return _hashlib.sha256(_cc_canonical(value).encode("ascii")).hexdigest()


def _cc_json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def _cc_stamp(moment=None):
    return (moment or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _cc_col(conn, table, column, prefix=""):
    """`prefix + column` when the table has it, else NULL: reads stay compatible with an older CRM schema."""
    try:
        names = {r[1] for r in conn.execute("PRAGMA table_info(%s)" % table)}
    except sqlite3.Error:
        names = set()
    return prefix + column if column in names else "NULL"


def _cc_schema(conn):
    """Idempotent. Append-only: triggers refuse deleting a correction or a scope, and changing anything in a scope
    but its revocation."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS world_correction_proposal (
          proposal_id TEXT PRIMARY KEY, action TEXT NOT NULL, document_json TEXT NOT NULL,
          payload_digest TEXT NOT NULL, action_digest TEXT NOT NULL, reason TEXT, proposed_by TEXT NOT NULL,
          created_at TEXT NOT NULL, expires_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'PENDING',
          correction_id TEXT);
        CREATE TABLE IF NOT EXISTS world_correction (
          correction_id TEXT PRIMARY KEY, proposal_id TEXT NOT NULL UNIQUE, action TEXT NOT NULL,
          evidence_id TEXT NOT NULL UNIQUE, evidence_digest TEXT NOT NULL, authority_json TEXT NOT NULL,
          revision INTEGER NOT NULL, applied_at TEXT NOT NULL, snapshot_json TEXT NOT NULL, revoked_by TEXT);
        CREATE TABLE IF NOT EXISTS world_correction_scope (
          id INTEGER PRIMARY KEY AUTOINCREMENT, correction_id TEXT NOT NULL, scope_kind TEXT NOT NULL,
          scope_ref TEXT NOT NULL, field TEXT, state TEXT NOT NULL, value_json TEXT, created_at TEXT NOT NULL,
          revoked_at TEXT, revoked_by TEXT);
        CREATE INDEX IF NOT EXISTS ix_wcs_ref ON world_correction_scope(scope_kind, scope_ref);
        CREATE TABLE IF NOT EXISTS world_correction_revision (
          id INTEGER PRIMARY KEY CHECK (id = 1), revision INTEGER NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS world_correction_fence (
          evidence_id TEXT PRIMARY KEY, proposal_id TEXT NOT NULL, fenced_at TEXT NOT NULL);
        CREATE TRIGGER IF NOT EXISTS wcf_no_delete BEFORE DELETE ON world_correction_fence
          BEGIN SELECT RAISE(ABORT, 'world_correction_fence is append-only'); END;
        CREATE TRIGGER IF NOT EXISTS wcf_frozen BEFORE UPDATE ON world_correction_fence
          BEGIN SELECT RAISE(ABORT, 'world_correction_fence rows are frozen'); END;
        CREATE TRIGGER IF NOT EXISTS wc_no_delete BEFORE DELETE ON world_correction
          BEGIN SELECT RAISE(ABORT, 'world_correction is append-only'); END;
        CREATE TRIGGER IF NOT EXISTS wcs_no_delete BEFORE DELETE ON world_correction_scope
          BEGIN SELECT RAISE(ABORT, 'world_correction_scope is append-only'); END;
        CREATE TRIGGER IF NOT EXISTS wcs_frozen BEFORE UPDATE OF correction_id, scope_kind, scope_ref, field, state,
          value_json, created_at ON world_correction_scope
          BEGIN SELECT RAISE(ABORT, 'world_correction_scope rows are frozen'); END;
        """
    )


class _CCIndex:
    """The active (unrevoked) correction scopes, loaded once per request."""

    def __init__(self, revision=0, rows=()):
        self.revision = revision
        self.apps, self.messages, self.fields = {}, {}, {}
        for cid, kind, ref, field, state, value_json in rows:
            if kind == "application":
                self.apps[ref] = (state, cid)
            elif kind == "message":
                self.messages[ref] = (state, cid)
            elif kind == "field":
                self.fields[(ref, field)] = (state, json.loads(value_json) if value_json else None, cid)

    @property
    def empty(self):
        return not (self.apps or self.messages or self.fields)

    def app(self, app_id):
        return self.apps.get(str(app_id), (None, None))

    def field(self, app_id, field):
        return self.fields.get((str(app_id), field), (None, None, None))

    def message_hidden(self, message_id):
        return self.messages.get(message_id, (None, None))[0] in CC_HIDING

    def hiding_message_cid(self):
        return next((c for _m, (s, c) in sorted(self.messages.items()) if s in CC_HIDING), None)


def _cc_index(conn):
    try:
        rev = conn.execute("SELECT revision FROM world_correction_revision WHERE id = 1").fetchone()
        rows = conn.execute("SELECT correction_id, scope_kind, scope_ref, field, state, value_json FROM"
                            " world_correction_scope WHERE revoked_at IS NULL ORDER BY id").fetchall()
    except sqlite3.OperationalError:          # no correction was ever made on this store
        return _CCIndex()
    return _CCIndex(rev[0] if rev else 0, [tuple(r) for r in rows])


def _cc_activities(conn, app_id):
    return [tuple(r) for r in conn.execute(
        "SELECT id, activity_type, source_message_id, title, occurred_at FROM career_activities"
        " WHERE application_id = ? ORDER BY id", (app_id,)).fetchall()]


def _cc_projection(conn, idx, app_id, raw_stage):
    """None when the owner's corrections hide the application; else (stage, hidden message count, visible activities
    or None when none is hidden). With no hidden message the stored stage stands unchanged. Otherwise the stage is
    replayed from the visible messages with the intake's own advance rule, so a retracted message no longer moves the
    stage (D-10)."""
    if idx.app(app_id)[0] in CC_HIDING:
        return None
    if not idx.messages:
        return raw_stage, 0, None
    acts = _cc_activities(conn, app_id)
    visible = [a for a in acts if not idx.message_hidden(a[2])]
    if len(visible) == len(acts):
        return raw_stage, 0, None
    if not visible:
        return None
    stage = None
    for a in visible:
        if stage is None or _career_should_advance(stage, a[1]):
            stage = a[1]
    return stage, len(acts) - len(visible), visible


def _cc_app_view(conn, idx, app_id, raw_stage, raw_role, raw_company):
    """The corrected application as every consumer sees it, or None when hidden. Labels per field:
    interpreted (model classified), you_confirmed, disputed, retracted."""
    proj = _cc_projection(conn, idx, app_id, raw_stage)
    if proj is None:
        return None
    app_state = idx.app(app_id)[0]
    values = {"stage": proj[0], "role": raw_role, "company": raw_company}
    labels = {}
    for field in CC_FIELDS:
        state, value, _cid = idx.field(app_id, field)
        if state == "CONFIRMED":
            values[field], labels[field] = value, "you_confirmed"
        elif state == "RETRACTED":
            values[field], labels[field] = None, "retracted"
        elif state == "DISPUTED" or app_state == "DISPUTED":
            labels[field] = "disputed"
        else:
            labels[field] = "interpreted"
    return {"values": values, "labels": labels, "state": app_state, "hidden_messages": proj[1], "visible": proj[2]}


def _cc_hidden_app_ids(conn, idx):
    """Application ids every consumer must hide."""
    hidden = {int(a) for a, (state, _c) in idx.apps.items() if state in CC_HIDING}
    mids = [m for m, (state, _c) in idx.messages.items() if state in CC_HIDING]
    for i in range(0, len(mids), 500):
        chunk = mids[i:i + 500]
        for (app_id,) in conn.execute("SELECT DISTINCT application_id FROM career_activities WHERE"
                                      " source_message_id IN (%s)" % ",".join("?" * len(chunk)), chunk).fetchall():
            if app_id not in hidden and _cc_projection(conn, idx, app_id, None) is None:
                hidden.add(app_id)
    return hidden


def _cc_corrected_pipeline(conn, idx):
    """(total, {stage: count}) over the corrected applications."""
    total, pipeline = 0, {}
    for app_id, stage, role, company in conn.execute(
            "SELECT ja.id, ja.stage, ja.role_title, c.name FROM job_applications ja"
            " LEFT JOIN companies c ON c.id = ja.company_id").fetchall():
        view = _cc_app_view(conn, idx, app_id, stage, role, company)
        if view is None:
            continue
        total += 1
        s = view["values"]["stage"]
        if s is not None:
            pipeline[s] = pipeline.get(s, 0) + 1
    return total, pipeline


def _cc_ro_index():
    """The active scopes for a read route, from a read-only connection; empty when nothing was ever corrected."""
    try:
        conn = _world_ro_conn()
    except sqlite3.Error:
        return _CCIndex()
    try:
        return _cc_index(conn)
    except sqlite3.Error:
        return _CCIndex()
    finally:
        conn.close()


# ---- proposals --------------------------------------------------------------------------------------------------

def _cc_target(action, raw):
    if not isinstance(raw, dict):
        raise CorrectionRefused("INVALID_TARGET", 400)
    kind, ref = raw.get("kind"), raw.get("ref")
    if kind not in CC_TARGET_ACTIONS or action not in CC_TARGET_ACTIONS[kind]:
        raise CorrectionRefused("ACTION_NOT_ALLOWED_FOR_TARGET", 400)
    if isinstance(ref, int) and not isinstance(ref, bool):
        ref = str(ref)
    pattern = {"application": _CC_APP_REF, "field": _CC_APP_REF, "message": _CC_MESSAGE_REF,
               "correction": _CC_CORRECTION_REF}[kind]
    if not (isinstance(ref, str) and pattern.fullmatch(ref)):
        raise CorrectionRefused("INVALID_TARGET_REF", 400)
    out, allowed = {"kind": kind, "ref": ref}, {"kind", "ref"}
    if kind == "field":
        field = raw.get("field")
        if field not in CC_FIELDS:
            raise CorrectionRefused("INVALID_FIELD", 400)
        out["field"], allowed = field, allowed | {"field"}
        if action == "confirm":
            value = raw.get("value")
            if not (isinstance(value, str) and value.strip() and len(value) <= 500):
                raise CorrectionRefused("INVALID_FIELD_VALUE", 400)
            if field == "stage" and value.strip() not in CAREER_VALID_STAGES:
                raise CorrectionRefused("INVALID_STAGE", 400)
            out["value"], allowed = value.strip(), allowed | {"value"}
    if set(raw) - allowed:
        raise CorrectionRefused("UNEXPECTED_TARGET_FIELD", 400)
    return out


_CC_ACTIVITY_REF = re.compile(r"activity:([1-9][0-9]{0,17})\Z")


def _cc_resolve_activity_refs(conn, raw):
    """A message target may name the career activity it produced (`activity:<id>`), so a review screen never needs
    the raw message id; it is resolved here, once, and the proposal stores the message id itself."""
    if not isinstance(raw, list):
        return raw
    out = []
    for t in raw:
        m = _CC_ACTIVITY_REF.fullmatch(t.get("ref") or "") if isinstance(t, dict) and t.get("kind") == "message"             and isinstance(t.get("ref"), str) else None
        if m is None:
            out.append(t)
            continue
        row = conn.execute("SELECT %s FROM career_activities WHERE id = ?"
                           % _cc_col(conn, "career_activities", "source_message_id"), (int(m.group(1)),)).fetchone()
        if row is None or not row[0]:
            raise CorrectionRefused("UNKNOWN_TARGET", 404)
        out.append({**t, "ref": row[0]})
    return out


def _cc_target_key(t):
    return "%s:%s" % (t["kind"], t["ref"]) + (":" + t["field"] if t.get("field") else "")


def _cc_targets(action, raw):
    if action not in CC_ACTIONS:
        raise CorrectionRefused("INVALID_ACTION", 400)
    if not (isinstance(raw, list) and 0 < len(raw) <= CC_MAX_TARGETS):
        raise CorrectionRefused("INVALID_TARGET_LIST", 400)
    targets = [_cc_target(action, t) for t in raw]
    keys = [_cc_target_key(t) for t in targets]
    if len(set(keys)) != len(keys):
        raise CorrectionRefused("DUPLICATE_TARGET", 400)
    apps = {t["ref"] for t in targets if t["kind"] == "application"}
    if any(t["kind"] == "field" and t["ref"] in apps for t in targets):
        raise CorrectionRefused("OVERLAPPING_TARGETS", 400)
    return sorted(targets, key=_cc_target_key)


def _cc_scopes_for(conn, kind, ref):
    return [tuple(r) for r in conn.execute(
        "SELECT correction_id, field, state FROM world_correction_scope WHERE scope_kind = ? AND scope_ref = ?"
        " AND revoked_at IS NULL ORDER BY id", (kind, ref)).fetchall()]


def _cc_fingerprint(conn, target):
    """The exact state of a target the owner reviews; any change before apply makes the approval stale."""
    kind, ref = target["kind"], target["ref"]
    if kind in ("application", "field"):
        row = conn.execute("SELECT stage, role_title, company_id, status FROM job_applications WHERE id = ?",
                           (int(ref),)).fetchone()
        acts = [(a[0], a[2]) for a in _cc_activities(conn, int(ref))] if row else []
        state = {"application": list(row) if row else None, "activities": acts,
                 "scopes": _cc_scopes_for(conn, "application", ref) + _cc_scopes_for(conn, "field", ref)
                 + [s for _id, m in acts for s in _cc_scopes_for(conn, "message", m or "")]}
    elif kind == "message":
        state = {"activities": [tuple(r) for r in conn.execute(
            "SELECT id, application_id FROM career_activities WHERE source_message_id = ? ORDER BY id",
            (ref,)).fetchall()], "scopes": _cc_scopes_for(conn, "message", ref)}
    else:
        row = conn.execute("SELECT action, revoked_by FROM world_correction WHERE correction_id = ?", (ref,)).fetchone()
        state = {"correction": list(row) if row else None,
                 "scopes": [tuple(r) for r in conn.execute(
                     "SELECT scope_kind, scope_ref, field, state, revoked_at FROM world_correction_scope"
                     " WHERE correction_id = ? ORDER BY id", (ref,)).fetchall()]}
    return _cc_digest({"target": target, "state": state})


def _cc_check_target(conn, idx, action, target):
    """Refuse a target that does not exist or already carries a correction (revoke it first: approvals are ordered)."""
    kind, ref = target["kind"], target["ref"]
    if kind in ("application", "field"):
        if conn.execute("SELECT 1 FROM job_applications WHERE id = ?", (int(ref),)).fetchone() is None:
            raise CorrectionRefused("UNKNOWN_TARGET", 404)
        app_state = idx.app(ref)[0]
        if kind == "application" and app_state is not None:
            raise CorrectionRefused("TARGET_ALREADY_CORRECTED")
        if kind == "field" and (app_state in CC_HIDING or app_state == "DISPUTED"
                                or idx.field(ref, target["field"])[0] is not None):
            raise CorrectionRefused("TARGET_ALREADY_CORRECTED")
    elif kind == "message":
        if ref in idx.messages:
            raise CorrectionRefused("TARGET_ALREADY_CORRECTED")
        if action == "retract" and conn.execute("SELECT 1 FROM career_activities WHERE source_message_id = ?",
                                                (ref,)).fetchone() is None:
            raise CorrectionRefused("UNKNOWN_TARGET", 404)
    else:
        row = conn.execute("SELECT action, revoked_by FROM world_correction WHERE correction_id = ?", (ref,)).fetchone()
        if row is None:
            raise CorrectionRefused("UNKNOWN_TARGET", 404)
        if row[0] == "revoke":
            raise CorrectionRefused("REVOKE_OF_REVOKE", 400)
        if row[1] is not None:
            raise CorrectionRefused("TARGET_ALREADY_CORRECTED")


def _cc_revision(conn):
    try:
        row = conn.execute("SELECT revision FROM world_correction_revision WHERE id = 1").fetchone()
    except sqlite3.OperationalError:
        return 0
    return row[0] if row else 0


def _cc_action_wire(document):
    """The frozen action the owner approves with the signer (`career_correction.CareerCorrectionActionV1`
    in the signer's wire shape). Derived only from the stored document, never from a caller."""
    return {"schemaVersion": 1, "actorRefId": document["proposalId"], "operation": "SUPERSEDE",
            "memoryClass": CC_IDENTITY[0], "subjectNamespace": CC_IDENTITY[1], "subjectKey": CC_IDENTITY[2],
            "valueSchema": CC_VALUE_SCHEMA, "payloadDigest": _cc_digest(document),
            "expectedActiveRevisionId": "wcr.%d" % document["baseRevision"], "restoreRevisionId": None,
            "purpose": CC_PURPOSE}


def _cc_affected_apps(conn, targets):
    apps = set()
    for t in targets:
        if t["kind"] in ("application", "field"):
            apps.add(int(t["ref"]))
        elif t["kind"] == "message":
            apps.update(r[0] for r in conn.execute("SELECT DISTINCT application_id FROM career_activities"
                                                   " WHERE source_message_id = ?", (t["ref"],)).fetchall())
        else:
            scoped = [{"kind": k, "ref": r} for k, r in conn.execute(
                "SELECT scope_kind, scope_ref FROM world_correction_scope WHERE correction_id = ?",
                (t["ref"],)).fetchall()]
            apps.update(_cc_affected_apps(conn, scoped))
    return sorted(apps)


def _cc_index_after(conn, idx, action, targets, cid="wco.preview"):
    """The index as it will be once this batch applies (for the dry run)."""
    after = _CCIndex(idx.revision + 1)
    after.apps, after.messages, after.fields = dict(idx.apps), dict(idx.messages), dict(idx.fields)
    if action == "revoke":
        for t in targets:
            for kind, ref, field in conn.execute("SELECT scope_kind, scope_ref, field FROM world_correction_scope"
                                                 " WHERE correction_id = ? AND revoked_at IS NULL",
                                                 (t["ref"],)).fetchall():
                if kind == "application":
                    after.apps.pop(ref, None)
                elif kind == "message":
                    after.messages.pop(ref, None)
                else:
                    after.fields.pop((ref, field), None)
        return after
    state = CC_STATE[action]
    for t in targets:
        if t["kind"] == "application":
            after.apps[t["ref"]] = (state, cid)
        elif t["kind"] == "message":
            after.messages[t["ref"]] = (state, cid)
        else:
            after.fields[(t["ref"], t["field"])] = (state, t.get("value"), cid)
    return after


def _cc_app_summary(conn, idx, app_id):
    row = conn.execute("SELECT ja.stage, ja.role_title, c.name FROM job_applications ja LEFT JOIN companies c"
                       " ON c.id = ja.company_id WHERE ja.id = ?", (app_id,)).fetchone()
    if row is None:
        return None
    view = _cc_app_view(conn, idx, app_id, row[0], row[1], row[2])
    if view is None:
        return {"visible": False}
    acts = view["visible"] if view["visible"] is not None else _cc_activities(conn, app_id)
    return {"visible": True, "state": view["state"], "values": view["values"], "labels": view["labels"],
            "activity_records": len(acts)}


def _cc_world_lifecycle(summary, field):
    if not summary or not summary["visible"] or summary["labels"][field] == "retracted":
        return "SUPERSEDED"
    return "CONFLICTED" if summary["labels"][field] == "disputed" else "ACTIVE"


def _cc_preview(conn, idx, action, targets):
    """A dry run: every affected record, before and after, in each consumer. Changes nothing."""
    after = _cc_index_after(conn, idx, action, targets)
    out = []
    for app_id in _cc_affected_apps(conn, targets):
        before, now = _cc_app_summary(conn, idx, app_id), _cc_app_summary(conn, after, app_id)
        shown = bool((now or {}).get("visible"))
        world = []
        for field, pred in CC_FIELDS.items():
            key = _world_key(CC_ENTITY, str(app_id), pred)
            if conn.execute("SELECT 1 FROM world_belief WHERE key = ?", (key,)).fetchone() is not None:
                world.append({"key": key, "before": _cc_world_lifecycle(before, field),
                              "after": _cc_world_lifecycle(now, field)})
        out.append({"application_id": app_id, "before": before, "after": now,
                    "consumers": {"career": "shown" if shown else "hidden",
                                  "archive_records": (now or {}).get("activity_records", 0) if shown else 0,
                                  "atlas_timeline": "shown" if shown else "hidden",
                                  "world_model": world, "router_grounding": "reads world_model and career",
                                  "learning": "shown" if shown else "hidden"}})
    return out


def _cc_proposer():
    credential, _tag = _request_client.get()
    if credential is not None:
        return "agent:%s" % (_client_scope(credential) or "unknown")
    return "write-token"


@app.post("/os/world/corrections/proposals")
def post_world_correction_proposal(payload: dict = _Body(default=None), x_lilith_os_write: str = _Header(default=None)):
    """Propose a correction batch. Creates a PENDING proposal and returns the exact document and frozen action the
    owner approves with the signer, plus a dry run. Proposing is not approving (D-13): no belief or view changes."""
    _require_write_auth(x_lilith_os_write)
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    reason = payload.get("reason")
    if reason is not None and not (isinstance(reason, str) and len(reason) <= 500):
        raise HTTPException(status_code=400, detail="reason must be at most 500 characters")
    action = payload.get("action")
    if not Path(DB).is_file():   # never create the store
        raise HTTPException(status_code=503, detail="CORRECTION_STORE_UNAVAILABLE")
    conn = _career_conn()
    conn.row_factory = sqlite3.Row
    try:
        try:
            targets = _cc_targets(action, _cc_resolve_activity_refs(conn, payload.get("targets")))
            _cc_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            idx = _cc_index(conn)
            for t in targets:
                _cc_check_target(conn, idx, action, t)
            now = datetime.now(timezone.utc)
            created, expires = _cc_stamp(now), _cc_stamp(now + timedelta(hours=CC_TTL_HOURS))
            base = _cc_revision(conn)
            pid = "wcp." + _cc_digest({"action": action, "targets": targets, "base": base, "at": created})[:24]
            document = {"protocol": CC_DOC_PROTOCOL, "schemaVersion": 1, "proposalId": pid, "action": action,
                        "targets": targets, "expected": {_cc_target_key(t): _cc_fingerprint(conn, t) for t in targets},
                        "baseRevision": base, "createdAt": created, "expiresAt": expires}
            wire = _cc_action_wire(document)
            if conn.execute("SELECT 1 FROM world_correction_proposal WHERE proposal_id = ?", (pid,)).fetchone() is None:
                conn.execute(
                    "INSERT INTO world_correction_proposal (proposal_id, action, document_json, payload_digest,"
                    " action_digest, reason, proposed_by, created_at, expires_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (pid, action, _cc_canonical(document), wire["payloadDigest"], _cc_digest(wire), reason,
                     _cc_proposer(), created, expires))
            preview = _cc_preview(conn, idx, action, targets)
            conn.execute("COMMIT")
        except CorrectionRefused as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise HTTPException(status_code=exc.status, detail=exc.code)
        return {"proposal_id": pid, "status": "PENDING", "document": document, "action": wire,
                "action_digest": _cc_digest(wire), "preview": preview}
    except sqlite3.Error:
        raise HTTPException(status_code=503, detail="CORRECTION_STORE_UNAVAILABLE")
    finally:
        conn.close()


def _cc_proposal_wire(conn, row, idx=None):
    document = json.loads(row["document_json"])
    status = row["status"]
    if status == "PENDING" and _cc_stamp() >= row["expires_at"]:
        status = "EXPIRED"
    out = {"proposal_id": row["proposal_id"], "action": row["action"], "status": status, "reason": row["reason"],
           "proposed_by": row["proposed_by"], "created_at": row["created_at"], "expires_at": row["expires_at"],
           "correction_id": row["correction_id"], "document": document, "action_wire": _cc_action_wire(document),
           "action_digest": row["action_digest"]}
    if idx is not None and status == "PENDING":
        targets = document["targets"]
        out["stale"] = (document["baseRevision"] != idx.revision
                        or any(_cc_fingerprint(conn, t) != document["expected"][_cc_target_key(t)] for t in targets))
        out["preview"] = _cc_preview(conn, idx, document["action"], targets)
    return out


@app.get("/os/world/corrections/review")
def get_world_corrections(status: str = None, limit: int = 100):
    """Proposals (newest first) and applied corrections, with the current correction revision."""
    limit = max(1, min(int(limit), 500))
    try:
        conn = _world_ro_conn()
    except sqlite3.Error:
        raise HTTPException(status_code=503, detail="CORRECTION_STORE_UNAVAILABLE")
    try:
        idx = _cc_index(conn)
        try:
            rows = conn.execute("SELECT * FROM world_correction_proposal ORDER BY created_at DESC, proposal_id"
                                " LIMIT ?", (limit,)).fetchall()
            applied = conn.execute("SELECT correction_id, proposal_id, action, revision, applied_at, revoked_by"
                                   " FROM world_correction ORDER BY revision DESC LIMIT ?", (limit,)).fetchall()
        except sqlite3.OperationalError:
            rows, applied = [], []
        proposals = [_cc_proposal_wire(conn, r, idx) for r in rows]
        if status:
            proposals = [p for p in proposals if p["status"] == status.upper()]
        return {"revision": idx.revision, "proposals": proposals, "corrections": [dict(r) for r in applied],
                "authority_available": _cc_authority is not None}
    finally:
        conn.close()


@app.get("/os/world/corrections/revision")
def get_world_correction_revision():
    """The correction revision; every corrected view changes exactly when this does."""
    return {"revision": _cc_ro_index().revision}


@app.get("/os/world/corrections/proposals/{proposal_id}")
def get_world_correction_proposal(proposal_id: str):
    if not _CC_PROPOSAL_ID.fullmatch(proposal_id or ""):
        raise HTTPException(status_code=404, detail="UNKNOWN_PROPOSAL")
    conn = _world_ro_conn()
    try:
        try:
            row = conn.execute("SELECT * FROM world_correction_proposal WHERE proposal_id = ?",
                               (proposal_id,)).fetchone()
        except sqlite3.OperationalError:
            row = None
        if row is None:
            raise HTTPException(status_code=404, detail="UNKNOWN_PROPOSAL")
        return _cc_proposal_wire(conn, row, _cc_index(conn))
    finally:
        conn.close()


# ---- apply ------------------------------------------------------------------------------------------------------

def _cc_belief_row(conn, key):
    return conn.execute("SELECT * FROM world_belief WHERE key = ?", (key,)).fetchone()


def _cc_fault_point(point):
    if _cc_fault is not None:
        _cc_fault(point)


def _cc_hide(conn, row, cid, reason, now):
    """Lifecycle SUPERSEDED; the belief's live evidence is kept and flagged (never deleted). Notes name the correction
    so a revoke restores exactly what it hid."""
    conn.execute("UPDATE world_belief_evidence SET superseded = 1, note = COALESCE(note, '') || ?"
                 " WHERE belief_key = ? AND superseded = 0", (" [owner_hidden:%s]" % cid, row["key"]))
    conn.execute("UPDATE world_belief SET lifecycle_state = 'SUPERSEDED', updated_at = ?, revision = revision + 1"
                 " WHERE key = ?", (now, row["key"]))
    _world_trace(conn, cid, row["key"], now, row["lifecycle_state"], "SUPERSEDED", row["epistemic_state"],
                 row["epistemic_state"], row["confidence"], row["confidence_basis"], "OWNER_CORRECTION", reason)


def _cc_sync_dispute(conn, key, dispute_cid, now):
    """Exactly the active owner dispute stays open on the key; other owner disputes are resolved (they were revoked)."""
    conn.execute("UPDATE world_belief_conflict SET resolved_at = ? WHERE belief_key = ? AND resolved_at IS NULL"
                 " AND reason LIKE 'owner_disputed:%' AND reason != ?", (now, key, "owner_disputed:%s" % dispute_cid))
    if dispute_cid:
        conn.execute("INSERT OR IGNORE INTO world_belief_conflict (belief_key, conflict_ref, detected_at, reason)"
                     " VALUES (?,?,?,?)", (key, "owner:%s" % dispute_cid, now, "owner_disputed:%s" % dispute_cid))


def _cc_open_conflicts(conn, key):
    return conn.execute("SELECT COUNT(*) FROM world_belief_conflict WHERE belief_key = ? AND resolved_at IS NULL",
                        (key,)).fetchone()[0]


def _cc_write(conn, row, key, app_id, pred, value, epistemic, lifecycle, source_class, cid, reason, now):
    """Set one belief to (value, epistemic, lifecycle), with an evidence row when the value or epistemic changes."""
    vjson = _cc_json(value)
    if row is not None and (row["value_json"], row["epistemic_state"], row["lifecycle_state"]) == (
            vjson, epistemic, lifecycle):
        return False
    if row is None or (row["value_json"], row["epistemic_state"]) != (vjson, epistemic):
        conn.execute(
            "INSERT INTO world_belief_evidence (belief_key, source_class, source_id, source_type, correlation_id,"
            " value_json, epistemic_state, confidence, observed_at, ingested_at, origin_ref, note, superseded)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0)",
            (key, source_class, cid, "career.correction", cid, vjson, epistemic, _EPI_BASE[epistemic], None, now,
             "world_corrections/%s" % cid, reason))
    conf, tier, basis = _world_confidence(epistemic, 0, lifecycle)
    if row is None:
        conn.execute(
            "INSERT INTO world_belief (key, entity_type, entity_id, predicate, value_json, lifecycle_state,"
            " epistemic_state, confidence, confidence_tier, confidence_basis, observed_at, created_at, updated_at,"
            " expires_at, revision) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,1)",
            (key, CC_ENTITY, str(app_id), pred, vjson, lifecycle, epistemic, conf, tier, basis, None, now, now))
        _world_trace(conn, cid, key, now, None, lifecycle, None, epistemic, conf, basis, source_class, reason)
        return True
    conn.execute("UPDATE world_belief SET value_json = ?, lifecycle_state = ?, epistemic_state = ?, confidence = ?,"
                 " confidence_tier = ?, confidence_basis = ?, updated_at = ?, revision = revision + 1 WHERE key = ?",
                 (vjson, lifecycle, epistemic, conf, tier, basis, now, key))
    _world_trace(conn, cid, key, now, row["lifecycle_state"], lifecycle, row["epistemic_state"], epistemic, conf,
                 basis, source_class, reason)
    return True


def _cc_refresh(conn, idx, app_id, cid, reason, now):
    """Bring one application's World Model beliefs in line with the corrected projection. Deterministic and
    idempotent: the same scopes always give the same beliefs. Never invents a belief ingestion did not create,
    except the owner's own confirmations."""
    raw = conn.execute("SELECT ja.stage, ja.role_title, c.name FROM job_applications ja LEFT JOIN companies c"
                       " ON c.id = ja.company_id WHERE ja.id = ?", (app_id,)).fetchone()
    if raw is None:
        return
    view = _cc_app_view(conn, idx, app_id, raw[0], raw[1], raw[2])
    app_state, app_cid = idx.app(app_id)
    for field, pred in CC_FIELDS.items():
        key = _world_key(CC_ENTITY, str(app_id), pred)
        row = _cc_belief_row(conn, key)
        fstate, fvalue, fcid = idx.field(app_id, field)
        if view is None or fstate == "RETRACTED":
            if row is not None and row["lifecycle_state"] != "SUPERSEDED":
                _cc_hide(conn, row, cid, reason, now)
            continue
        if row is None and fstate != "CONFIRMED":
            continue
        dispute_cid = app_cid if app_state == "DISPUTED" else fcid if fstate == "DISPUTED" else None
        _cc_sync_dispute(conn, key, dispute_cid, now)
        if fstate != "CONFIRMED":
            conn.execute("UPDATE world_belief_conflict SET resolved_at = ? WHERE belief_key = ? AND resolved_at IS NULL"
                         " AND reason LIKE 'owner_confirmation_contradicted:%'", (now, key))
        lifecycle = "CONFLICTED" if _cc_open_conflicts(conn, key) else "ACTIVE"
        if fstate == "CONFIRMED":
            value, epistemic, source = fvalue, "USER_ASSERTED", CC_OWNER_SOURCE
        elif dispute_cid:
            value, epistemic, source = json.loads(row["value_json"]), row["epistemic_state"], CC_PROJECTION_SOURCE
        else:
            value, epistemic, source = view["values"][field], "INFERRED", CC_PROJECTION_SOURCE
            if value is None:
                continue
            if row["value_json"] == _cc_json(value) and row["epistemic_state"] != "USER_ASSERTED":
                epistemic = row["epistemic_state"]
        _cc_write(conn, row, key, app_id, pred, value, epistemic, lifecycle, source, cid, reason, now)
    key = _world_key(CC_ENTITY, str(app_id), "last_activity")
    row = _cc_belief_row(conn, key)
    if row is not None:
        if view is None and row["lifecycle_state"] != "SUPERSEDED":
            _cc_hide(conn, row, cid, reason, now)
        elif view is not None and row["lifecycle_state"] == "SUPERSEDED":
            _cc_write(conn, row, key, app_id, "last_activity", json.loads(row["value_json"]), row["epistemic_state"],
                      "ACTIVE", CC_PROJECTION_SOURCE, cid, reason, now)
    key = _world_key(CC_ENTITY, str(app_id), "genuine")
    row = _cc_belief_row(conn, key)
    if app_state == "CONFIRMED" and view is not None:
        _cc_write(conn, row, key, app_id, "genuine", True, "USER_ASSERTED", "ACTIVE", CC_OWNER_SOURCE, cid, reason, now)
    elif row is not None and row["lifecycle_state"] != "SUPERSEDED":
        _cc_hide(conn, row, cid, reason, now)


def _cc_message_evidence(conn, message_id):
    """World evidence origins that came from one message's career events."""
    return ["career_events/%s" % r[0] for r in conn.execute(
        "SELECT id FROM career_events WHERE json_extract(payload_json, '$.message_id') = ?", (message_id,)).fetchall()]


def _cc_apply_locked(conn, proposal, document, verified, now):
    """Inside BEGIN IMMEDIATE. Every step is part of one transaction: a failure anywhere leaves nothing behind."""
    if _cc_revision(conn) != document["baseRevision"]:
        raise CorrectionRefused("REVISION_MOVED")
    action, targets = document["action"], document["targets"]
    for t in targets:
        if _cc_fingerprint(conn, t) != document["expected"][_cc_target_key(t)]:
            raise CorrectionRefused("STALE_TARGET")
    cid = "wco." + _hashlib.sha256(("%s|%s" % (proposal["proposal_id"], verified["evidenceId"]))
                                   .encode("utf-8")).hexdigest()[:24]
    revision = document["baseRevision"] + 1
    apps = _cc_affected_apps(conn, targets)
    snapshot = {"beliefs": [dict(r) for r in conn.execute(
        "SELECT key, value_json, lifecycle_state, epistemic_state, revision FROM world_belief WHERE entity_type = ?"
        " AND entity_id IN (%s) ORDER BY key" % ",".join("?" * len(apps)),
        [CC_ENTITY] + [str(a) for a in apps]).fetchall()] if apps else []}
    conn.execute("INSERT INTO world_correction (correction_id, proposal_id, action, evidence_id, evidence_digest,"
                 " authority_json, revision, applied_at, snapshot_json) VALUES (?,?,?,?,?,?,?,?,?)",
                 (cid, proposal["proposal_id"], action, verified["evidenceId"], verified["evidenceDigest"],
                  _cc_canonical(verified.get("facts") or {}), revision, now, _cc_canonical(snapshot)))
    _cc_fault_point("after_correction_row")
    if action == "revoke":
        for t in targets:
            conn.execute("UPDATE world_correction_scope SET revoked_at = ?, revoked_by = ? WHERE correction_id = ?"
                         " AND revoked_at IS NULL", (now, cid, t["ref"]))
            conn.execute("UPDATE world_correction SET revoked_by = ? WHERE correction_id = ?", (cid, t["ref"]))
            conn.execute("UPDATE world_belief_evidence SET superseded = 0 WHERE note LIKE ?",
                         ("%%[owner_hidden:%s]%%" % t["ref"],))
            conn.execute("UPDATE world_belief_evidence SET superseded = 1, note = COALESCE(note, '') || ?"
                         " WHERE origin_ref = ?", (" [owner_revoked:%s]" % cid, "world_corrections/%s" % t["ref"]))
    else:
        state = CC_STATE[action]
        for t in targets:
            conn.execute("INSERT INTO world_correction_scope (correction_id, scope_kind, scope_ref, field, state,"
                         " value_json, created_at) VALUES (?,?,?,?,?,?,?)",
                         (cid, t["kind"], t["ref"], t.get("field"), state,
                          json.dumps(t["value"]) if "value" in t else None, now))
            if t["kind"] == "message" and state in CC_HIDING:
                for origin in _cc_message_evidence(conn, t["ref"]):
                    conn.execute("UPDATE world_belief_evidence SET superseded = 1, note = COALESCE(note, '') || ?"
                                 " WHERE origin_ref = ? AND superseded = 0", (" [owner_hidden:%s]" % cid, origin))
    _cc_fault_point("after_scopes")
    idx = _cc_index(conn)
    reason = "owner_%s:%s" % ({"confirm": "confirmed", "dispute": "disputed", "retract": "retracted",
                                "quarantine": "quarantined", "revoke": "revoked"}[action], cid)
    for app_id in apps:
        _cc_refresh(conn, idx, app_id, cid, reason, now)
    _cc_fault_point("after_beliefs")
    conn.execute("INSERT INTO world_correction_revision (id, revision, updated_at) VALUES (1, ?, ?)"
                 " ON CONFLICT(id) DO UPDATE SET revision = excluded.revision, updated_at = excluded.updated_at",
                 (revision, now))
    conn.execute("UPDATE world_correction_proposal SET status = 'APPLIED', correction_id = ? WHERE proposal_id = ?",
                 (cid, proposal["proposal_id"]))
    conn.execute("INSERT INTO os_audit_log (app, action, entity_type, entity_id, actor, confidence, reason,"
                 " before_json, after_json, reversible, metadata_json) VALUES ('world-model', ?, 'world_correction',"
                 " ?, 'owner', 1.0, ?, NULL, ?, 1, ?)",
                 ("correction.%s" % action, cid, reason, _cc_canonical({"targets": targets, "revision": revision}),
                  _cc_canonical({"proposal_id": proposal["proposal_id"], "evidence_id": verified["evidenceId"]})))
    _cc_fault_point("after_audit")
    return {"correction_id": cid, "proposal_id": proposal["proposal_id"], "action": action, "revision": revision,
            "applications": apps}


# ---- the First Memory host's commit ---------------------------------------------------------------------------------
# The approval authority is the K-ROOT signer, and only it (ADR-0017 D-12). The First Memory host, launched by the root
# bridge, verifies the signer's evidence in full and RESERVEs it on the signer ledger before it commits here; it then
# CONFIRMs, or ABANDONs. The `owner-correction-commit` credential reaches no one else: root holds it (api.env and the
# root-only client file) and the bridge hands it only to the host it launches. This route cannot verify the signer
# itself (Core API code never reaches the verifier), so it also checks the owner's own WebAuthn proof over exactly this
# proposal: a second binding, never a substitute for the signer's evidence. A proposal applies once and an evidence id
# once (UNIQUE), and never an evidence id the host has fenced (below).

CC_COMMIT_SCOPE = "owner-correction-commit"
CC_APPROVAL_FIELDS = frozenset({"evidence", "challenge", "challengeRecord", "assertion", "ownerCredential"})
CC_CHALLENGE_PROTOCOL = "LILITH_OWNER_MEMORY_PROOF"
CC_CHALLENGE_DOMAIN = b"LILITH_OWNER_MEMORY_CHALLENGE_V2\x00"       # the V2 owner challenge (WebAuthn challenge bytes)
CC_EVIDENCE_DOMAIN = b"LILITH_ACTOR_EVIDENCE_V2\x00"                # the signer's evidence signing bytes
CC_CHALLENGE_MAX = timedelta(seconds=60)
CC_REGISTRATION_ENV = {"LILITH_OWNER_REGISTRATION_DEV": "dev", "LILITH_OWNER_REGISTRATION_PROD": "prod"}
CC_REGISTRATION_FIELDS = frozenset({"protocol", "schemaVersion", "environment", "ownerPrincipal", "rpId", "origin",
                                    "registryTupleVersion", "privacyNoticeVersion", "brokerReleases", "credentials"})
_CC_REGISTRATION_OWNER_UID = 0          # root installs the registration; TEST sets its own uid


def _cc_now():
    return datetime.now(timezone.utc)


def _cc_registration():
    """The root-installed owner registration (`LILITH_OS_OWNER_REGISTRATION`): owner principal, relying party, origin
    and the registered PUBLIC credentials. Missing, foreign-owned, writable or malformed: no correction commits."""
    import stat as _stat
    path = _os.getenv("LILITH_OS_OWNER_REGISTRATION", "")
    try:
        if not path:
            raise ValueError("unset")
        for item in (Path(path), Path(path).parent):
            meta = _os.lstat(item)
            if meta.st_uid != _CC_REGISTRATION_OWNER_UID or meta.st_mode & 0o022 or _stat.S_ISLNK(meta.st_mode):
                raise ValueError("untrusted")
        document = json.loads(Path(path).read_bytes())
        if not isinstance(document, dict) or set(document) != CC_REGISTRATION_FIELDS \
                or CC_REGISTRATION_ENV.get(document["protocol"]) != document["environment"] \
                or type(document["schemaVersion"]) is not int or document["schemaVersion"] != 1 \
                or not all(isinstance(document[k], str) and document[k] for k in ("ownerPrincipal", "rpId", "origin")) \
                or not isinstance(document["credentials"], list):
            raise ValueError("malformed")
        return document
    except (OSError, ValueError, KeyError, TypeError):
        raise CorrectionRefused("OWNER_REGISTRATION_UNAVAILABLE", 503)


def _cc_b64u(value):
    import base64 as _base64
    if not isinstance(value, str):
        raise ValueError("not base64url")
    return _base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _cc_instant(value):
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def _cc_owner_proof(wire, approval):
    """The owner's WebAuthn proof over the V2 challenge for exactly this proposal's frozen action. Returns what the
    apply needs; every refusal is a closed code."""
    def reject(code):
        raise CorrectionRefused("OWNER_PROOF_REJECTED:" + code, 403)

    if not isinstance(approval, dict) or set(approval) != CC_APPROVAL_FIELDS \
            or not isinstance(approval["challenge"], str) or not isinstance(approval["assertion"], dict) \
            or not isinstance(approval["evidence"], dict):
        raise CorrectionRefused("OWNER_APPROVAL_MALFORMED", 400)
    try:
        import rfc8785
        from fido2 import cbor
        from fido2.cose import CoseKey
        from fido2.server import Fido2Server
        from fido2.webauthn import (AttestedCredentialData, AuthenticationResponse, AuthenticatorAssertionResponse,
                                    AuthenticatorData, CollectedClientData, PublicKeyCredentialRpEntity,
                                    UserVerificationRequirement)
    except ImportError:
        raise CorrectionRefused("OWNER_PROOF_UNAVAILABLE", 503)
    registration = _cc_registration()
    raw, assertion, evidence = approval["challenge"], approval["assertion"], approval["evidence"]
    try:
        challenge = json.loads(raw)
        if not isinstance(challenge, dict) or rfc8785.dumps(challenge) != raw.encode("utf-8"):
            raise ValueError("noncanonical")
    except (ValueError, TypeError, rfc8785.CanonicalizationError):
        reject("CHALLENGE_NONCANONICAL")
    digest = _cc_digest(wire)
    request = {"protocol": "LILITH_CAREER_CORRECTION_APPROVAL", "proposalId": wire["actorRefId"], "actionDigest": digest}
    expected = {
        "protocol": CC_CHALLENGE_PROTOCOL, "schemaVersion": 2, "ownerPrincipal": registration["ownerPrincipal"],
        "rpId": registration["rpId"], "deploymentEnvironment": registration["environment"], "actionDigest": digest,
        "requestDigest": _hashlib.sha256(json.dumps(request, sort_keys=True).encode("ascii")).hexdigest(),
        "payloadDigest": wire["payloadDigest"], "operation": wire["operation"], "memoryClass": wire["memoryClass"],
        "subjectNamespace": wire["subjectNamespace"], "subjectKey": wire["subjectKey"], "purpose": wire["purpose"],
        "memoryItemId": wire["actorRefId"], "expectedActiveRevisionId": wire["expectedActiveRevisionId"],
        "restoreTargetRevisionId": None, "restoreTargetDigest": None}
    missing = object()
    if any(type(challenge.get(k, missing)) is not type(v) or challenge[k] != v for k, v in expected.items()):
        reject("ACTION_BINDING_MISMATCH")
    try:
        issued, expires = _cc_instant(challenge["issuedAt"]), _cc_instant(challenge["expiresAt"])
    except (KeyError, TypeError, ValueError):
        reject("CHALLENGE_TIME_INVALID")
    now = _cc_now()
    if not issued <= now < expires or expires - issued > CC_CHALLENGE_MAX:
        reject("CHALLENGE_EXPIRED")
    evidence_id = evidence.get("evidenceId")
    if not (isinstance(evidence_id, str) and 0 < len(evidence_id) <= 128) \
            or evidence.get("challengeId") != challenge.get("challengeId") or evidence.get("actionDigest") != digest \
            or evidence.get("environment") != registration["environment"]:
        reject("EVIDENCE_BINDING_MISMATCH")
    record = assertion.get("credentialRecordId")
    credential = next((c for c in registration["credentials"]
                       if isinstance(c, dict) and c.get("recordId") == record), None)
    if credential is None or credential.get("status") != "ACTIVE" or credential.get("algorithm") != -7 \
            or credential.get("ownerPrincipal") != registration["ownerPrincipal"] \
            or credential.get("rpId") != registration["rpId"] \
            or assertion.get("credentialId") != credential.get("credentialId"):
        reject("CREDENTIAL_NOT_AUTHORIZED")
    try:
        client_raw = _cc_b64u(assertion["clientDataJSON"])
        client = json.loads(client_raw)
        if not isinstance(client, dict) or client.get("crossOrigin", False) is not False:
            raise ValueError("client data")
        cose, rest = cbor.decode_from(_cc_b64u(credential["publicKeyCose"]))
        if rest or not isinstance(cose, dict) or cose.get(3) != -7:
            raise ValueError("unsupported COSE key")
        public = AttestedCredentialData.create(b"\x00" * 16, _cc_b64u(credential["credentialId"]), CoseKey.parse(cose))
        response = AuthenticationResponse(raw_id=public.credential_id, response=AuthenticatorAssertionResponse(
            client_data=CollectedClientData(client_raw),
            authenticator_data=AuthenticatorData(_cc_b64u(assertion["authenticatorData"])),
            signature=_cc_b64u(assertion["signature"])))
        server = Fido2Server(PublicKeyCredentialRpEntity(name="LILITH owner proof", id=registration["rpId"]),
                             verify_origin=lambda value: value == registration["origin"])
        _, state = server.authenticate_begin([public], user_verification=UserVerificationRequirement.REQUIRED,
                                             challenge=_hashlib.sha256(CC_CHALLENGE_DOMAIN + raw.encode("utf-8")).digest())
        server.authenticate_complete(state, [public], response)
    except (ValueError, TypeError, KeyError, IndexError, OverflowError, AttributeError):
        reject("INVALID_WEBAUTHN_ASSERTION")
    try:
        signed = rfc8785.dumps({k: v for k, v in evidence.items() if k != "signature"})
    except (TypeError, ValueError, rfc8785.CanonicalizationError):
        reject("EVIDENCE_BINDING_MISMATCH")
    return {"evidenceId": evidence_id, "evidenceDigest": _hashlib.sha256(CC_EVIDENCE_DOMAIN + signed).hexdigest(),
            "challengeId": challenge["challengeId"], "actionDigest": digest,
            "facts": {"verifier": "core-api-owner-proof", "environment": registration["environment"],
                      "credentialRecordId": record, "signerUse": "HOST"}}


class _CCHostCommitAuthority:
    """The apply authority for the First Memory host's commit: the owner proof is verified here; the signer-side single
    use is the host's (it RESERVEd before calling, and CONFIRMs or ABANDONs after the answer)."""

    def verify(self, wire, approval):
        return _cc_owner_proof(wire, approval)

    def reserve(self, verified, proposal_id):
        return None

    def confirm(self, verified, proposal_id, correction_id, revision):
        return False

    def abandon(self, verified, proposal_id):
        return None


_CC_HOST_COMMIT = _CCHostCommitAuthority()


@app.post("/os/world/corrections/apply")
def post_world_correction_apply(payload: dict = _Body(default=None), x_lilith_os_write: str = _Header(default=None)):
    """Apply one PENDING proposal with the owner's signer evidence over its frozen action (ADR-0017 D-12). No agent
    applies (D-13): a scoped client credential is refused, except the First Memory host's commit credential, which
    still needs the owner's own proof over this proposal (above)."""
    _require_write_auth(x_lilith_os_write)
    client = _request_client.get()[0]
    if client is not None and _client_scope(client) != CC_COMMIT_SCOPE:
        raise HTTPException(status_code=403, detail="CORRECTION_APPROVAL_NOT_AGENT")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    pid, approval = payload.get("proposal_id"), payload.get("approval")
    if not (isinstance(pid, str) and _CC_PROPOSAL_ID.fullmatch(pid)) or not isinstance(approval, dict):
        raise HTTPException(status_code=400, detail="proposal_id and approval are required")
    authority = _CC_HOST_COMMIT if client is not None else _cc_authority
    if authority is None:
        raise HTTPException(status_code=503, detail="CORRECTION_AUTHORITY_UNAVAILABLE")
    if not Path(DB).is_file():
        raise HTTPException(status_code=503, detail="CORRECTION_STORE_UNAVAILABLE")
    conn = _career_conn()
    conn.row_factory = sqlite3.Row
    reserved = None
    try:
        _cc_schema(conn)
        proposal = conn.execute("SELECT * FROM world_correction_proposal WHERE proposal_id = ?", (pid,)).fetchone()
        if proposal is None:
            raise CorrectionRefused("UNKNOWN_PROPOSAL", 404)
        document = json.loads(proposal["document_json"])
        wire = _cc_action_wire(document)
        if _cc_digest(wire) != proposal["action_digest"] or wire["payloadDigest"] != proposal["payload_digest"]:
            raise CorrectionRefused("PROPOSAL_INTEGRITY", 500)
        verified = authority.verify(wire, approval)            # raises CorrectionRefused; never trusts the caller
        if proposal["status"] == "APPLIED":
            done = conn.execute("SELECT * FROM world_correction WHERE proposal_id = ?", (pid,)).fetchone()
            if done is not None and done["evidence_id"] == verified["evidenceId"]:
                return {"correction_id": done["correction_id"], "proposal_id": pid, "action": done["action"],
                        "revision": done["revision"], "replayed": True}
            raise CorrectionRefused("PROPOSAL_ALREADY_APPLIED")
        if proposal["status"] != "PENDING" or _cc_stamp() >= proposal["expires_at"]:
            raise CorrectionRefused("PROPOSAL_EXPIRED", 410)
        if conn.execute("SELECT 1 FROM world_correction WHERE evidence_id = ?",
                        (verified["evidenceId"],)).fetchone() is not None:
            raise CorrectionRefused("EVIDENCE_ALREADY_USED")
        authority.reserve(verified, pid)                       # signer-side single use, before any effect
        reserved = verified
        now = _cc_stamp()
        _cc_fault_point("before_lock")
        conn.execute("BEGIN IMMEDIATE")
        try:
            if conn.execute("SELECT 1 FROM world_correction_fence WHERE evidence_id = ?",
                            (verified["evidenceId"],)).fetchone() is not None:
                raise CorrectionRefused("EVIDENCE_FENCED")     # the host released this evidence: never commit it
            result = _cc_apply_locked(conn, proposal, document, verified, now)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        reserved = None
        result["authority_confirmed"] = bool(authority.confirm(verified, pid, result["correction_id"],
                                                               result["revision"]))
        return result
    except CorrectionRefused as exc:
        if reserved is not None:
            authority.abandon(reserved, pid)
        raise HTTPException(status_code=exc.status, detail=exc.code)
    except sqlite3.Error:
        if reserved is not None:
            authority.abandon(reserved, pid)
        raise HTTPException(status_code=503, detail="CORRECTION_STORE_UNAVAILABLE")
    except BaseException:
        if reserved is not None:               # rolled back: the evidence is released, never half-used
            authority.abandon(reserved, pid)
        raise
    finally:
        conn.close()


@app.post("/os/world/corrections/fence")
def post_world_correction_fence(payload: dict = _Body(default=None), x_lilith_os_write: str = _Header(default=None)):
    """The First Memory host's recovery of an interrupted commit. Under the same write lock as apply: an evidence id
    already committed answers APPLIED (the host CONFIRMs it); otherwise it is fenced, so no apply still in flight can
    commit it later, and the answer is FENCED (the host ABANDONs it). Fencing only ever prevents a commit."""
    _require_write_auth(x_lilith_os_write)
    if _client_scope(_request_client.get()[0]) != CC_COMMIT_SCOPE:
        raise HTTPException(status_code=403, detail="CORRECTION_FENCE_HOST_ONLY")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    pid, evidence_id = payload.get("proposal_id"), payload.get("evidence_id")
    if not (isinstance(pid, str) and _CC_PROPOSAL_ID.fullmatch(pid)) \
            or not (isinstance(evidence_id, str) and 0 < len(evidence_id) <= 128):
        raise HTTPException(status_code=400, detail="proposal_id and evidence_id are required")
    if not Path(DB).is_file():
        raise HTTPException(status_code=503, detail="CORRECTION_STORE_UNAVAILABLE")
    conn = _career_conn()
    try:
        _cc_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            done = conn.execute("SELECT correction_id, proposal_id, revision FROM world_correction"
                                " WHERE evidence_id = ?", (evidence_id,)).fetchone()
            if done is None:
                conn.execute("INSERT OR IGNORE INTO world_correction_fence (evidence_id, proposal_id, fenced_at)"
                             " VALUES (?, ?, ?)", (evidence_id, pid, _cc_stamp()))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    except sqlite3.Error:
        raise HTTPException(status_code=503, detail="CORRECTION_STORE_UNAVAILABLE")
    finally:
        conn.close()
    if done is None:
        return {"state": "FENCED", "proposal_id": pid, "evidence_id": evidence_id}
    return {"state": "APPLIED", "proposal_id": done[1], "evidence_id": evidence_id, "correction_id": done[0],
            "revision": done[2]}


# ---- live-ingestion holds (no revival, D-9) ---------------------------------------------------------------------

def _cc_hold(conn, entity_id, predicate, vjson):
    """How an owner correction governs new evidence for one career belief: None (normal reconciliation), or
    ("hide" | "dispute" | "contradicts", correction id). Called by _world_reconcile before any rule."""
    idx = _cc_index(conn)
    if idx.empty:
        return None
    app_state, app_cid = idx.app(entity_id)
    if app_state in CC_HIDING:
        return "hide", app_cid
    if predicate == "genuine":
        return None
    try:
        app_id = int(entity_id)
    except (TypeError, ValueError):
        return None
    proj = _cc_projection(conn, idx, app_id, None)
    if proj is None:
        return "hide", idx.hiding_message_cid() or "messages"
    field = {v: k for k, v in CC_FIELDS.items()}.get(predicate)
    if field is None:
        return None
    fstate, fvalue, fcid = idx.field(app_id, field)
    if fstate == "RETRACTED":
        return "hide", fcid
    if fstate == "CONFIRMED":
        return None if vjson == _cc_json(fvalue) else ("contradicts", fcid)
    if fstate == "DISPUTED" or app_state == "DISPUTED":
        return "dispute", fcid or app_cid
    if field == "stage" and proj[1] and vjson != _cc_json(proj[0]):
        return "hide", idx.hiding_message_cid()     # a retracted message no longer moves the stage
    return None


def _cc_held(conn, hold, key, corr, now, source_class, epistemic, row):
    """Record the held evidence and its trace. The belief does not change, except to show a new conflict."""
    kind, cid = hold
    ev_id = conn.execute("SELECT MAX(id) FROM world_belief_evidence WHERE belief_key = ?", (key,)).fetchone()[0]
    life = row["lifecycle_state"] if row is not None else "SUPERSEDED"
    epi = row["epistemic_state"] if row is not None else epistemic
    conf = row["confidence"] if row is not None else 0.0
    basis = row["confidence_basis"] if row is not None else "owner_correction_holds"
    if kind == "hide":
        conn.execute("UPDATE world_belief_evidence SET superseded = 1, note = COALESCE(note, '') || ? WHERE id = ?",
                     (" [owner_hidden:%s]" % cid, ev_id))
        _world_trace(conn, corr, key, now, life, life, epi, epi, conf, basis, source_class, "owner_correction_holds")
        return {"key": key, "action": "noop", "reason": "owner_correction_holds"}
    if kind == "dispute":
        _world_trace(conn, corr, key, now, life, life, epi, epi, conf, basis, source_class, "owner_dispute_holds")
        return {"key": key, "action": "noop", "reason": "owner_dispute_holds"}
    conn.execute("INSERT OR IGNORE INTO world_belief_conflict (belief_key, conflict_ref, detected_at, reason)"
                 " VALUES (?,?,?,?)", (key, "evidence:%s" % ev_id, now, "owner_confirmation_contradicted:%s" % cid))
    new_life = life
    if row is not None and life != "CONFLICTED":
        conf, tier, basis = _world_confidence(epi, 0, "CONFLICTED")
        conn.execute("UPDATE world_belief SET lifecycle_state = 'CONFLICTED', confidence = ?, confidence_tier = ?,"
                     " confidence_basis = ?, updated_at = ?, revision = revision + 1 WHERE key = ?",
                     (conf, tier, basis, now, key))
        new_life = "CONFLICTED"
    _world_trace(conn, corr, key, now, life, new_life, epi, epi, conf, basis, source_class,
                 "owner_confirmation_contradicted", conflict=[key])
    return {"key": key, "action": "conflicted", "reason": "owner_confirmation_contradicted"}


def _cc_relabel_career_inferences(conn):
    """Once per store: model-classified career fields were recorded as OBSERVED; they are interpretations (ADR-0017
    D-7). Relabels them INFERRED with a trace per belief. Values, lifecycles and history are unchanged."""
    _ensure_world_ingest_schema(conn)
    if _world_cursor_get(conn, "career_epistemic_relabel_v1"):
        return 0
    now = _wm_now()
    rows = conn.execute("SELECT * FROM world_belief WHERE entity_type = ? AND predicate IN ('status', 'role',"
                        " 'company') AND epistemic_state = 'OBSERVED'", (CC_ENTITY,)).fetchall()
    for r in rows:
        conf, tier, basis = _world_confidence("INFERRED", 0, r["lifecycle_state"])
        conn.execute("UPDATE world_belief SET epistemic_state = 'INFERRED', confidence = ?, confidence_tier = ?,"
                     " confidence_basis = ?, updated_at = ? WHERE key = ?", (conf, tier, basis, now, r["key"]))
        conn.execute("UPDATE world_belief_evidence SET epistemic_state = 'INFERRED' WHERE belief_key = ? AND"
                     " epistemic_state = 'OBSERVED' AND source_class IN ('LIVE_CONNECTOR', ?)",
                     (r["key"], CC_CLASSIFIER_SOURCE))
        _world_trace(conn, "relabel_" + now, r["key"], now, r["lifecycle_state"], r["lifecycle_state"], "OBSERVED",
                     "INFERRED", conf, basis, "SYSTEM", "relabel_model_classification")
    _world_cursor_set(conn, "career_epistemic_relabel_v1", 1)
    conn.commit()
    return len(rows)

# ============================================================================
# END CAREER CORRECTIONS
# ============================================================================
