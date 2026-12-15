"""Cable lines and the red-light line check.

A line is the cable route from its start point, with junctions and customer
connections in the order the cable reaches them. When a Railtel customer reports a
red light, their neighbours on the line are status-checked in one portal login and
the moment each line went down is compared: customers that dropped within a few
minutes of the complainant share the fault, and the break sits just past the last
customer that stayed online.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime

from .db import log_activity, transaction
from .money import now_iso, parse_date, parse_datetime, today

log = logging.getLogger("vk_platform.line_check")

# Railtel AAA marks every line behind a cut down within a minute or two of each other.
SAME_FAULT_MINUTES = 15
NEIGHBOURS_EACH_SIDE = 3
MAX_CHECKS = 12
TRIGGER_CATEGORIES = frozenset({"internet_red_light"})
CHECKABLE_PROVIDERS = frozenset({"railtel"})

VERDICT_LABELS = {
    "house": "Problem at the customer's house",
    "break": "Cable break on the line",
    "feeder": "Start of the line is down",
    "power": "Power cut likely",
    "online": "Line is online now",
    "unclear": "Not sure — check on site",
    "unknown": "Could not read the line",
}


# --------------------------------------------------------------------------- #
# Lines and points
# --------------------------------------------------------------------------- #

def list_lines(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT nl.*, "
        "  (SELECT COUNT(*) FROM line_points lp WHERE lp.line_id = nl.id AND lp.kind = 'connection') AS customers, "
        "  (SELECT COUNT(*) FROM line_points lp WHERE lp.line_id = nl.id AND lp.kind = 'junction') AS junctions "
        "FROM network_lines nl ORDER BY nl.name COLLATE NOCASE"
    ).fetchall()


def get_line(conn: sqlite3.Connection, line_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM network_lines WHERE id = ?", (line_id,)).fetchone()


def create_line(conn: sqlite3.Connection, *, name: str, area: str = "", notes: str = "",
                actor: str | None = None) -> int:
    stamp = now_iso()
    cur = conn.execute(
        "INSERT INTO network_lines(name, area, notes, created_by, created_at, updated_at) "
        "VALUES(?, ?, ?, ?, ?, ?)",
        (name.strip(), area.strip(), notes.strip(), actor, stamp, stamp),
    )
    return int(cur.lastrowid)


def update_line(conn: sqlite3.Connection, line_id: int, *, name: str, area: str, notes: str) -> None:
    conn.execute(
        "UPDATE network_lines SET name = ?, area = ?, notes = ?, updated_at = ? WHERE id = ?",
        (name.strip(), area.strip(), notes.strip(), now_iso(), line_id),
    )


def line_points(conn: sqlite3.Connection, line_id: int) -> list[dict]:
    """Points in cable order, with the connection's last known online state."""
    from .repo import CONNECTION_EFFECTIVE_EXPIRY_SQL

    rows = conn.execute(
        "SELECT lp.id, lp.line_id, lp.position, lp.kind, lp.label, lp.connection_id, "
        "       cn.provider, cn.upstream_id, cn.status AS connection_status, "
        "       cn.link_state, cn.link_since, cn.last_synced_at, "
        f"      ({CONNECTION_EFFECTIVE_EXPIRY_SQL}) AS effective_expiry, "
        "       c.id AS customer_id, c.name AS customer_name, c.phone AS customer_phone "
        "FROM line_points lp "
        "LEFT JOIN connections cn ON cn.id = lp.connection_id "
        "LEFT JOIN packages p ON p.id = cn.package_id "
        "LEFT JOIN customers c ON c.id = cn.customer_id "
        "WHERE lp.line_id = ? ORDER BY lp.position, lp.id",
        (line_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def _renumber(conn: sqlite3.Connection, line_id: int) -> None:
    ids = [r["id"] for r in conn.execute(
        "SELECT id FROM line_points WHERE line_id = ? ORDER BY position, id", (line_id,)
    )]
    for pos, point_id in enumerate(ids, start=1):
        conn.execute("UPDATE line_points SET position = ? WHERE id = ?", (pos, point_id))


def add_point(conn: sqlite3.Connection, line_id: int, *, kind: str, label: str = "",
              connection_id: int | None = None, after_position: int | None = None) -> int:
    """Insert a point after `after_position` (0 = at the start, None = at the end)."""
    if kind not in ("junction", "connection"):
        raise ValueError("Unknown point type.")
    if kind == "connection":
        if not connection_id:
            raise ValueError("Pick the customer's connection.")
        taken = conn.execute(
            "SELECT nl.name FROM line_points lp JOIN network_lines nl ON nl.id = lp.line_id "
            "WHERE lp.connection_id = ?",
            (connection_id,),
        ).fetchone()
        if taken:
            raise ValueError(f"This connection is already on line “{taken['name']}”.")
    elif not label.strip():
        raise ValueError("Give the junction a name, e.g. JB-2 near temple.")
    _renumber(conn, line_id)
    last = conn.execute(
        "SELECT COALESCE(MAX(position), 0) AS n FROM line_points WHERE line_id = ?", (line_id,)
    ).fetchone()["n"]
    pos = last + 1 if after_position is None else max(0, min(int(after_position), last)) + 1
    conn.execute(
        "UPDATE line_points SET position = position + 1 WHERE line_id = ? AND position >= ?",
        (line_id, pos),
    )
    cur = conn.execute(
        "INSERT INTO line_points(line_id, position, kind, label, connection_id, created_at) "
        "VALUES(?, ?, ?, ?, ?, ?)",
        (line_id, pos, kind, label.strip(), connection_id if kind == "connection" else None, now_iso()),
    )
    conn.execute("UPDATE network_lines SET updated_at = ? WHERE id = ?", (now_iso(), line_id))
    return int(cur.lastrowid)


def move_point(conn: sqlite3.Connection, point_id: int, direction: str) -> int | None:
    row = conn.execute("SELECT line_id FROM line_points WHERE id = ?", (point_id,)).fetchone()
    if row is None:
        return None
    line_id = int(row["line_id"])
    _renumber(conn, line_id)
    ids = [r["id"] for r in conn.execute(
        "SELECT id FROM line_points WHERE line_id = ? ORDER BY position", (line_id,)
    )]
    i = ids.index(point_id)
    j = i - 1 if direction == "up" else i + 1
    if 0 <= j < len(ids):
        ids[i], ids[j] = ids[j], ids[i]
        for pos, pid in enumerate(ids, start=1):
            conn.execute("UPDATE line_points SET position = ? WHERE id = ?", (pos, pid))
    return line_id


def remove_point(conn: sqlite3.Connection, point_id: int) -> int | None:
    row = conn.execute("SELECT line_id FROM line_points WHERE id = ?", (point_id,)).fetchone()
    if row is None:
        return None
    conn.execute("DELETE FROM line_points WHERE id = ?", (point_id,))
    _renumber(conn, int(row["line_id"]))
    return int(row["line_id"])


def find_connection(conn: sqlite3.Connection, text: str) -> tuple[sqlite3.Row | None, str]:
    """Resolve what a technician typed: Railtel login, STB / card number, or phone."""
    q = (text or "").strip()
    if not q:
        return None, "Type the Railtel login, STB number or phone."
    rows = conn.execute(
        "SELECT cn.id, cn.provider, cn.upstream_id, c.name FROM connections cn "
        "JOIN customers c ON c.id = cn.customer_id "
        "WHERE cn.status != 'terminated' AND (lower(cn.upstream_id) = lower(?) "
        "      OR lower(COALESCE(cn.card_number, '')) = lower(?))",
        (q, q),
    ).fetchall()
    if not rows:
        digits = "".join(ch for ch in q if ch.isdigit())
        if len(digits) >= 10:
            rows = conn.execute(
                "SELECT cn.id, cn.provider, cn.upstream_id, c.name FROM connections cn "
                "JOIN customers c ON c.id = cn.customer_id "
                "WHERE cn.status != 'terminated' AND (c.phone LIKE ? OR c.alt_phone LIKE ?) "
                "ORDER BY CASE cn.provider WHEN 'railtel' THEN 0 ELSE 1 END",
                (f"%{digits[-10:]}", f"%{digits[-10:]}"),
            ).fetchall()
            railtel = [r for r in rows if r["provider"] == "railtel"]
            rows = railtel or rows
    if not rows:
        return None, f"No connection found for “{q}”."
    if len(rows) > 1:
        names = ", ".join(f"{r['name']} ({r['upstream_id']})" for r in rows[:4])
        return None, f"More than one match — type the exact login: {names}"
    return rows[0], ""


def point_for_connection(conn: sqlite3.Connection, connection_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT lp.*, nl.name AS line_name FROM line_points lp "
        "JOIN network_lines nl ON nl.id = lp.line_id WHERE lp.connection_id = ?",
        (connection_id,),
    ).fetchone()


def mappable_connection(conn: sqlite3.Connection, customer_id: int) -> sqlite3.Row | None:
    """Prefer the live Railtel line; otherwise any live connection at this house."""
    return conn.execute(
        "SELECT id, provider FROM connections WHERE customer_id = ? "
        "AND lower(COALESCE(status, '')) NOT IN ('terminated', 'inactive') "
        "ORDER BY CASE provider WHEN 'railtel' THEN 0 ELSE 1 END, id LIMIT 1",
        (int(customer_id),),
    ).fetchone()


def map_on_close(
    conn: sqlite3.Connection,
    *,
    customer_id: int,
    line_id: int | None,
    pole_tag: str = "",
) -> str:
    """On ticket close: hang this house on a cable line when the agent picks one."""
    pole = (pole_tag or "").strip()
    if not line_id:
        return ""
    line = get_line(conn, int(line_id))
    if line is None:
        return ""
    cn = mappable_connection(conn, customer_id)
    if cn is None:
        return ""
    existing = point_for_connection(conn, int(cn["id"]))
    if existing:
        if pole:
            conn.execute(
                "UPDATE line_points SET label = ? WHERE id = ?",
                (pole, int(existing["id"])),
            )
        return str(existing["line_name"] or line["name"])
    try:
        add_point(
            conn,
            int(line_id),
            kind="connection",
            label=pole,
            connection_id=int(cn["id"]),
        )
    except ValueError:
        return str(line["name"])
    return str(line["name"])


def lines_for_customer(conn: sqlite3.Connection, customer_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT lp.id AS point_id, lp.position, nl.id AS line_id, nl.name AS line_name, "
        "cn.upstream_id FROM line_points lp "
        "JOIN network_lines nl ON nl.id = lp.line_id "
        "JOIN connections cn ON cn.id = lp.connection_id WHERE cn.customer_id = ?",
        (customer_id,),
    ).fetchall()


# --------------------------------------------------------------------------- #
# Which neighbours to check
# --------------------------------------------------------------------------- #

def _usable(point: dict) -> bool:
    """Only paid-up, live connections tell us anything about the cable."""
    if (point.get("provider") or "") not in CHECKABLE_PROVIDERS:
        return False
    if (point.get("connection_status") or "") != "active":
        return False
    exp = parse_date(point.get("effective_expiry") or "")
    return exp is None or exp >= today()


def plan_checks(points: list[dict], target_connection_id: int) -> list[dict]:
    """The complainant, neighbours on both sides, the customer after each junction
    on the way up, and the first customer on the line — capped at MAX_CHECKS."""
    idx = next(i for i, p in enumerate(points) if p.get("connection_id") == target_connection_id)
    checkable = [i for i, p in enumerate(points) if p["kind"] == "connection" and _usable(p)]
    picks: dict[int, list[str]] = {idx: ["complainant"]}

    def pick(i: int, role: str) -> None:
        if len(picks) >= MAX_CHECKS and i not in picks:
            return
        picks.setdefault(i, []).append(role)

    before = [i for i in checkable if i < idx][::-1][:NEIGHBOURS_EACH_SIDE]
    after = [i for i in checkable if i > idx][:NEIGHBOURS_EACH_SIDE]
    for i in before:
        pick(i, "before")
    for i in after:
        pick(i, "after")
    first = next((i for i in checkable if i != idx), None)
    if first is not None and first < idx:
        pick(first, "first")
    for j in range(idx - 1, -1, -1):
        if points[j]["kind"] != "junction":
            continue
        nxt = next((i for i in checkable if j < i < idx), None)
        if nxt is not None:
            pick(nxt, "after_junction")
    return [
        {"index": i, "point_id": points[i]["id"], "connection_id": points[i]["connection_id"],
         "roles": roles}
        for i, roles in sorted(picks.items())
    ]


# --------------------------------------------------------------------------- #
# Decision
# --------------------------------------------------------------------------- #

def _name(p: dict) -> str:
    return p.get("customer_name") or p.get("upstream_id") or p.get("label") or "?"


def _when(dt: datetime | None) -> str:
    if dt is None:
        return "an unknown time"
    clock = dt.strftime("%I:%M %p").lstrip("0")
    if dt.date() == today():
        return f"{clock} today"
    return f"{dt.day} {dt.strftime('%b')}, {clock}"


def analyse(points: list[dict], states: dict[int, dict], target_connection_id: int) -> dict:
    """Decide where the fault is from who is up, who is down, and when each went down.

    `states[connection_id]` = {"checked": bool, "state": "online"|"offline"|"",
    "since": datetime|None}. Only checked points take part; everything else is
    reported as not checked.
    """
    idx = next(i for i, p in enumerate(points) if p.get("connection_id") == target_connection_id)
    target = points[idx]
    tgt = states.get(target_connection_id) or {}
    window = SAME_FAULT_MINUTES * 60
    fault_at: datetime | None = tgt.get("since") if tgt.get("state") == "offline" else None

    def classify(i: int) -> str:
        p = points[i]
        if p["kind"] != "connection":
            return "junction"
        s = states.get(p["connection_id"])
        if not s or not s.get("checked"):
            return "not_checked"
        state, since = s.get("state"), s.get("since")
        if state == "offline":
            if fault_at is None or since is None:
                return "down"
            gap = (since - fault_at).total_seconds()
            if abs(gap) <= window:
                return "same"
            return "earlier" if gap < 0 else "later"
        if state == "online":
            if fault_at is not None and since is not None and since > fault_at:
                return "recovered"
            return "up"
        return "unknown"

    classes = [classify(i) for i in range(len(points))]
    details = []
    for i, p in enumerate(points):
        s = states.get(p.get("connection_id") or 0) or {}
        details.append({
            "index": i,
            "kind": p["kind"],
            "name": _name(p),
            "upstream_id": p.get("upstream_id") or "",
            "class": "complainant" if i == idx else classes[i],
            "state": s.get("state") or "",
            "since": s["since"].strftime("%Y-%m-%d %H:%M:%S") if s.get("since") else "",
        })

    base = {"target_index": idx, "fault_at": fault_at.strftime("%Y-%m-%d %H:%M:%S") if fault_at else "",
            "details": details, "x_index": None, "y_index": None, "affected": []}

    if tgt.get("state") == "online":
        since = tgt.get("since")
        return {**base, "verdict": "online", "confidence": "high", "summary": (
            f"{_name(target)}'s line is online now"
            + (f" (up since {_when(since)})" if since else "")
            + ". Ask them to restart the modem. If the red light stays, check the patch cord "
            "and ONU at the house."
        )}
    if tgt.get("state") != "offline":
        return {**base, "verdict": "unknown", "confidence": "low", "summary": (
            f"Railtel did not report {_name(target)}'s line status. Run the check again, "
            "or send a technician to the house."
        )}

    same_like = {"same", "down"}
    x = None
    y = idx
    for j in range(idx - 1, -1, -1):
        c = classes[j]
        if c == "up":
            x = j
            break
        if c in same_like:
            y = j
    after_same = [j for j in range(idx + 1, len(points)) if classes[j] in same_like]
    after_up = next((j for j in range(idx + 1, len(points)) if classes[j] == "up"), None)
    affected = [j for j in range(y, idx) if classes[j] in same_like] + [idx] + after_same
    affected_names = ", ".join(_name(points[j]) for j in affected)
    lo = (x + 1) if x is not None else 0
    junctions = [points[j]["label"] for j in range(lo, y) if points[j]["kind"] == "junction"]
    timed = fault_at is not None

    notes = []
    recovered = [j for j, c in enumerate(classes) if c == "recovered"]
    if recovered:
        notes.append(
            f"{len(recovered)} neighbour(s) came back online after {_when(fault_at)} "
            f"({', '.join(_name(points[j]) for j in recovered)}) — a power cut is likely. "
            "Recheck in 15 minutes before sending a technician."
        )
    unrelated = [j for j, c in enumerate(classes) if c in ("earlier", "later")]
    if unrelated:
        notes.append("Ignored (went offline at a different time): " + ", ".join(
            f"{_name(points[j])} ({_when(states[points[j]['connection_id']]['since'])})" for j in unrelated
        ))
    missing = [j for j, c in enumerate(classes) if c in ("unknown",)]
    if missing:
        notes.append("No answer from Railtel for: " + ", ".join(_name(points[j]) for j in missing))

    if x is not None and y == idx and not after_same:
        verdict = "house"
        confidence = "high" if (after_up is not None and timed) else "medium"
        summary = (
            f"Only {_name(target)} went offline ({_when(fault_at)}). "
            f"{_name(points[x])} before them is online"
            + (f", and {_name(points[after_up])} after them too" if after_up is not None else "")
            + ". The line is fine up to the house — check the drop cable, patch cord, "
            "adaptor or ONU at the customer's house."
        )
    elif x is not None:
        verdict = "break"
        confidence = "high" if (len(affected) >= 2 and timed) else "medium"
        summary = (
            f"Break likely between {_name(points[x])} (online) and {_name(points[y])} (offline). "
            f"{len(affected)} customer(s) went offline together at {_when(fault_at)}: {affected_names}."
            + (f" Check {', '.join(junctions)} on this stretch." if junctions else "")
        )
    else:
        upstream_checked = [j for j in range(idx) if classes[j] not in ("junction", "not_checked")]
        if not upstream_checked and not after_same and after_up is not None:
            verdict = "house"
            confidence = "medium"
            summary = (
                f"Only {_name(target)} went offline ({_when(fault_at)}); "
                f"{_name(points[after_up])} after them is online. Check the drop cable, patch cord, "
                "adaptor or ONU at the customer's house."
            )
        elif len(affected) >= 2 or (upstream_checked and all(classes[j] in same_like for j in upstream_checked)):
            verdict = "feeder"
            confidence = "high" if (len(affected) >= 3 and timed) else "medium"
            first_junction = next((p["label"] for p in points[:y] if p["kind"] == "junction"), "")
            summary = (
                f"Everyone checked from the start of the line is down since {_when(fault_at)} "
                f"({len(affected)} customer(s): {affected_names}). Check the start of the line"
                + (f" ({first_junction})" if first_junction else "")
                + ", the feeder cable or power at the node."
            )
        else:
            verdict = "unclear"
            confidence = "low"
            summary = (
                f"{_name(target)} is offline since {_when(fault_at)}, but no neighbour before them "
                "could be confirmed online. Check the house first, then the line towards the start."
            )

    if len(recovered) >= 2 and verdict in ("house", "unclear"):
        verdict = "power"
        confidence = "medium"
        summary = (
            f"{_name(target)} went offline at {_when(fault_at)}, and "
            f"{', '.join(_name(points[j]) for j in recovered)} went down and came back after that — "
            "looks like a power cut, not a cable break. Ask the customer to check power to the "
            "modem and ONU, and recheck in 15 minutes before sending a technician."
        )
        notes = [n for n in notes if "power cut" not in n]
    if notes:
        summary += " " + " ".join(notes)
    return {**base, "verdict": verdict, "confidence": confidence, "summary": summary,
            "x_index": x, "y_index": y, "affected": affected}


# --------------------------------------------------------------------------- #
# Running a check
# --------------------------------------------------------------------------- #

def latest_checks(conn: sqlite3.Connection, complaint_ids: list[int]) -> dict[int, dict]:
    if not complaint_ids:
        return {}
    marks = ",".join("?" * len(complaint_ids))
    rows = conn.execute(
        f"SELECT lc.*, nl.name AS line_name, j.status AS job_status FROM line_checks lc "
        f"LEFT JOIN network_lines nl ON nl.id = lc.line_id "
        f"LEFT JOIN upstream_jobs j ON j.id = lc.job_id "
        f"WHERE lc.id IN (SELECT MAX(id) FROM line_checks WHERE complaint_id IN ({marks}) "
        f"GROUP BY complaint_id)",
        complaint_ids,
    ).fetchall()
    out = {}
    for r in rows:
        item = dict(r)
        if item["status"] == "checking" and item["job_status"] in ("failed", "cancelled"):
            item["status"] = "failed"
            item["summary"] = "The Railtel status check was cancelled or failed. Run it again."
        try:
            item["result"] = json.loads(r["result_json"] or "{}")
        except json.JSONDecodeError:
            item["result"] = {}
        try:
            item["plan"] = json.loads(r["plan_json"] or "{}")
        except json.JSONDecodeError:
            item["plan"] = {}
        out[int(r["complaint_id"])] = item
    return out


def start_check(conn: sqlite3.Connection, complaint_id: int, *, actor: str | None = None) -> dict:
    """Queue the neighbour status checks for a complaint. Runs inside the caller's transaction."""
    from .upstream.jobs import PRIORITY_INTERACTIVE, enqueue_status_batch

    complaint = conn.execute("SELECT id, customer_id FROM complaints WHERE id = ?",
                             (complaint_id,)).fetchone()
    if complaint is None:
        return {"status": "error", "message": "Complaint not found."}
    open_check = conn.execute(
        "SELECT lc.id FROM line_checks lc JOIN upstream_jobs j ON j.id = lc.job_id "
        "WHERE lc.complaint_id = ? AND lc.status = 'checking' "
        "AND j.status IN ('queued', 'running', 'awaiting_confirm', 'awaiting_otp')",
        (complaint_id,),
    ).fetchone()
    if open_check:
        return {"status": "checking", "message": "A line check is already running."}
    conn.execute(
        "UPDATE line_checks SET status = 'failed', finished_at = ? "
        "WHERE complaint_id = ? AND status = 'checking'",
        (now_iso(), complaint_id),
    )

    stamp = now_iso()
    placed = conn.execute(
        "SELECT lp.line_id, lp.connection_id FROM line_points lp "
        "JOIN connections cn ON cn.id = lp.connection_id "
        "WHERE cn.customer_id = ? AND cn.provider = 'railtel' AND cn.status != 'terminated' "
        "ORDER BY lp.id LIMIT 1",
        (complaint["customer_id"],),
    ).fetchone()
    if placed is None:
        has_railtel = conn.execute(
            "SELECT 1 FROM connections WHERE customer_id = ? AND provider = 'railtel' "
            "AND status != 'terminated'", (complaint["customer_id"],)
        ).fetchone()
        message = (
            "Not on a line yet — add this customer on the Lines page so neighbours can be checked."
            if has_railtel else "No Railtel connection — the line check works for Railtel only."
        )
        conn.execute(
            "INSERT INTO line_checks(complaint_id, status, summary, requested_by, created_at, finished_at) "
            "VALUES(?, 'no_line', ?, ?, ?, ?)",
            (complaint_id, message, actor, stamp, stamp),
        )
        return {"status": "no_line", "message": message}

    line_id = int(placed["line_id"])
    target = int(placed["connection_id"])
    points = line_points(conn, line_id)
    plan = plan_checks(points, target)
    job_id = enqueue_status_batch(
        conn,
        provider="railtel",
        connection_ids=[p["connection_id"] for p in plan],
        requested_by=f"Line check · {actor or 'system'}",
        priority=PRIORITY_INTERACTIVE,
        allow_parallel=True,
    )
    cur = conn.execute(
        "INSERT INTO line_checks(complaint_id, line_id, connection_id, job_id, status, plan_json, "
        "requested_by, created_at) VALUES(?, ?, ?, ?, 'checking', ?, ?, ?)",
        (complaint_id, line_id, target, job_id, json.dumps({"checks": plan}), actor, stamp),
    )
    log_activity(
        conn, "line_check_started",
        f"Line check queued for complaint #{complaint_id} — {len(plan)} connection(s) on the line",
        actor=actor, customer_id=int(complaint["customer_id"]), connection_id=target,
        meta_json=json.dumps({"line_check_id": int(cur.lastrowid), "job_id": job_id}),
    )
    return {"status": "checking", "message": f"Checking {len(plan)} connection(s) on the line."}


def on_job_finished(job_id: int) -> None:
    """Called by the worker after a status batch ends; finishes any line check waiting on it."""
    note = None
    complaint_id = None
    with transaction() as conn:
        check = conn.execute(
            "SELECT * FROM line_checks WHERE job_id = ? AND status = 'checking'", (job_id,)
        ).fetchone()
        if check is None:
            return
        job = conn.execute("SELECT status, error FROM upstream_jobs WHERE id = ?", (job_id,)).fetchone()
        if job is None or job["status"] not in ("done", "failed", "cancelled"):
            return
        stamp = now_iso()
        complaint_id = int(check["complaint_id"]) if check["complaint_id"] else None
        if job["status"] != "done":
            summary = f"Line check could not reach Railtel ({job['error'] or job['status']}). Run it again."
            conn.execute(
                "UPDATE line_checks SET status = 'failed', summary = ?, finished_at = ? WHERE id = ?",
                (summary, stamp, check["id"]),
            )
            return
        points = line_points(conn, int(check["line_id"]))
        target = int(check["connection_id"])
        if not any(p.get("connection_id") == target for p in points):
            conn.execute(
                "UPDATE line_checks SET status = 'failed', summary = ?, finished_at = ? WHERE id = ?",
                ("The customer was removed from the line before the check finished.", stamp, check["id"]),
            )
            return
        plan = json.loads(check["plan_json"] or "{}").get("checks") or []
        planned = {int(p["connection_id"]) for p in plan}
        states: dict[int, dict] = {}
        for p in points:
            cid = p.get("connection_id")
            if not cid:
                continue
            fresh = cid in planned and (p.get("last_synced_at") or "") >= check["created_at"]
            states[cid] = {
                "checked": fresh,
                "state": (p.get("link_state") or "") if fresh else "",
                "since": parse_datetime(p.get("link_since")) if fresh else None,
            }
        result = analyse(points, states, target)
        line = get_line(conn, int(check["line_id"]))
        summary = f"Line check ({line['name'] if line else 'line'}): {result['summary']}"
        conn.execute(
            "UPDATE line_checks SET status = 'done', verdict = ?, confidence = ?, summary = ?, "
            "result_json = ?, finished_at = ? WHERE id = ?",
            (result["verdict"], result["confidence"], summary, json.dumps(result), stamp, check["id"]),
        )
        if complaint_id:
            conn.execute(
                "UPDATE complaints SET last_note = ?, updated_at = ? WHERE id = ?",
                (summary, stamp, complaint_id),
            )
        log_activity(
            conn, "line_check_done", summary[:300], actor="Line check",
            connection_id=target,
            meta_json=json.dumps({"line_check_id": int(check["id"]), "verdict": result["verdict"]}),
        )
        note = summary
    if note and complaint_id:
        from .whatsapp_notify import notify_complaint

        notify_complaint("note", complaint_id=complaint_id, actor="Line check", note=note)
