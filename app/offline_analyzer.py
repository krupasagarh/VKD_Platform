"""Offline AI analyzer — which Railtel customers are offline, since when, and why.

A scan fetches the Railtel online list (one page for the whole network), then
status-checks every paid-up line missing from it, because only the per-line check
reports the minute a line went down. The report then compares those times:

* several customers dropping within a few minutes of each other share a fault —
  a cable break (on a mapped Cable line it is placed between two customers), or
  a power cut when the group is large or spread over different lines;
* one customer dropping alone is at their own house — switched off when it is
  at night, long-running or a habit in earlier online lists, otherwise most
  likely a power cut at home or an unplugged ONT.

These are rules, not a trained model; every prediction says why it was made.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime

from . import line_check
from .db import log_activity, transaction
from .money import now_iso, parse_date, parse_datetime, today

log = logging.getLogger("vk_platform.offline_analyzer")

CLUSTER_GAP_MINUTES = 5
WIDE_OUTAGE_MIN = 8          # this many dropping together is wider than one cable
GROUP_MIN = 3                # this many (incl. the customer) is a shared fault
CHUNK_SIZE = 10              # status checks per portal job, so renewals can run in between
MAX_STATUS_CHECKS = 60       # per scan; a short online list must not queue hours of portal work
NIGHT_FROM_HOUR, NIGHT_TO_HOUR = 21, 7
LONG_OFF_HOURS = 24
NOT_IN_USE_HOURS = 72
HABIT_MIN_LISTS = 5
HABIT_RATIO = 0.3
HISTORY_LISTS = 60

VERDICTS = {
    "line": {"label": "Potential line issue", "tone": "bad", "rank": 0},
    "power": {"label": "Area power cut likely", "tone": "warn", "rank": 1},
    "house_power": {"label": "Power cut at home / ONT unplugged", "tone": "info", "rank": 2},
    "unknown": {"label": "Offline time not known yet", "tone": "muted", "rank": 3},
    "ont_off": {"label": "Customer switched off ONT", "tone": "muted", "rank": 4},
}


# --------------------------------------------------------------------------- #
# Scans
# --------------------------------------------------------------------------- #

def latest_scan(conn: sqlite3.Connection) -> dict | None:
    row = conn.execute(
        "SELECT s.*, j.status AS online_job_status, j.error AS online_job_error "
        "FROM offline_scans s LEFT JOIN upstream_jobs j ON j.id = s.online_job_id "
        "ORDER BY s.id DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    scan = dict(row)
    scan["batch_ids"] = json.loads(scan.get("batch_job_ids") or "[]")
    if scan["status"] == "online" and scan["online_job_status"] in ("failed", "cancelled"):
        scan["status"] = "failed"
        scan["error"] = scan["online_job_error"] or "The Railtel online list could not be fetched."
    scan["running"] = scan["status"] in ("online", "checking")
    if scan["status"] == "checking" and scan["batch_ids"]:
        marks = ",".join("?" * len(scan["batch_ids"]))
        done = conn.execute(
            f"SELECT COUNT(*) FROM upstream_jobs WHERE id IN ({marks}) "
            "AND status IN ('done', 'failed', 'cancelled')",
            scan["batch_ids"],
        ).fetchone()[0]
        scan["chunks_done"], scan["chunks_total"] = int(done), len(scan["batch_ids"])
    return scan


def start_scan(conn: sqlite3.Connection, *, actor: str | None) -> tuple[int | None, str]:
    """Queue the online-list fetch. The status checks follow when it finishes."""
    from .upstream.jobs import enqueue_provider_job

    current = latest_scan(conn)
    if current and current["running"]:
        return None, "A scan is already running."
    job_id = enqueue_provider_job(conn, provider="railtel", action="online", requested_by=actor)
    cur = conn.execute(
        "INSERT INTO offline_scans(status, online_job_id, requested_by, created_at) "
        "VALUES('online', ?, ?, ?)",
        (job_id, actor, now_iso()),
    )
    return int(cur.lastrowid), ""


def _offline_connection_ids(conn: sqlite3.Connection, snapshot_id: int) -> tuple[list[int], int]:
    """Paid-up lines missing from the list, most recently seen online first, capped.

    Returns (ids to check, how many are offline in total)."""
    from .repo import CONNECTION_EFFECTIVE_EXPIRY_SQL

    rows = conn.execute(
        "SELECT cn.id, " + f"({CONNECTION_EFFECTIVE_EXPIRY_SQL}) AS effective_expiry, "
        "  (SELECT MAX(r.snapshot_id) FROM railtel_online_rows r "
        "    WHERE lower(r.username) = lower(cn.upstream_id)) AS last_seen_snapshot "
        "FROM connections cn LEFT JOIN packages p ON p.id = cn.package_id "
        "WHERE cn.provider = 'railtel' AND cn.status = 'active' "
        "AND trim(COALESCE(cn.upstream_id, '')) != '' "
        "AND lower(cn.upstream_id) NOT IN ("
        "  SELECT lower(username) FROM railtel_online_rows WHERE snapshot_id = ?) "
        "ORDER BY last_seen_snapshot DESC, cn.id",
        (snapshot_id,),
    ).fetchall()
    ids = [int(r["id"]) for r in rows if _not_expired(r["effective_expiry"])]
    return ids[:MAX_STATUS_CHECKS], len(ids)


def _not_expired(value) -> bool:
    exp = parse_date(value or "")
    return exp is None or exp >= today()


def on_job_finished(job_id: int) -> None:
    """Advance any scan waiting on this job. Called by the worker after every
    online-list and status-batch job, whether it succeeded or not."""
    from .repo import latest_railtel_online
    from .upstream.jobs import PRIORITY_SWEEP, enqueue_status_batch

    with transaction() as conn:
        job = conn.execute("SELECT id, action, status FROM upstream_jobs WHERE id = ?",
                           (job_id,)).fetchone()
        if job is None:
            return
        stamp = now_iso()
        if job["action"] == "online":
            for scan in conn.execute(
                "SELECT * FROM offline_scans WHERE online_job_id = ? AND status = 'online'", (job_id,)
            ).fetchall():
                if job["status"] in ("queued", "running"):
                    continue  # retrying
                if job["status"] != "done":
                    conn.execute(
                        "UPDATE offline_scans SET status = 'failed', error = ?, finished_at = ? WHERE id = ?",
                        ("The Railtel online list could not be fetched.", stamp, scan["id"]),
                    )
                    continue
                snap = latest_railtel_online(conn)
                if snap is None or int(snap["partial"] or 0):
                    conn.execute(
                        "UPDATE offline_scans SET status = 'failed', error = ?, finished_at = ? WHERE id = ?",
                        ("Railtel returned only part of the online list — scan again.", stamp, scan["id"]),
                    )
                    continue
                ids, total = _offline_connection_ids(conn, int(snap["id"]))
                batch_ids = []
                for i in range(0, len(ids), CHUNK_SIZE):
                    bid = enqueue_status_batch(
                        conn, provider="railtel", connection_ids=ids[i:i + CHUNK_SIZE],
                        requested_by=f"offline-scan-{scan['id']}", priority=PRIORITY_SWEEP,
                        allow_parallel=True,
                    )
                    if bid:
                        batch_ids.append(bid)
                conn.execute(
                    "UPDATE offline_scans SET status = ?, batch_job_ids = ?, offline_count = ?, "
                    "finished_at = ? WHERE id = ?",
                    ("checking" if batch_ids else "done", json.dumps(batch_ids), total,
                     None if batch_ids else stamp, scan["id"]),
                )
                log_activity(
                    conn, "offline_scan",
                    f"Offline scan #{scan['id']}: {total} paid-up Railtel line(s) offline — "
                    f"checking when {len(ids)} of them went down",
                    actor=scan["requested_by"],
                )
            return

        if job["status"] in ("queued", "running"):
            return
        for scan in conn.execute(
            "SELECT * FROM offline_scans WHERE status = 'checking'"
        ).fetchall():
            batch_ids = json.loads(scan["batch_job_ids"] or "[]")
            if job_id not in batch_ids:
                continue
            marks = ",".join("?" * len(batch_ids))
            open_left = conn.execute(
                f"SELECT COUNT(*) FROM upstream_jobs WHERE id IN ({marks}) "
                "AND status NOT IN ('done', 'failed', 'cancelled')",
                batch_ids,
            ).fetchone()[0]
            if not open_left:
                conn.execute(
                    "UPDATE offline_scans SET status = 'done', finished_at = ? WHERE id = ?",
                    (stamp, scan["id"]),
                )


# --------------------------------------------------------------------------- #
# Report
# --------------------------------------------------------------------------- #

def _ago(dt: datetime | None, now: datetime) -> str:
    if dt is None:
        return ""
    mins = max(0, int((now - dt).total_seconds() // 60))
    if mins < 60:
        return f"{mins} min"
    hours, mins = divmod(mins, 60)
    if hours < 24:
        return f"{hours} h {mins} min" if mins else f"{hours} h"
    days, hours = divmod(hours, 24)
    return f"{days} day{'s' if days != 1 else ''}" + (f" {hours} h" if hours else "")


def _when(dt: datetime | None) -> str:
    return line_check._when(dt)


def _is_night(dt: datetime) -> bool:
    return dt.hour >= NIGHT_FROM_HOUR or dt.hour < NIGHT_TO_HOUR


def build_report(conn: sqlite3.Connection) -> dict:
    from .repo import CONNECTION_EFFECTIVE_EXPIRY_SQL, latest_railtel_online

    now = datetime.now()
    snap = latest_railtel_online(conn)
    report: dict = {"snapshot": dict(snap) if snap else None, "rows": [], "expired": [],
                    "back_online": [], "counts": {}, "now": now}
    if snap is None:
        return report
    snap_id = int(snap["id"])
    snap_at = parse_datetime(snap["fetched_at"])

    online: dict[str, datetime | None] = {
        (r["u"] or ""): parse_datetime(r["start_at"] or "")
        for r in conn.execute(
            "SELECT lower(username) AS u, start_at FROM railtel_online_rows WHERE snapshot_id = ?",
            (snap_id,),
        )
    }

    # Earlier online lists: when each login was last seen, and how often it was missing.
    history = conn.execute(
        "SELECT id, fetched_at FROM railtel_online_snapshots WHERE partial = 0 "
        "ORDER BY id DESC LIMIT ?", (HISTORY_LISTS,),
    ).fetchall()
    hist_ids = [int(h["id"]) for h in history]
    hist_at = {int(h["id"]): h["fetched_at"] for h in history}
    seen_in: dict[str, set[int]] = {}
    if hist_ids:
        marks = ",".join("?" * len(hist_ids))
        for r in conn.execute(
            f"SELECT DISTINCT snapshot_id, lower(username) AS u FROM railtel_online_rows "
            f"WHERE snapshot_id IN ({marks})", hist_ids,
        ):
            seen_in.setdefault(r["u"], set()).add(int(r["snapshot_id"]))

    rows = conn.execute(
        "SELECT cn.id AS connection_id, cn.upstream_id, cn.link_state, cn.link_since, "
        "       cn.last_synced_at, cn.created_at AS connection_created, "
        f"      ({CONNECTION_EFFECTIVE_EXPIRY_SQL}) AS effective_expiry, "
        "       c.id AS customer_id, c.code AS customer_code, c.name AS customer_name, "
        "       c.phone AS customer_phone, c.sub_area "
        "FROM connections cn JOIN customers c ON c.id = cn.customer_id "
        "LEFT JOIN packages p ON p.id = cn.package_id "
        "WHERE cn.provider = 'railtel' AND cn.status = 'active' "
        "AND trim(COALESCE(cn.upstream_id, '')) != '' "
        "ORDER BY c.name",
    ).fetchall()

    offline: list[dict] = []
    for r in rows:
        login = (r["upstream_id"] or "").lower()
        if login in online:
            continue
        item = dict(r)
        if not _not_expired(r["effective_expiry"]):
            report["expired"].append(item)
            continue
        synced = parse_datetime(r["last_synced_at"] or "")
        since = parse_datetime(r["link_since"] or "")
        if r["link_state"] == "online" and synced and snap_at and synced > snap_at:
            item["back_since"] = since
            report["back_online"].append(item)
            continue
        snaps = seen_in.get(login, set())
        last_seen_id = max(snaps) if snaps else None
        item["last_seen"] = parse_datetime(hist_at[last_seen_id]) if last_seen_id else None
        # A "down since" older than the last time we saw the line online is stale.
        if r["link_state"] == "offline" and since and not (item["last_seen"] and item["last_seen"] > since):
            item["off_since"] = since
        else:
            item["off_since"] = None
        item["checked_after_list"] = bool(synced and snap_at and synced > snap_at)
        created = parse_datetime(r["connection_created"] or "")
        eligible = [i for i in hist_ids if not created or parse_datetime(hist_at[i]) >= created]
        item["lists_total"] = len(eligible)
        item["lists_missing"] = len([i for i in eligible if i not in snaps])
        offline.append(item)

    # Cable line positions for the neighbour comparison.
    ids = [o["connection_id"] for o in offline]
    point_by_conn: dict[int, dict] = {}
    if ids:
        marks = ",".join("?" * len(ids))
        for p in conn.execute(
            f"SELECT lp.connection_id, lp.line_id, nl.name AS line_name FROM line_points lp "
            f"JOIN network_lines nl ON nl.id = lp.line_id WHERE lp.connection_id IN ({marks})", ids,
        ):
            point_by_conn[int(p["connection_id"])] = dict(p)
    line_cache: dict[int, list[dict]] = {}
    off_by_conn = {o["connection_id"]: o for o in offline}

    known = sorted((o for o in offline if o["off_since"]), key=lambda o: o["off_since"])
    # Lines behind one fault go down within a minute or two of each other; a longer gap
    # starts a new group, so two faults an hour apart are never merged.
    clusters: list[list[dict]] = []
    for o in known:
        if clusters and (o["off_since"] - clusters[-1][-1]["off_since"]).total_seconds() <= CLUSTER_GAP_MINUTES * 60:
            clusters[-1].append(o)
        else:
            clusters.append([o])
    cluster_of = {id(o): cl for cl in clusters for o in cl}
    # "Alone" only means something when most offline lines have a known down time.
    times_mostly_known = len(known) * 2 >= len(offline)
    for o in offline:
        o["times_mostly_known"] = times_mostly_known
        t = o["off_since"]
        group = [x for x in cluster_of.get(id(o), []) if x is not o]
        o["group"] = group
        o["point"] = point_by_conn.get(o["connection_id"])
        o.update(_decide(conn, o, group, online, off_by_conn, line_cache, now))
        o["off_for"] = _ago(t, now) if t else ""
        report["rows"].append(o)

    report["rows"].sort(key=lambda o: (
        VERDICTS[o["verdict"]]["rank"],
        -(o["off_since"].timestamp() if o["off_since"] else 0),
    ))
    counts = {k: 0 for k in VERDICTS}
    for o in report["rows"]:
        counts[o["verdict"]] += 1
    report["counts"] = counts
    report["snapshot_age"] = _ago(snap_at, now) if snap_at else ""
    report["snapshot_old"] = bool(snap_at and (now - snap_at).total_seconds() > 3 * 3600)
    return report


def _line_states(points: list[dict], online: dict, off_by_conn: dict) -> dict[int, dict]:
    states: dict[int, dict] = {}
    for p in points:
        cid = p.get("connection_id")
        if not cid:
            continue
        login = (p.get("upstream_id") or "").lower()
        if login in online:
            states[cid] = {"checked": True, "state": "online", "since": online[login]}
        elif cid in off_by_conn:
            states[cid] = {"checked": True, "state": "offline", "since": off_by_conn[cid]["off_since"]}
        else:
            states[cid] = {"checked": False, "state": "", "since": None}
    return states


def _decide(conn, o: dict, group: list[dict], online: dict, off_by_conn: dict,
            line_cache: dict, now: datetime) -> dict:
    name = o["customer_name"] or o["upstream_id"]
    t = o["off_since"]
    names = ", ".join(x["customer_name"] or x["upstream_id"] for x in group[:6])
    more = f" and {len(group) - 6} more" if len(group) > 6 else ""
    n = len(group) + 1

    if t is None:
        seen = o.get("last_seen")
        if seen and (now - seen).total_seconds() >= NOT_IN_USE_HOURS * 3600:
            return _v("ont_off", "low",
                      f"Not seen online since {_when(seen)}. Railtel did not say when it went down — "
                      "most likely switched off or not in use.")
        if not seen and o["lists_total"] >= HABIT_MIN_LISTS:
            return _v("ont_off", "low",
                      f"Missing from all {o['lists_total']} online lists so far — not in use.")
        why = ("Railtel did not report the time it went down." if o["checked_after_list"]
               else "Waiting for the status check — scan again if this stays.")
        return _v("unknown", "low", why + (f" Last seen online {_when(seen)}." if seen else ""))

    # Placed on a Cable line: walk the line exactly like the red-light check.
    point = o.get("point")
    if point:
        lid = int(point["line_id"])
        if lid not in line_cache:
            line_cache[lid] = line_check.line_points(conn, lid)
        points = line_cache[lid]
        result = line_check.analyse(points, _line_states(points, online, off_by_conn), o["connection_id"])
        verdict = result["verdict"]
        if verdict in ("break", "feeder"):
            return _v("line", result["confidence"], result["summary"], line=point["line_name"])
        if verdict == "power":
            return _v("power", result["confidence"], result["summary"], line=point["line_name"])
        if verdict == "house" and not group:
            return _house_side(o, name, t, now, neighbours_ok=True, line=point["line_name"])

    members = sorted([o, *group], key=lambda x: x["off_since"])
    start = members[0]["off_since"]
    span = int((members[-1]["off_since"] - start).total_seconds() // 60)
    between = f"between {_when(start)} and {members[-1]['off_since'].strftime('%I:%M %p').lstrip('0')}" \
        if span else f"at {_when(start)}"
    all_names = ", ".join(x["customer_name"] or x["upstream_id"] for x in members[:7])
    all_more = f" and {n - 7} more" if n > 7 else ""
    if n >= GROUP_MIN:
        lines = {x["point"]["line_id"] for x in members if x.get("point")}
        if n >= WIDE_OUTAGE_MIN or len(lines) >= 2:
            spread = (f" on {len(lines)} different Cable lines" if len(lines) >= 2 else "")
            return _v("power", "medium",
                      f"{n} customers went offline together {between}{spread}: {all_names}{all_more}. "
                      "That is wider than one cable — a power cut in the area or a main feeder / OLT "
                      "fault. Check power in the area first; recheck in 15 minutes.")
        return _v("line", "medium" if n >= 4 else "low",
                  f"{n} customers went offline together {between}: {all_names}{all_more}. "
                  "A shared cable or junction is likely cut. "
                  + ("" if o.get("point") else "Put them on a Cable line to see exactly where."))
    if n == 2:
        return _v("line", "low",
                  f"{name} and {names} went offline within {span or 1} min of each other "
                  f"({_when(start)}). Could be a shared drop cable or junction — or chance. "
                  "Call one of them first.")
    return _house_side(o, name, t, now, neighbours_ok=False, line=None)


def _house_side(o: dict, name: str, t: datetime, now: datetime, *, neighbours_ok: bool,
                line: str | None) -> dict:
    hours = (now - t).total_seconds() / 3600
    if neighbours_ok:
        alone = "Neighbours on the line are online"
    elif o["times_mostly_known"]:
        alone = "No one else went offline at that time"
    else:
        alone = "No other line is known to have dropped then (most offline times not checked yet)"
    habit = (o["lists_total"] >= HABIT_MIN_LISTS
             and o["lists_missing"] / max(1, o["lists_total"]) >= HABIT_RATIO)
    habit_note = (f" Offline in {o['lists_missing']} of {o['lists_total']} earlier online lists — "
                  "they often keep it off." if habit else "")
    if hours >= NOT_IN_USE_HOURS:
        return _v("ont_off", "high",
                  f"Offline for {_ago(t, now)} (since {_when(t)}). {alone}. "
                  "Not in use — switched off or customer away." + habit_note, line=line)
    if _is_night(t):
        return _v("ont_off", "high" if habit else "medium",
                  f"Went offline at {_when(t)} — night time, usually switched off for the night. "
                  f"{alone}." + habit_note, line=line)
    if habit or hours >= LONG_OFF_HOURS:
        return _v("ont_off", "medium",
                  f"Offline since {_when(t)} ({_ago(t, now)}). {alone}." + habit_note
                  + (" Off for over a day — likely switched off." if not habit else ""), line=line)
    return _v("house_power", "medium" if neighbours_ok else "low",
              f"Only {name} went offline, in the daytime ({_when(t)}, {_ago(t, now)} ago). {alone}, "
              "so the cable is fine — a power cut at the house or an unplugged / switched-off ONT. "
              "Call the customer: if the ONT shows a red light, raise a Red light complaint.",
              line=line)


def _v(verdict: str, confidence: str, reason: str, *, line: str | None = None) -> dict:
    meta = VERDICTS[verdict]
    return {"verdict": verdict, "verdict_label": meta["label"], "tone": meta["tone"],
            "confidence": confidence, "reason": reason, "line_name": line or ""}


def area_status_for(
    conn: sqlite3.Connection, connection_id: int, customer_id: int
) -> dict | None:
    """True when this down customer should be told it is an area outage.

    No neighbour names, no cable-line map. Uses (1) an open area complaint you
    already logged from /offline, or (2) a wide drop on the last Railtel online list.
    """
    from .repo import latest_railtel_online

    tagged = conn.execute(
        "SELECT cp.id, cp.assigned_to FROM complaint_customers cc "
        "JOIN complaints cp ON cp.id = cc.complaint_id "
        "WHERE cc.customer_id = ? AND cp.status != 'fixed' "
        "AND ("
        "  cp.category = 'internet_area_power' OR "
        "  (SELECT COUNT(*) FROM complaint_customers x WHERE x.complaint_id = cp.id) > 1"
        ") ORDER BY cp.id DESC LIMIT 1",
        (int(customer_id),),
    ).fetchone()
    if tagged:
        return {
            "complaint_id": int(tagged["id"]),
            "agent_name": (tagged["assigned_to"] or ""),
        }

    snap = latest_railtel_online(conn)
    if snap is None:
        return None
    login = conn.execute(
        "SELECT lower(trim(upstream_id)) AS u FROM connections WHERE id = ?",
        (int(connection_id),),
    ).fetchone()
    login = (login["u"] if login else "") or ""
    if not login:
        return None
    on_list = conn.execute(
        "SELECT 1 FROM railtel_online_rows WHERE snapshot_id = ? AND lower(username) = ? LIMIT 1",
        (int(snap["id"]), login),
    ).fetchone()
    if on_list:
        return None
    ids, total = _offline_connection_ids(conn, int(snap["id"]))
    if total < WIDE_OUTAGE_MIN:
        return None
    return {"complaint_id": None, "agent_name": ""}
