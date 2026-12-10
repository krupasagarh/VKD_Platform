"""Field-agent tracking: GPS pings, collections, and complaints attended."""
from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timedelta

from .money import now_iso, parse_datetime, today

DUTY_IDLE_HOURS = 3
_last_idle_sweep = 0.0

SOURCE_LABELS = {
    "ping": "GPS ping",
    "house": "House pin",
    "payment": "Collected payment",
    "renewal": "Portal renew",
    "complaint": "Complaint visit",
    "manual": "Shared location",
}

def needs_field_duty(agent: dict | None) -> bool:
    """Collectors must tap Field login before collecting / fixing. Admin is exempt."""
    if not agent or not agent.get("active"):
        return False
    return (agent.get("role") or "") != "admin"


def last_duty_activity_at(agent: dict | None, extra: str = "") -> str:
    if not agent:
        extra = (extra or "").strip()
        return extra
    stamps = [
        (agent.get("last_seen_at") or "").strip(),
        (agent.get("field_duty_at") or "").strip(),
        (extra or "").strip(),
    ]
    return max((stamp for stamp in stamps if stamp), default="")


def idle_seconds(stamp: str) -> float | None:
    parsed = parse_datetime((stamp or "").strip())
    if parsed is None:
        return None
    return (datetime.now() - parsed).total_seconds()


