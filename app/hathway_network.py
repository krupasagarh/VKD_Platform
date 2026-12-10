"""Hathway fibre network: Office -> paths -> nodes -> taps -> customers.

The network is kept the way the team draws it in Excel, one branch per row, a blank
cell meaning "same as the row above":

    Office | Path-1 | Node-1 | Node-2 |
           | Path-1 |        | Node-3 | Node-4
           | Path-2 | Node-1 | Node-2 |

Node names repeat across paths, so a node is known by its path and its name. Every
node points at the node before it (its parent; the first node of a path points at the
office). Customers hang off a tap on a node.
"""
from __future__ import annotations

import csv
import io
import re
import sqlite3

from .money import now_iso, parse_date, today

OFFICE_NAME = "Office"
_ARROW = re.compile(r"\s*(?:-+>|=+>|→|➝|⟶|>)\s*")


# --------------------------------------------------------------------------- #
# Nodes
# --------------------------------------------------------------------------- #

def ensure_office(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT id FROM hw_nodes WHERE kind = 'office' ORDER BY id LIMIT 1").fetchone()
    if row:
        return int(row["id"])
    stamp = now_iso()
    return int(conn.execute(
        "INSERT INTO hw_nodes(name, kind, created_at, updated_at) VALUES(?, 'office', ?, ?)",
        (OFFICE_NAME, stamp, stamp),
    ).lastrowid)


def get_node(conn: sqlite3.Connection, node_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM hw_nodes WHERE id = ?", (node_id,)).fetchone()


def find_node(conn: sqlite3.Connection, name: str, path: str = "") -> tuple[sqlite3.Row | None, str]:
    """A node by path + name, or by name alone when only one path has it.

    "Path-2/Node-1" also works as a single string."""
    name, path = (name or "").strip(), (path or "").strip()
    if not path and "/" in name:
        path, name = (x.strip() for x in name.split("/", 1))
    if not name:
        return None, "No node name."
    if name.lower() == OFFICE_NAME.lower() and not path:
        return get_node(conn, ensure_office(conn)), ""
    if path:
        row = conn.execute(
            "SELECT * FROM hw_nodes WHERE kind = 'node' AND path_name = ? COLLATE NOCASE "
            "AND name = ? COLLATE NOCASE", (path, name),
        ).fetchone()
        return row, "" if row else f"No node “{name}” on {path}."
    rows = conn.execute(
        "SELECT * FROM hw_nodes WHERE kind = 'node' AND name = ? COLLATE NOCASE", (name,)
    ).fetchall()
    if len(rows) == 1:
        return rows[0], ""
    if not rows:
        return None, f"No node “{name}”."
    paths = ", ".join(r["path_name"] for r in rows[:5])
    return None, f"“{name}” is on more than one path ({paths}) — say which path."


def _create_node(conn: sqlite3.Connection, *, path: str, name: str, parent_id: int,
                 actor: str | None) -> int:
    stamp = now_iso()
    return int(conn.execute(
        "INSERT INTO hw_nodes(name, kind, parent_id, path_name, created_by, created_at, updated_at) "
        "VALUES(?, 'node', ?, ?, ?, ?, ?)",
        (name, parent_id, path, actor, stamp, stamp),
    ).lastrowid)


def _place_chain(conn: sqlite3.Connection, path: str, chain: list[str], *, start_id: int,
                 actor: str | None, where: str, created: list[str], kept: list[str],
                 errors: list[str]) -> None:
    """Make sure path/chain[0] -> chain[1] -> ... exists, hanging off start_id."""
    parent_id = start_id
    for name in chain:
        existing, _ = find_node(conn, name, path)
        if existing is not None:
            if existing["parent_id"] != parent_id:
                errors.append(
                    f"{where}: {path} › {existing['name']} is already fed from another node — kept as it is."
                )
            kept.append(f"{path} › {existing['name']}")
            parent_id = int(existing["id"])
            continue
        parent_id = _create_node(conn, path=path, name=name, parent_id=parent_id, actor=actor)
        created.append(f"{path} › {name}")


def parse_paths(text: str) -> tuple[list[dict], list[str]]:
    """Read "Start -> Path name: A -> B -> C" lines. The start defaults to the office."""
    paths: list[dict] = []
    errors: list[str] = []
    for n, raw in enumerate((text or "").splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        if ":" not in line:
            errors.append(f"Line {n}: write it as “Office → Path 1: Node-1 → Node-2”.")
            continue
        head, tail = line.split(":", 1)
        head_parts = [p for p in _ARROW.split(head.strip()) if p.strip()]
        if not head_parts:
            errors.append(f"Line {n}: give the path a name before the colon.")
            continue
        path_name = head_parts[-1].strip()
        start = head_parts[-2].strip() if len(head_parts) >= 2 else OFFICE_NAME
        nodes = [p.strip() for p in _ARROW.split(tail.strip()) if p.strip()]
        if not nodes:
            errors.append(f"Line {n}: no nodes after “{path_name}:”.")
            continue
        paths.append({"line": n, "start": start, "path": path_name, "nodes": nodes})
    return paths, errors


def apply_paths(conn: sqlite3.Connection, text: str, *, actor: str | None) -> dict:
    """Typed paths. A start other than the office continues that path from that node."""
    ensure_office(conn)
    paths, errors = parse_paths(text)
    created: list[str] = []
    kept: list[str] = []
    for p in paths:
        start, err = find_node(conn, p["start"], p["path"])
        if start is None:
            start, err = find_node(conn, p["start"])
        if start is None:
            errors.append(f"Line {p['line']}: {err}")
            continue
        _place_chain(conn, p["path"], p["nodes"], start_id=int(start["id"]), actor=actor,
                     where=f"Line {p['line']}", created=created, kept=kept, errors=errors)
    return {"created": created, "kept": kept, "errors": errors}


# --------------------------------------------------------------------------- #
# Excel grid
# --------------------------------------------------------------------------- #

def read_sheet(filename: str, data: bytes) -> list[list[str]]:
    if (filename or "").lower().endswith((".xlsx", ".xlsm")):
        from openpyxl import load_workbook

        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        ws = wb.worksheets[0]
        out = []
        for row in ws.iter_rows(values_only=True):
            cells = []
            for v in row:
                if v is None:
                    cells.append("")
                elif isinstance(v, float) and v.is_integer():
                    cells.append(str(int(v)))
                else:
                    cells.append(str(v).strip())
            out.append(cells)
        return out
    text = data.decode("utf-8-sig", errors="replace")
    return [[c.strip() for c in row] for row in csv.reader(io.StringIO(text))]


def parse_grid(rows: list[list[str]]) -> tuple[list[dict], list[str]]:
    """Rows of [Office,] Path, Node, Node, ... -> one chain per row, blanks filled from above."""
    rows = [r for r in rows if any((c or "").strip() for c in r)]
    has_office_col = any((r[0] if r else "").strip().lower() == OFFICE_NAME.lower() for r in rows)
    off = 1 if has_office_col else 0
    chains: list[dict] = []
    errors: list[str] = []
    last_path = ""
    carry: list[str] = []
    for n, raw in enumerate(rows, start=1):
        cells = [(c or "").strip() for c in raw] + [""]
        path = cells[off] if len(cells) > off else ""
        if path.lower() in ("path", "path name") and n == 1:
            continue
        path = path or last_path
        if not path:
            errors.append(f"Row {n}: no path name.")
            continue
        if path != last_path:
            carry = []
        last_path = path
        nodes = cells[off + 1:]
        while nodes and not nodes[-1]:
            nodes.pop()
        if not nodes:
            continue
        first = next(i for i, c in enumerate(nodes) if c)
        if first > len(carry):
            errors.append(f"Row {n}: blank node cells with nothing above them on {path}.")
            continue
        chain = carry[:first]
        gap = False
        for c in nodes[first:]:
            if not c:
                gap = True
                break
            chain.append(c)
        if gap:
            errors.append(f"Row {n}: a blank cell between nodes on {path} — fill it or remove the gap.")
            continue
        carry = chain
        chains.append({"row": n, "path": path, "chain": chain})
    return chains, errors


def apply_grid(conn: sqlite3.Connection, rows: list[list[str]], *, actor: str | None) -> dict:
    office_id = ensure_office(conn)
    chains, errors = parse_grid(rows)
    created: list[str] = []
    kept: list[str] = []
    for c in chains:
        _place_chain(conn, c["path"], c["chain"], start_id=office_id, actor=actor,
                     where=f"Row {c['row']}", created=created, kept=kept, errors=errors)
    return {"created": created, "kept": sorted(set(kept)), "errors": errors, "rows": len(chains)}


def export_grid(conn: sqlite3.Connection) -> list[list[str]]:
    """The network as rows in the same layout the team uploads."""
    nodes = _all_nodes(conn)
    office = next((n for n in nodes.values() if n["kind"] == "office"), None)
    out: list[list[str]] = []
    if office is None:
        return out
    tops = sorted(office["children"], key=lambda n: (n["path_name"].lower(), n["id"]))
    for top in tops:
        path = top["path_name"]
        leaves: list[list[str]] = []

        def walk(n: dict, chain: list[str]) -> None:
            chain = chain + [n["name"]]
            kids = sorted(n["children"], key=lambda c: c["id"])
            if not kids:
                leaves.append(chain)
            for k in kids:
                walk(k, chain)

        walk(top, [])
        prev: list[str] = []
        for chain in leaves:
            same = 0
            while same < min(len(prev), len(chain)) and prev[same] == chain[same]:
                same += 1
            same = min(same, len(chain) - 1)
            out.append([OFFICE_NAME if not out else "", path] + [""] * same + chain[same:])
            prev = chain
    return out


def grid_xlsx(rows: list[list[str]]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    ws = wb.active
    ws.title = "Network"
    for r in rows or [[OFFICE_NAME, "Path-1", "Node-1", "Node-2"]]:
        ws.append(r)
    for row in ws.iter_rows(min_col=1, max_col=1):
        for cell in row:
            if cell.value:
                cell.font = Font(bold=True)
    for col in ws.columns:
        ws.column_dimensions[col[0].column_letter].width = 14
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# --------------------------------------------------------------------------- #
# Editing a node
# --------------------------------------------------------------------------- #

def update_node(conn: sqlite3.Connection, node_id: int, *, name: str, path_name: str,
                parent_id: int | None, landmark: str, notes: str) -> str:
    node = get_node(conn, node_id)
    if node is None:
        return "Node not found."
    name = name.strip()
    if not name:
        return "The node needs a name."
    if node["kind"] == "office":
        parent_id, path_name = None, ""
    else:
        path_name = path_name.strip()
        if not path_name:
            return "The node needs a path."
        clash, _ = find_node(conn, name, path_name)
        if clash is not None and int(clash["id"]) != node_id:
            return f"{path_name} already has a node called “{clash['name']}”."
        if not parent_id or get_node(conn, parent_id) is None:
            return "Pick where this node is fed from."
        if parent_id == node_id or parent_id in downstream_ids(conn, node_id):
            return "A node cannot be fed from itself or from a node after it."
    conn.execute(
        "UPDATE hw_nodes SET name = ?, path_name = ?, parent_id = ?, landmark = ?, notes = ?, "
        "updated_at = ? WHERE id = ?",
        (name, path_name, parent_id, landmark.strip(), notes.strip(), now_iso(), node_id),
    )
    return ""


def delete_node(conn: sqlite3.Connection, node_id: int) -> str:
    node = get_node(conn, node_id)
    if node is None:
        return "Node not found."
    if node["kind"] == "office":
        return "The office cannot be deleted."
    if conn.execute("SELECT 1 FROM hw_nodes WHERE parent_id = ? LIMIT 1", (node_id,)).fetchone():
        return "Move or delete the nodes after it first."
    conn.execute("DELETE FROM hw_connections WHERE node_id = ?", (node_id,))
    conn.execute("DELETE FROM hw_taps WHERE node_id = ?", (node_id,))
    conn.execute("DELETE FROM hw_nodes WHERE id = ?", (node_id,))
    return ""


def save_location(conn: sqlite3.Connection, table: str, row_id: int, lat: float, lng: float) -> None:
    assert table in ("hw_nodes", "hw_taps")
    conn.execute(f"UPDATE {table} SET lat = ?, lng = ?, updated_at = ? WHERE id = ?",
                 (lat, lng, now_iso(), row_id))


# --------------------------------------------------------------------------- #
# Tree
# --------------------------------------------------------------------------- #

def _all_nodes(conn: sqlite3.Connection) -> dict[int, dict]:
    from .repo import CONNECTION_EFFECTIVE_EXPIRY_SQL

    nodes = {int(r["id"]): {**dict(r), "children": [], "direct": 0, "active": 0, "taps": 0}
             for r in conn.execute("SELECT * FROM hw_nodes ORDER BY id")}
    for r in conn.execute(
        "SELECT hc.node_id, cn.status, " + f"({CONNECTION_EFFECTIVE_EXPIRY_SQL}) AS effective_expiry "
        "FROM hw_connections hc JOIN connections cn ON cn.id = hc.connection_id "
        "LEFT JOIN packages p ON p.id = cn.package_id"
    ):
        n = nodes.get(int(r["node_id"]))
        if n is None:
            continue
        n["direct"] += 1
        if _status(r["status"], r["effective_expiry"]) == "active":
            n["active"] += 1
    for r in conn.execute("SELECT node_id, COUNT(*) AS c FROM hw_taps GROUP BY node_id"):
        if int(r["node_id"]) in nodes:
            nodes[int(r["node_id"])]["taps"] = int(r["c"])
    for n in nodes.values():
        if n["parent_id"] and int(n["parent_id"]) in nodes:
            nodes[int(n["parent_id"])]["children"].append(n)

    def total(n: dict) -> tuple[int, int]:
        t, a = n["direct"], n["active"]
        for c in n["children"]:
            ct, ca = total(c)
            t, a = t + ct, a + ca
        n["total"], n["total_active"] = t, a
        return t, a

    for n in nodes.values():
        if n["kind"] == "office" or not n["parent_id"]:
            total(n)
    return nodes


def _paths_from(start: dict) -> list[dict]:
    """Chains leaving `start`, one per first node; side branches hang off the chain."""
    out = []
    for first in sorted(start["children"], key=lambda n: (n["path_name"].lower(), n["id"])):
        chain = [first]
        while True:
            nxt = next((c for c in sorted(chain[-1]["children"], key=lambda c: c["id"])
                        if c["path_name"] == first["path_name"]), None)
            if nxt is None:
                break
            chain.append(nxt)
        branches = []
        for node in chain:
            for sub in _paths_from({"children": [c for c in node["children"] if c not in chain]}):
                branches.append({**sub, "from": node})
        out.append({"name": first["path_name"] or first["name"], "nodes": chain, "branches": branches})
    return out


def tree(conn: sqlite3.Connection) -> dict:
    ensure_office(conn)
    nodes = _all_nodes(conn)
    office = next(n for n in nodes.values() if n["kind"] == "office")
    orphans = [n for n in nodes.values() if n["kind"] != "office" and not n["parent_id"]]
    hathway_active = conn.execute(
        "SELECT COUNT(*) FROM connections WHERE provider = 'hathway' AND status = 'active'"
    ).fetchone()[0]
    return {"office": office, "paths": _paths_from(office), "nodes": nodes, "orphans": orphans,
            "node_count": len(nodes) - 1,
            "placed": sum(n["direct"] for n in nodes.values()),
            "hathway_active": int(hathway_active)}


def chain_to(conn: sqlite3.Connection, node_id: int) -> list[sqlite3.Row]:
    out, seen = [], set()
    row = get_node(conn, node_id)
    while row is not None and int(row["id"]) not in seen:
        seen.add(int(row["id"]))
        out.append(row)
        row = get_node(conn, int(row["parent_id"])) if row["parent_id"] else None
    return out[::-1]


def downstream_ids(conn: sqlite3.Connection, node_id: int) -> set[int]:
    out: set[int] = set()
    todo = [node_id]
    while todo:
        cur = todo.pop()
        for r in conn.execute("SELECT id FROM hw_nodes WHERE parent_id = ?", (cur,)):
            if int(r["id"]) not in out:
                out.add(int(r["id"]))
                todo.append(int(r["id"]))
    return out


def node_choices(conn: sqlite3.Connection) -> list[dict]:
    """Every node with its route from the office, for pickers: "Node-1 › Node-3"."""
    nodes = {int(r["id"]): dict(r) for r in conn.execute("SELECT * FROM hw_nodes")}
    out = []
    for n in nodes.values():
        if n["kind"] == "office":
            continue
        names, cur, seen = [], n, set()
        while cur and cur["kind"] != "office" and cur["id"] not in seen:
            seen.add(cur["id"])
            names.append(cur["name"])
            cur = nodes.get(int(cur["parent_id"])) if cur["parent_id"] else None
        out.append({"id": n["id"], "path": n["path_name"], "label": " › ".join(reversed(names))})
    out.sort(key=lambda c: (c["path"].lower(), c["label"].lower()))
    return out


# --------------------------------------------------------------------------- #
# Taps and customers
# --------------------------------------------------------------------------- #

def _status(status: str | None, effective_expiry: str | None) -> str:
    if (status or "") != "active":
        return status or "inactive"
    exp = parse_date(effective_expiry or "")
    return "expired" if exp is not None and exp < today() else "active"


def add_taps(conn: sqlite3.Connection, node_id: int, names: str) -> tuple[list[str], list[str]]:
    added, skipped = [], []
    for name in [n.strip() for n in re.split(r"[,\n]", names or "") if n.strip()]:
        if tap_by_name(conn, node_id, name):
            skipped.append(name)
            continue
        tap_by_name(conn, node_id, name, create=True)
        added.append(name)
    return added, skipped


def tap_by_name(conn: sqlite3.Connection, node_id: int, name: str, *, create: bool = False) -> int | None:
    name = (name or "").strip()
    if not name:
        return None
    row = conn.execute("SELECT id FROM hw_taps WHERE node_id = ? AND name = ? COLLATE NOCASE",
                       (node_id, name)).fetchone()
    if row:
        return int(row["id"])
    if not create:
        return None
    stamp = now_iso()
    return int(conn.execute(
        "INSERT INTO hw_taps(node_id, name, created_at, updated_at) VALUES(?, ?, ?, ?)",
        (node_id, name, stamp, stamp),
    ).lastrowid)


def delete_tap(conn: sqlite3.Connection, tap_id: int) -> int | None:
    row = conn.execute("SELECT node_id FROM hw_taps WHERE id = ?", (tap_id,)).fetchone()
    if row is None:
        return None
    conn.execute("UPDATE hw_connections SET tap_id = NULL WHERE tap_id = ?", (tap_id,))
    conn.execute("DELETE FROM hw_taps WHERE id = ?", (tap_id,))
    return int(row["node_id"])


def find_hathway_connection(conn: sqlite3.Connection, text: str) -> tuple[sqlite3.Row | None, str]:
    """STB / account number, VC card number, or phone — Hathway connections only."""
    q = (text or "").strip()
    if not q:
        return None, "Type the STB, VC number or phone."
    base = ("SELECT cn.id, cn.upstream_id, cn.card_number, c.name FROM connections cn "
            "JOIN customers c ON c.id = cn.customer_id "
            "WHERE cn.provider = 'hathway' AND cn.status != 'terminated' AND ")
    rows = conn.execute(base + "(lower(cn.upstream_id) = lower(?) OR lower(COALESCE(cn.card_number, '')) = lower(?))",
                        (q, q)).fetchall()
    if not rows:
        digits = "".join(ch for ch in q if ch.isdigit())
        if len(digits) >= 10 and len(digits) == len(re.sub(r"[\s+\-()]", "", q)):
            rows = conn.execute(base + "(c.phone LIKE ? OR c.alt_phone LIKE ?)",
                                (f"%{digits[-10:]}", f"%{digits[-10:]}")).fetchall()
    if not rows:
        return None, f"No Hathway connection found for “{q}”."
    if len(rows) > 1:
        names = ", ".join(f"{r['name']} ({r['upstream_id']})" for r in rows[:4])
        return None, f"“{q}” matches more than one STB — type the STB number: {names}"
    return rows[0], ""


def assign(conn: sqlite3.Connection, connection_id: int, node_id: int, tap_id: int | None,
           *, actor: str | None) -> str:
    """Place a connection on a node/tap. Returns where it was before ('' if new)."""
    prev = placements(conn, [connection_id]).get(connection_id)
    conn.execute(
        "INSERT INTO hw_connections(connection_id, node_id, tap_id, assigned_by, assigned_at) "
        "VALUES(?, ?, ?, ?, ?) ON CONFLICT(connection_id) DO UPDATE SET "
        "node_id = excluded.node_id, tap_id = excluded.tap_id, "
        "assigned_by = excluded.assigned_by, assigned_at = excluded.assigned_at",
        (connection_id, node_id, tap_id, actor, now_iso()),
    )
    return prev["label"] if prev else ""


def assign_many(conn: sqlite3.Connection, node_id: int, tap_id: int | None, text: str,
                *, actor: str | None) -> dict:
    placed, moved, errors = [], [], []
    for line in [x.strip() for x in re.split(r"[\n,]", text or "") if x.strip()]:
        row, err = find_hathway_connection(conn, line)
        if row is None:
            errors.append(err)
            continue
        before = assign(conn, int(row["id"]), node_id, tap_id, actor=actor)
        placed.append(row["name"])
        if before:
            moved.append(f"{row['name']} (was on {before})")
    return {"placed": placed, "moved": moved, "errors": errors}


def import_customers(conn: sqlite3.Connection, rows: list[list[str]], *, actor: str | None) -> dict:
    """Columns STB (or VC / phone), Path, Node, Tap — or STB, Node, Tap when node names are unique."""
    placed, errors, new_taps = 0, [], 0
    for n, row in enumerate(rows, start=1):
        cells = [(c or "").strip() for c in row] + ["", "", "", ""]
        if not any(cells):
            continue
        if n == 1 and cells[0].lower() in ("stb", "stb number", "customer", "vc"):
            continue
        filled = len([c for c in row if (c or "").strip()])
        if filled >= 4 or (filled == 3 and find_node(conn, cells[2], cells[1])[0] is not None):
            who, path, node_name, tap_name = cells[0], cells[1], cells[2], cells[3]
        else:
            who, path, node_name, tap_name = cells[0], "", cells[1], cells[2]
        node, err = find_node(conn, node_name, path)
        if node is None or node["kind"] == "office":
            errors.append(f"Row {n}: {err or 'pick a node, not the office'}")
            continue
        conn_row, err = find_hathway_connection(conn, who)
        if conn_row is None:
            errors.append(f"Row {n}: {err}")
            continue
        existed = tap_by_name(conn, int(node["id"]), tap_name) if tap_name else None
        tap_id = existed or tap_by_name(conn, int(node["id"]), tap_name, create=True)
        if tap_name and not existed:
            new_taps += 1
        assign(conn, int(conn_row["id"]), int(node["id"]), tap_id, actor=actor)
        placed += 1
    return {"placed": placed, "new_taps": new_taps, "errors": errors}


def unassign(conn: sqlite3.Connection, connection_id: int) -> int | None:
    row = conn.execute("SELECT node_id FROM hw_connections WHERE connection_id = ?",
                       (connection_id,)).fetchone()
    conn.execute("DELETE FROM hw_connections WHERE connection_id = ?", (connection_id,))
    return int(row["node_id"]) if row else None


def placements(conn: sqlite3.Connection, connection_ids: list[int]) -> dict[int, dict]:
    """Where each connection sits: {"node_id", "tap", "label": "Path-2 › Node-1 › Node-3 · Tap T2"}."""
    if not connection_ids:
        return {}
    marks = ",".join("?" * len(connection_ids))
    rows = conn.execute(
        "SELECT hc.connection_id, hc.node_id, hc.assigned_by, hc.assigned_at, t.name AS tap "
        f"FROM hw_connections hc LEFT JOIN hw_taps t ON t.id = hc.tap_id WHERE hc.connection_id IN ({marks})",
        connection_ids,
    ).fetchall()
    out = {}
    for r in rows:
        chain = [c for c in chain_to(conn, int(r["node_id"])) if c["kind"] != "office"]
        path = chain[0]["path_name"] if chain else ""
        label = " › ".join([path] + [c["name"] for c in chain]) + (f" · Tap {r['tap']}" if r["tap"] else "")
        out[int(r["connection_id"])] = {"node_id": int(r["node_id"]), "tap": r["tap"] or "", "label": label,
                                        "by": r["assigned_by"] or "", "at": r["assigned_at"] or ""}
    return out


def tag(conn: sqlite3.Connection, connection_id: int, node_id: int, tap_name: str,
        *, actor: str | None) -> tuple[str, str]:
    """Field tagging from the customer page. Returns (error, new placement label)."""
    node = get_node(conn, node_id)
    if node is None or node["kind"] == "office":
        return "Pick the node the customer is connected to.", ""
    row = conn.execute("SELECT provider FROM connections WHERE id = ?", (connection_id,)).fetchone()
    if row is None or row["provider"] != "hathway":
        return "Only Hathway connections go on the Hathway network.", ""
    tap_id = tap_by_name(conn, node_id, tap_name, create=True) if (tap_name or "").strip() else None
    assign(conn, connection_id, node_id, tap_id, actor=actor)
    return "", placements(conn, [connection_id])[connection_id]["label"]


def node_panel(conn: sqlite3.Connection, node_id: int) -> dict | None:
    from .repo import CONNECTION_EFFECTIVE_EXPIRY_SQL

    node = get_node(conn, node_id)
    if node is None:
        return None
    taps = [dict(t) for t in conn.execute(
        "SELECT * FROM hw_taps WHERE node_id = ? ORDER BY name COLLATE NOCASE", (node_id,))]
    rows = conn.execute(
        "SELECT hc.tap_id, hc.assigned_by, cn.id AS connection_id, cn.upstream_id, cn.card_number, cn.status, "
        f"      ({CONNECTION_EFFECTIVE_EXPIRY_SQL}) AS effective_expiry, "
        "       c.id AS customer_id, c.name AS customer_name, c.phone AS customer_phone, "
        "       (SELECT MAX(cp.id) FROM complaints cp WHERE cp.customer_id = c.id "
        "          AND cp.status != 'fixed') AS open_complaint_id "
        "FROM hw_connections hc JOIN connections cn ON cn.id = hc.connection_id "
        "JOIN customers c ON c.id = cn.customer_id LEFT JOIN packages p ON p.id = cn.package_id "
        "WHERE hc.node_id = ? ORDER BY c.name COLLATE NOCASE",
        (node_id,),
    ).fetchall()
    by_tap: dict[int | None, list[dict]] = {}
    counts = {"total": 0, "active": 0, "expired": 0, "other": 0, "complaints": 0}
    for r in rows:
        item = dict(r)
        item["state"] = _status(r["status"], r["effective_expiry"])
        by_tap.setdefault(r["tap_id"], []).append(item)
        counts["total"] += 1
        counts[item["state"] if item["state"] in ("active", "expired") else "other"] += 1
        counts["complaints"] += 1 if r["open_complaint_id"] else 0
    for t in taps:
        t["customers"] = by_tap.get(t["id"], [])
    downstream = downstream_ids(conn, node_id)
    below = 0
    if downstream:
        marks = ",".join("?" * len(downstream))
        below = conn.execute(f"SELECT COUNT(*) FROM hw_connections WHERE node_id IN ({marks})",
                             list(downstream)).fetchone()[0]
    return {"node": dict(node), "chain": chain_to(conn, node_id), "taps": taps,
            "no_tap": by_tap.get(None, []), "counts": counts,
            "downstream_nodes": len(downstream), "downstream_customers": int(below)}