def format_idle_hours(seconds: float) -> str:
    hours = max(1, int(seconds // 3600))
    return "1 hour" if hours == 1 else f"{hours} hours"


def is_field_duty_on(agent: dict | None) -> bool:
    if not agent or not agent.get("field_duty_on"):
        return False
    started = (agent.get("field_duty_at") or "")[:10]
    if started != today().strftime("%Y-%m-%d"):
        return False
    secs = idle_seconds(last_duty_activity_at(agent))
    if secs is None:
        return False
    return secs < DUTY_IDLE_HOURS * 3600


def idle_sweep_due() -> bool:
    return time.monotonic() - _last_idle_sweep >= 60


def duty_needs_expire(agent: dict | None) -> bool:
    return bool(agent and agent.get("field_duty_on") and not is_field_duty_on(agent))


def expire_stale_duty(conn: sqlite3.Connection, agent: dict | None) -> dict | None:
    """Field login is for today only, and turns off after 3 hours idle."""
    if not agent or not agent.get("field_duty_on"):
        return agent
    if is_field_duty_on(agent):
        return agent
    try:
        conn.execute(
            "UPDATE agents SET field_duty_on = 0 WHERE id = ?",
            (int(agent["id"]),),
        )
    except sqlite3.OperationalError:
        return agent
    agent["field_duty_on"] = False
    from . import auth

    auth.invalidate_agent_cache(int(agent["id"]))
    return agent


def expire_idle_duties(conn: sqlite3.Connection) -> int:
    """Turn off Field login for every collector idle 3+ hours or left on from yesterday."""
    try:
        rows = conn.execute(
            "SELECT id, role, active, last_seen_at, field_duty_on, field_duty_at "
            "FROM agents WHERE active = 1 AND field_duty_on = 1"
        ).fetchall()
    except sqlite3.OperationalError:
        return 0
    turned_off = 0
    for row in rows:
        agent = {
            "id": int(row["id"]),
            "role": row["role"] or "",
            "active": bool(row["active"]),
            "last_seen_at": (row["last_seen_at"] or "").strip(),
            "field_duty_on": True,
            "field_duty_at": (row["field_duty_at"] or "").strip(),
        }
        expire_stale_duty(conn, agent)
        if not agent.get("field_duty_on"):
            turned_off += 1
    return turned_off


def maybe_expire_idle_duties(conn: sqlite3.Connection) -> None:
    """Sweep idle Field logins about once a minute on any signed-in request."""
    global _last_idle_sweep
    now = time.monotonic()
    if now - _last_idle_sweep < 60:
        return
    _last_idle_sweep = now
    expire_idle_duties(conn)


def set_field_duty(conn: sqlite3.Connection, agent_id: int, on: bool) -> str:
    stamp = now_iso()
    if on:
        conn.execute(
            "UPDATE agents SET field_duty_on = 1, field_duty_at = ?, last_seen_at = ? WHERE id = ?",
            (stamp, stamp, int(agent_id)),
        )
    else:
        conn.execute(
            "UPDATE agents SET field_duty_on = 0 WHERE id = ?",
            (int(agent_id),),
        )
    from . import auth

    auth.invalidate_agent_cache(int(agent_id))
    return stamp


def maps_dir(lat: float, lng: float) -> str:
    return f"https://www.google.com/maps/dir/?api=1&destination={lat},{lng}"


def maps_view(lat: float, lng: float) -> str:
    return f"https://www.google.com/maps?q={lat},{lng}"


def parse_coords(lat: str = "", lng: str = "") -> tuple[float, float] | None:
    try:
        if not (lat or "").strip() or not (lng or "").strip():
            return None
        pair = (float(lat.strip()), float(lng.strip()))
    except ValueError:
        return None
    if abs(pair[0]) > 90 or abs(pair[1]) > 180:
        return None
    return pair


def parse_accuracy(raw: str = "") -> float | None:
    try:
        if not (raw or "").strip():
            return None
        return float(raw.strip())
    except ValueError:
        return None


def backfill_agent_ids(conn: sqlite3.Connection) -> None:
    """Match older name-only rows to the agent who collected or fixed them."""
    try:
        conn.execute(
            "UPDATE payments SET collected_agent_id = ("
            "  SELECT a.id FROM agents a "
            "  WHERE lower(trim(a.name)) = lower(trim(payments.collected_by)) LIMIT 1"
            ") WHERE collected_agent_id IS NULL "
            "AND collected_by IS NOT NULL AND trim(collected_by) != ''"
        )
        conn.execute(
            "UPDATE complaints SET resolved_agent_id = ("
            "  SELECT a.id FROM agents a "
            "  WHERE lower(trim(a.name)) = lower(trim(complaints.resolved_by)) LIMIT 1"
            ") WHERE resolved_agent_id IS NULL "
            "AND resolved_by IS NOT NULL AND trim(resolved_by) != ''"
        )
    except sqlite3.OperationalError:
        pass


def record_location(
    conn: sqlite3.Connection,
    *,
    agent_id: int,
    lat: float,
    lng: float,
    accuracy: float | None = None,
    source: str = "ping",
    customer_id: int | None = None,
    stamp: str | None = None,
) -> int | None:
    """Store a point. Rapid GPS pings from the same phone are collapsed."""
    if not agent_id:
        return None
    when = stamp or now_iso()
    source = (source or "ping").strip().lower() or "ping"
    if source == "ping":
        last = conn.execute(
            "SELECT id, recorded_at, source FROM agent_locations "
            "WHERE agent_id = ? ORDER BY id DESC LIMIT 1",
            (agent_id,),
        ).fetchone()
        if (
            last
            and (last["source"] or "") == "ping"
            and _seconds_apart(last["recorded_at"], when) < 90
        ):
            conn.execute(
                "UPDATE agent_locations SET lat = ?, lng = ?, accuracy = ?, "
                "recorded_at = ? WHERE id = ?",
                (lat, lng, accuracy, when, last["id"]),
            )
            _touch_seen(conn, agent_id, when)
            return int(last["id"])
    cursor = conn.execute(
        "INSERT INTO agent_locations(agent_id, customer_id, lat, lng, accuracy, source, recorded_at) "
        "VALUES(?, ?, ?, ?, ?, ?, ?)",
        (agent_id, customer_id, lat, lng, accuracy, source, when),
    )
    if source not in ("ping", "house"):
        # The action was logged a moment before its GPS fix was saved; give it the exact point.
        since = (datetime.now() - timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M:%S")
        try:
            conn.execute(
                "UPDATE activity_log SET lat = ?, lng = ?, loc_accuracy = ?, loc_at = ? "
                "WHERE agent_id = ? AND at >= ? AND (customer_id = ? OR ? IS NULL)",
                (lat, lng, accuracy, when, agent_id, since, customer_id, customer_id),
            )
        except sqlite3.OperationalError:
            pass
    _touch_seen(conn, agent_id, when)
    return int(cursor.lastrowid)


def _touch_seen(conn: sqlite3.Connection, agent_id: int, stamp: str | None = None) -> None:
    try:
        conn.execute(
            "UPDATE agents SET last_seen_at = ? WHERE id = ?",
            (stamp or now_iso(), int(agent_id)),
        )
    except sqlite3.OperationalError:
        pass


def record_visit(
    conn: sqlite3.Connection,
    *,
    agent_id: int | None,
    customer_id: int | None,
    lat: float | None = None,
    lng: float | None = None,
    accuracy: float | None = None,
    source: str = "payment",
) -> int | None:
    """Store the agent's live GPS for a collection, renew, or complaint visit.

    Do not fall back to the customer's house pin — that pin is often saved from
    the office and would show every agent at the admin's location.
    """
    if not agent_id or lat is None or lng is None:
        return None
    return record_location(
        conn,
        agent_id=agent_id,
        lat=lat,
        lng=lng,
        accuracy=accuracy,
        source=source,
        customer_id=customer_id,
    )


def can_see_roster(agent: dict | None) -> bool:
    if not agent or not agent.get("active"):
        return False
    if agent.get("role") == "admin":
        return True
    perms = agent.get("permissions") or []
    return any(key in perms for key in ("agents", "payments", "complaints", "customers_view"))


def can_see_agent(viewer: dict | None, target_id: int) -> bool:
    if not can_see_roster(viewer):
        return False
    if viewer.get("role") == "admin" or "agents" in (viewer.get("permissions") or []):
        return True
    return int(viewer.get("id") or 0) == int(target_id)


def sees_everyone(viewer: dict | None) -> bool:
    if not viewer:
        return False
    return viewer.get("role") == "admin" or "agents" in (viewer.get("permissions") or [])


def _seconds_apart(earlier: str, later: str) -> float:
    try:
        a = datetime.fromisoformat((earlier or "")[:19])
        b = datetime.fromisoformat((later or "")[:19])
    except ValueError:
        return 9999
    return abs((b - a).total_seconds())


def _day_bounds(day: str) -> tuple[str, str]:
    return f"{day} 00:00:00", f"{day} 23:59:59"


def office_summary(
    conn: sqlite3.Connection,
    day: str | None = None,
    *,
    only_agent_id: int | None = None,
) -> dict:
    rows = agent_summaries(conn, day=day, only_agent_id=only_agent_id)
    return {
        "day": day or today().strftime("%Y-%m-%d"),
        "agents": len(rows),
        "seen": sum(1 for row in rows if row["seen_today"]),
        "collected_paise": sum(int(row["collected_paise"]) for row in rows),
        "payments": sum(int(row["payment_count"]) for row in rows),
        "complaints_open": sum(int(row["complaints_open"]) for row in rows),
        "complaints_fixed": sum(int(row["complaints_fixed"]) for row in rows),
    }


def agent_summaries(
    conn: sqlite3.Connection,
    *,
    day: str | None = None,
    only_agent_id: int | None = None,
) -> list[dict]:
    day = day or today().strftime("%Y-%m-%d")
    start, end = _day_bounds(day)
    month_start = f"{day[:7]}-01 00:00:00"
    try:
        agents = conn.execute(
            "SELECT id, name, username, role, active, last_login_at, last_seen_at, "
            "field_duty_on, field_duty_at FROM agents "
            "WHERE active = 1 "
            + ("AND id = ? " if only_agent_id else "")
            + "ORDER BY CASE role WHEN 'collector' THEN 0 ELSE 1 END, name COLLATE NOCASE",
            (only_agent_id,) if only_agent_id else (),
        ).fetchall()
    except sqlite3.OperationalError:
        agents = conn.execute(
            "SELECT id, name, username, role, active FROM agents "
            "WHERE active = 1 "
            + ("AND id = ? " if only_agent_id else "")
            + "ORDER BY CASE role WHEN 'collector' THEN 0 ELSE 1 END, name COLLATE NOCASE",
            (only_agent_id,) if only_agent_id else (),
        ).fetchall()

    out: list[dict] = []
    for agent in agents:
        aid = int(agent["id"])
        last = conn.execute(
            "SELECT * FROM agent_locations WHERE agent_id = ? "
            "AND COALESCE(source, '') != 'house' "
            "AND recorded_at >= ? AND recorded_at <= ? "
            "ORDER BY recorded_at DESC, id DESC LIMIT 1",
            (aid, start, end),
        ).fetchone()
        pay = conn.execute(
            "SELECT COALESCE(SUM(amount_paise), 0) AS paise, COUNT(*) AS n FROM payments "
            "WHERE collected_agent_id = ? "
            "AND lower(COALESCE(mode, '')) != 'adjustment' "
            "AND paid_at >= ? AND paid_at <= ?",
            (aid, start, end),
        ).fetchone()
        month = conn.execute(
            "SELECT COALESCE(SUM(amount_paise), 0) AS paise, COUNT(*) AS n FROM payments "
            "WHERE collected_agent_id = ? "
            "AND lower(COALESCE(mode, '')) != 'adjustment' "
            "AND paid_at >= ? AND paid_at <= ?",
            (aid, month_start, end),
        ).fetchone()
        open_n = conn.execute(
            "SELECT COUNT(*) AS n FROM complaints "
            "WHERE assigned_agent_id = ? AND status != 'fixed'",
            (aid,),
        ).fetchone()["n"]
        fixed_n = conn.execute(
            "SELECT COUNT(*) AS n FROM complaints "
            "WHERE status = 'fixed' AND resolved_at >= ? AND resolved_at <= ? "
            "AND (resolved_agent_id = ? OR ("
            "  resolved_agent_id IS NULL AND lower(trim(resolved_by)) = lower(trim(?))"
            "))",
            (start, end, aid, agent["name"]),
        ).fetchone()["n"]
        from . import repo

        followup = repo.agent_followup_stats(conn, aid)
        last_at = last["recorded_at"] if last else ""
        last_login_at = ""
        last_seen_at = ""
        duty_on = False
        duty_at = ""
        try:
            last_login_at = (agent["last_login_at"] or "").strip()
            last_seen_at = (agent["last_seen_at"] or "").strip()
            duty_at = (agent["field_duty_at"] or "").strip()
            if day == today().strftime("%Y-%m-%d"):
                duty_on = is_field_duty_on(
                    {
                        "field_duty_on": bool(agent["field_duty_on"]),
                        "field_duty_at": duty_at,
                        "last_seen_at": last_seen_at,
                    }
                )
            else:
                duty_on = bool(agent["field_duty_on"]) and duty_at[:10] == day
        except (KeyError, IndexError):
            pass
        gps_live = bool(
            last_at
            and _is_recent(last_at, minutes=12)
            and (agent["role"] or "") != "admin"
        )
        in_app = gps_live or (duty_on and _is_recent(last_seen_at, minutes=12))
        last_activity_at = last_duty_activity_at(
            {"last_seen_at": last_seen_at, "field_duty_at": duty_at},
            last_at,
        )
        idle = False
        idle_hours = 0
        idle_label = ""
        if (
            (agent["role"] or "") != "admin"
            and day == today().strftime("%Y-%m-%d")
            and duty_at[:10] == day
        ):
            secs = idle_seconds(last_activity_at)
            if secs is not None and secs >= DUTY_IDLE_HOURS * 3600:
                idle = True
                idle_hours = int(secs // 3600)
                idle_label = format_idle_hours(secs)
        item = {
            "id": aid,
            "name": agent["name"],
            "username": agent["username"],
            "role": agent["role"],
            "lat": last["lat"] if last else None,
            "lng": last["lng"] if last else None,
            "accuracy": last["accuracy"] if last else None,
            "last_at": last_at,
            "last_source": last["source"] if last else "",
            "gps_live": gps_live,
            "maps_dir": maps_dir(last["lat"], last["lng"]) if last else "",
            "maps_view": maps_view(last["lat"], last["lng"]) if last else "",
            "last_login_at": last_login_at,
            "last_seen_at": last_seen_at,
            "last_activity_at": last_activity_at,
            "field_duty_on": duty_on,
            "field_duty_at": duty_at,
            "idle": idle,
            "idle_hours": idle_hours,
            "idle_label": idle_label,
            "in_app": in_app,
            "seen_today": bool(
                (last_at and last_at[:10] == day)
                or (last_seen_at and last_seen_at[:10] == day)
                or (last_login_at and last_login_at[:10] == day)
            ),
            "collected_paise": int(pay["paise"] or 0),
            "payment_count": int(pay["n"] or 0),
            "month_paise": int(month["paise"] or 0),
            "month_count": int(month["n"] or 0),
            "complaints_open": int(open_n or 0),
            "complaints_fixed": int(fixed_n or 0),
            "followup_count": int(followup["count"] or 0),
            "followup_due_paise": int(followup["due_paise"] or 0),
        }
        out.append(item)

    out.sort(
        key=lambda row: (
            0 if (row["seen_today"] or row["payment_count"] or row["complaints_fixed"] or row["complaints_open"]) else 1,
            0 if row["role"] == "collector" else 1,
            row["name"].lower(),
        )
    )
    return out


def agent_day(
    conn: sqlite3.Connection,
    agent_id: int,
    *,
    day: str | None = None,
    trail_limit: int = 40,
) -> dict | None:
    rows = agent_summaries(conn, day=day, only_agent_id=agent_id)
    if not rows:
        return None
    day = day or today().strftime("%Y-%m-%d")
    start, end = _day_bounds(day)
    summary = rows[0]
    payments = conn.execute(
        "SELECT p.*, c.name AS customer_name, c.code AS customer_code, "
        "c.lat AS customer_lat, c.lng AS customer_lng "
        "FROM payments p JOIN customers c ON c.id = p.customer_id "
        "WHERE p.collected_agent_id = ? "
        "AND lower(COALESCE(p.mode, '')) != 'adjustment' "
        "AND p.paid_at >= ? AND p.paid_at <= ? "
        "ORDER BY p.paid_at DESC, p.id DESC",
        (agent_id, start, end),
    ).fetchall()
    complaints = conn.execute(
        "SELECT cp.*, c.name AS customer_name, c.code AS customer_code, c.phone AS customer_phone "
        "FROM complaints cp JOIN customers c ON c.id = cp.customer_id "
        "WHERE (cp.assigned_agent_id = ? AND cp.status != 'fixed') "
        "OR (cp.status = 'fixed' AND cp.resolved_at >= ? AND cp.resolved_at <= ? "
        "    AND (cp.resolved_agent_id = ? OR ("
        "      cp.resolved_agent_id IS NULL AND lower(trim(cp.resolved_by)) = lower(trim(?))"
        "    ))) "
        "ORDER BY CASE cp.status WHEN 'fixed' THEN 1 ELSE 0 END, cp.id DESC",
        (agent_id, start, end, agent_id, summary["name"]),
    ).fetchall()
    trail = conn.execute(
        "SELECT loc.*, c.name AS customer_name "
        "FROM agent_locations loc "
        "LEFT JOIN customers c ON c.id = loc.customer_id "
        "WHERE loc.agent_id = ? ORDER BY loc.recorded_at DESC, loc.id DESC LIMIT ?",
        (agent_id, trail_limit),
    ).fetchall()
    trail_out = []
    for row in trail:
        item = dict(row)
        item["maps_dir"] = maps_dir(row["lat"], row["lng"])
        item["source_label"] = SOURCE_LABELS.get(row["source"], row["source"])
        trail_out.append(item)
    day_locs = conn.execute(
        "SELECT customer_id, lat, lng, source, recorded_at FROM agent_locations "
        "WHERE agent_id = ? AND recorded_at >= ? AND recorded_at <= ? "
        "AND source IN ('payment', 'renewal', 'complaint') "
        "ORDER BY recorded_at DESC, id DESC",
        (agent_id, start, end),
    ).fetchall()
    return {
        "agent": summary,
        "day": day,
        "payments": _attach_visit_coords(payments, day_locs, "paid_at"),
        "complaints": _attach_visit_coords(
            complaints, day_locs, "resolved_at", fallback_key="updated_at"
        ),
        "trail": trail_out,
    }


def gps_is_fresh(stamp: str, hours: float = 24) -> bool:
    return _is_recent(stamp, minutes=int(hours * 60))


def _attach_visit_coords(
    rows,
    locations,
    when_key: str,
    *,
    fallback_key: str = "",
) -> list[dict]:
    out: list[dict] = []
    for row in rows:
        item = dict(row)
        when = (item.get(when_key) or item.get(fallback_key) or "").strip()
        cid = int(item.get("customer_id") or 0)
        best = None
        best_gap = 99999.0
        for loc in locations:
            if int(loc["customer_id"] or 0) != cid:
                continue
            gap = _seconds_apart(loc["recorded_at"], when)
            if gap < best_gap:
                best_gap = gap
                best = loc
        if best is not None and best_gap <= 180:
            item["visit_lat"] = best["lat"]
            item["visit_lng"] = best["lng"]
            item["visit_maps"] = maps_view(best["lat"], best["lng"])
            item["visit_source"] = best["source"]
        else:
            item["visit_lat"] = None
            item["visit_lng"] = None
            item["visit_maps"] = ""
            item["visit_source"] = ""
        out.append(item)
    return out


def _is_recent(stamp: str, minutes: int = 12) -> bool:
    parsed = parse_datetime((stamp or "").strip())
    if parsed is None:
        return False
    return datetime.now() - parsed <= timedelta(minutes=minutes)


def stale_cutoff_hours(hours: int = 12) -> str:
    return (datetime.now() - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
