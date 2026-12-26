"""Admin ToDo tracker — tasks, groups, comments, customer tags, files."""
from __future__ import annotations

import re
import shutil
import sqlite3
import uuid
from pathlib import Path

from .config import settings
from .money import fmt_date_display, now_iso, parse_date, today

PRIORITIES = ("urgent", "high", "normal", "low")
PRIORITY_LABELS = {
    "urgent": "Urgent",
    "high": "High",
    "normal": "Normal",
    "low": "Low",
}
DEFAULT_GROUPS = ("Inbox", "Follow-up", "Waiting")
_STOP = {
    "call", "for", "the", "a", "an", "to", "and", "or", "with", "from", "about",
    "again", "need", "check", "checked", "tomorrow", "today", "balance", "payment",
    "pay", "renew", "renewal", "msg", "message", "whatsapp", "wa", "visit", "follow",
    "up", "please", "sir", "madam", "customer", "customers", "phone", "number",
    "amount", "due", "pending", "after", "before", "next", "week", "this", "that",
    "is", "was", "will", "be", "been", "on", "in", "at", "by", "of", "if", "then",
    "else", "not", "no", "yes", "ok", "okay", "done", "later", "now", "still",
    "also", "only", "just", "any", "all", "new", "old", "todo", "task", "do",
    "did", "has", "have", "had", "his", "her", "him", "she", "he", "they", "their",
    "our", "we", "you", "your", "me", "my", "it", "its",
}
_TOKEN_RE = re.compile(r"[A-Za-z\u0C80-\u0CFF]{3,}")


def _priority(value: str | None) -> str:
    key = (value or "").strip().lower()
    return key if key in PRIORITIES else "normal"


def _eta(value: str | None) -> str:
    day = parse_date((value or "").strip())
    return day.isoformat() if day else ""


def ensure_groups(conn: sqlite3.Connection) -> None:
    row = conn.execute("SELECT COUNT(*) AS n FROM todo_groups").fetchone()
    if int(row["n"] or 0) > 0:
        _orphan_to_inbox(conn)
        return
    stamp = now_iso()
    for i, name in enumerate(DEFAULT_GROUPS):
        conn.execute(
            "INSERT INTO todo_groups(name, sort_order, created_at) VALUES(?,?,?)",
            (name, i, stamp),
        )


def _inbox_id(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT id FROM todo_groups ORDER BY sort_order, id LIMIT 1"
    ).fetchone()
    if row:
        return int(row["id"])
    ensure_groups(conn)
    row = conn.execute(
        "SELECT id FROM todo_groups ORDER BY sort_order, id LIMIT 1"
    ).fetchone()
    return int(row["id"])


def _orphan_to_inbox(conn: sqlite3.Connection) -> None:
    inbox = _inbox_id(conn)
    conn.execute(
        "UPDATE todos SET group_id = ? WHERE group_id IS NULL",
        (inbox,),
    )


def list_groups(conn: sqlite3.Connection) -> list[dict]:
    ensure_groups(conn)
    return [dict(r) for r in conn.execute(
        "SELECT * FROM todo_groups ORDER BY sort_order, id"
    )]


def _next_group_order(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(sort_order), -1) AS n FROM todo_groups"
    ).fetchone()
    return int(row["n"]) + 1


def _next_todo_order(conn: sqlite3.Connection, group_id: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(sort_order), -1) AS n FROM todos "
        "WHERE group_id = ? AND status = 'open'",
        (int(group_id),),
    ).fetchone()
    return int(row["n"]) + 1


def add_group(conn: sqlite3.Connection, name: str) -> int:
    name = (name or "").strip()
    if not name:
        raise ValueError("Enter a group name.")
    cur = conn.execute(
        "INSERT INTO todo_groups(name, sort_order, created_at) VALUES(?,?,?)",
        (name, _next_group_order(conn), now_iso()),
    )
    return int(cur.lastrowid)


def rename_group(conn: sqlite3.Connection, group_id: int, name: str) -> None:
    name = (name or "").strip()
    if not name:
        raise ValueError("Enter a group name.")
    conn.execute(
        "UPDATE todo_groups SET name = ? WHERE id = ?",
        (name, int(group_id)),
    )


def delete_group(conn: sqlite3.Connection, group_id: int) -> None:
    inbox = _inbox_id(conn)
    if int(group_id) == inbox and conn.execute(
        "SELECT COUNT(*) AS n FROM todo_groups"
    ).fetchone()["n"] <= 1:
        raise ValueError("Keep at least one group.")
    dest = inbox if int(group_id) != inbox else conn.execute(
        "SELECT id FROM todo_groups WHERE id != ? ORDER BY sort_order, id LIMIT 1",
        (int(group_id),),
    ).fetchone()["id"]
    conn.execute(
        "UPDATE todos SET group_id = ? WHERE group_id = ?",
        (int(dest), int(group_id)),
    )
    conn.execute("DELETE FROM todo_groups WHERE id = ?", (int(group_id),))


def _tag_customers(conn: sqlite3.Connection, todo_id: int, customer_ids: list[int]) -> None:
    for cid in customer_ids:
        cid = int(cid or 0)
        if cid <= 0:
            continue
        exists = conn.execute(
            "SELECT id FROM customers WHERE id = ?", (cid,)
        ).fetchone()
        if exists:
            conn.execute(
                "INSERT OR IGNORE INTO todo_customers(todo_id, customer_id) VALUES(?,?)",
                (int(todo_id), cid),
            )


def add_todo(
    conn: sqlite3.Connection,
    *,
    title: str,
    group_id: int | None = None,
    priority: str = "normal",
    eta_date: str = "",
    customer_ids: list[int] | None = None,
    created_by: str = "",
) -> int:
    title = (title or "").strip()
    if not title:
        raise ValueError("Enter the task.")
    ensure_groups(conn)
    gid = int(group_id or 0) or _inbox_id(conn)
    if conn.execute("SELECT id FROM todo_groups WHERE id = ?", (gid,)).fetchone() is None:
        gid = _inbox_id(conn)
    stamp = now_iso()
    cur = conn.execute(
        "INSERT INTO todos(group_id, title, priority, eta_date, sort_order, status, "
        "created_at, updated_at, created_by) VALUES(?,?,?,?,?,'open',?,?,?)",
        (
            gid,
            title,
            _priority(priority),
            _eta(eta_date),
            _next_todo_order(conn, gid),
            stamp,
            stamp,
            (created_by or "").strip(),
        ),
    )
    todo_id = int(cur.lastrowid)
    _tag_customers(conn, todo_id, customer_ids or [])
    return todo_id


def get_todo(conn: sqlite3.Connection, todo_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM todos WHERE id = ?", (int(todo_id),)).fetchone()
    return dict(row) if row else None


def update_todo(
    conn: sqlite3.Connection,
    todo_id: int,
    *,
    title: str | None = None,
    priority: str | None = None,
    eta_date: str | None = None,
    group_id: int | None = None,
) -> None:
    row = get_todo(conn, todo_id)
    if row is None:
        raise ValueError("Task not found.")
    fields = ["updated_at = ?"]
    params: list = [now_iso()]
    if title is not None:
        text = title.strip()
        if not text:
            raise ValueError("Enter the task.")
        fields.append("title = ?")
        params.append(text)
    if priority is not None:
        fields.append("priority = ?")
        params.append(_priority(priority))
    if eta_date is not None:
        fields.append("eta_date = ?")
        params.append(_eta(eta_date))
    if group_id is not None:
        gid = int(group_id)
        if conn.execute("SELECT id FROM todo_groups WHERE id = ?", (gid,)).fetchone():
            fields.append("group_id = ?")
            params.append(gid)
            fields.append("sort_order = ?")
            params.append(_next_todo_order(conn, gid))
    params.append(int(todo_id))
    conn.execute(
        f"UPDATE todos SET {', '.join(fields)} WHERE id = ?",
        params,
    )


def set_done(conn: sqlite3.Connection, todo_id: int, done: bool) -> None:
    stamp = now_iso()
    conn.execute(
        "UPDATE todos SET status = ?, done_at = ?, updated_at = ? WHERE id = ?",
        ("done" if done else "open", stamp if done else "", stamp, int(todo_id)),
    )


def files_root() -> Path:
    path = settings.db_path.parent / "todo_files"
    path.mkdir(parents=True, exist_ok=True)
    return path


def todo_file_dir(todo_id: int) -> Path:
    path = files_root() / str(int(todo_id))
    path.mkdir(parents=True, exist_ok=True)
    return path


def delete_todo(conn: sqlite3.Connection, todo_id: int) -> None:
    conn.execute("DELETE FROM todos WHERE id = ?", (int(todo_id),))
    folder = files_root() / str(int(todo_id))
    if folder.exists():
        shutil.rmtree(folder, ignore_errors=True)


def add_comment(
    conn: sqlite3.Connection, todo_id: int, body: str, created_by: str = ""
) -> None:
    text = (body or "").strip()
    if not text:
        raise ValueError("Write a comment.")
    if get_todo(conn, todo_id) is None:
        raise ValueError("Task not found.")
    conn.execute(
        "INSERT INTO todo_comments(todo_id, body, created_at, created_by) VALUES(?,?,?,?)",
        (int(todo_id), text, now_iso(), (created_by or "").strip()),
    )
    conn.execute(
        "UPDATE todos SET updated_at = ? WHERE id = ?",
        (now_iso(), int(todo_id)),
    )


def delete_comment(conn: sqlite3.Connection, comment_id: int) -> None:
    conn.execute("DELETE FROM todo_comments WHERE id = ?", (int(comment_id),))


def add_customer(conn: sqlite3.Connection, todo_id: int, customer_id: int) -> None:
    if get_todo(conn, todo_id) is None:
        raise ValueError("Task not found.")
    _tag_customers(conn, todo_id, [int(customer_id)])
    conn.execute(
        "UPDATE todos SET updated_at = ? WHERE id = ?",
        (now_iso(), int(todo_id)),
    )


def remove_customer(conn: sqlite3.Connection, todo_id: int, customer_id: int) -> None:
    conn.execute(
        "DELETE FROM todo_customers WHERE todo_id = ? AND customer_id = ?",
        (int(todo_id), int(customer_id)),
    )


def reorder(conn: sqlite3.Connection, group_id: int, todo_ids: list[int]) -> None:
    gid = int(group_id)
    if conn.execute("SELECT id FROM todo_groups WHERE id = ?", (gid,)).fetchone() is None:
        raise ValueError("Group not found.")
    seen: list[int] = []
    for raw in todo_ids:
        tid = int(raw or 0)
        if tid and tid not in seen:
            seen.append(tid)
    for i, tid in enumerate(seen):
        conn.execute(
            "UPDATE todos SET group_id = ?, sort_order = ?, updated_at = ? "
            "WHERE id = ? AND status = 'open'",
            (gid, i, now_iso(), tid),
        )


def move_todo(
    conn: sqlite3.Connection,
    todo_id: int,
    *,
    group_id: int | None = None,
    direction: str = "",
) -> None:
    row = get_todo(conn, todo_id)
    if row is None:
        raise ValueError("Task not found.")
    gid = int(group_id or row["group_id"] or _inbox_id(conn))
    if group_id and gid != int(row["group_id"] or 0):
        conn.execute(
            "UPDATE todos SET group_id = ?, sort_order = ?, updated_at = ? WHERE id = ?",
            (gid, _next_todo_order(conn, gid), now_iso(), int(todo_id)),
        )
        return
    siblings = [
        int(r["id"])
        for r in conn.execute(
            "SELECT id FROM todos WHERE group_id = ? AND status = 'open' "
            "ORDER BY sort_order, id",
            (gid,),
        )
    ]
    if int(todo_id) not in siblings:
        return
    i = siblings.index(int(todo_id))
    if direction == "up" and i > 0:
        siblings[i - 1], siblings[i] = siblings[i], siblings[i - 1]
    elif direction == "down" and i < len(siblings) - 1:
        siblings[i + 1], siblings[i] = siblings[i], siblings[i + 1]
    reorder(conn, gid, siblings)


def board(conn: sqlite3.Connection, *, view: str = "open") -> dict:
    ensure_groups(conn)
    view = (view or "open").strip().lower()
    if view not in {"open", "done", "all"}:
        view = "open"
    groups = list_groups(conn)
    where = "1=1"
    if view == "open":
        where = "t.status = 'open'"
    elif view == "done":
        where = "t.status = 'done'"
    rows = conn.execute(
        f"SELECT t.* FROM todos t WHERE {where} "
        "ORDER BY t.group_id, t.sort_order, t.id"
    ).fetchall()
    comments_by: dict[int, list[dict]] = {}
    for c in conn.execute(
        "SELECT * FROM todo_comments ORDER BY id"
    ):
        comments_by.setdefault(int(c["todo_id"]), []).append(dict(c))
    files_by: dict[int, list[dict]] = {}
    for f in conn.execute(
        "SELECT * FROM todo_files ORDER BY id"
    ):
        files_by.setdefault(int(f["todo_id"]), []).append(_file_view(dict(f)))
    tags_by: dict[int, list[dict]] = {}
    for t in conn.execute(
        "SELECT tc.todo_id, c.id, c.name, c.phone, c.sub_area "
        "FROM todo_customers tc JOIN customers c ON c.id = tc.customer_id "
        "ORDER BY c.name COLLATE NOCASE"
    ):
        tags_by.setdefault(int(t["todo_id"]), []).append(
            {
                "id": int(t["id"]),
                "name": t["name"] or "Customer",
                "phone": t["phone"] or "",
                "area": t["sub_area"] or "",
            }
        )
    today_s = today().isoformat()
    items: dict[int, list[dict]] = {int(g["id"]): [] for g in groups}
    done_items: list[dict] = []
    open_n = int(conn.execute("SELECT COUNT(*) AS n FROM todos WHERE status = 'open'").fetchone()["n"])
    done_n = int(conn.execute("SELECT COUNT(*) AS n FROM todos WHERE status = 'done'").fetchone()["n"])
    for row in rows:
        item = dict(row)
        tid = int(item["id"])
        item["comments"] = comments_by.get(tid, [])
        item["customers"] = tags_by.get(tid, [])
        item["files"] = files_by.get(tid, [])
        item["eta_label"] = ""
        item["overdue"] = False
        if item.get("eta_date"):
            item["eta_label"] = fmt_date_display(item["eta_date"])
            item["overdue"] = item["status"] == "open" and item["eta_date"] < today_s
        item["share_text"] = share_task_text(item)
        if item["status"] == "open":
            gid = int(item["group_id"] or 0)
            items.setdefault(gid, []).append(item)
        else:
            done_items.append(item)
    return {
        "view": view,
        "groups": groups,
        "by_group": items,
        "done_items": done_items,
        "open_n": open_n,
        "done_n": done_n,
        "today": today_s,
        "share_text": share_board_text(
            {
                "view": view,
                "groups": groups,
                "by_group": items,
                "done_items": done_items,
                "open_n": open_n,
                "done_n": done_n,
                "today": today_s,
            }
        ),
    }


def search_customers(conn: sqlite3.Connection, query: str, *, agent_scope: str = "", hide_owner: bool = False) -> list[dict]:
    from . import repo

    text = (query or "").strip()
    if len(text) < 2:
        return []
    result = repo.search_customers(
        conn,
        query=text,
        page=1,
        page_size=8,
        agent_scope=agent_scope,
        hide_owner=hide_owner,
    )
    out = []
    for row in result.get("rows") or []:
        out.append(
            {
                "id": int(row["id"]),
                "name": row["name"] or "Customer",
                "phone": row["phone"] or "",
                "area": row["sub_area"] or "",
                "outstanding_paise": int(row["outstanding_paise"] or 0),
            }
        )
    return out


def name_tokens(text: str) -> list[str]:
    found: list[str] = []
    for tok in _TOKEN_RE.findall(text or ""):
        key = tok.lower()
        if key in _STOP or key in found:
            continue
        found.append(key)
    return found


def match_customers_in_text(
    conn: sqlite3.Connection,
    text: str,
    *,
    agent_scope: str = "",
    hide_owner: bool = False,
) -> dict | None:
    """If a typed word looks like a VK customer name, return that word and matches."""
    for token in name_tokens(text):
        hits = search_customers(
            conn, token, agent_scope=agent_scope, hide_owner=hide_owner
        )
        # Keep people whose name actually contains the token.
        hits = [
            h for h in hits
            if token in (h["name"] or "").lower()
        ]
        if hits:
            return {"token": token, "customers": hits}
    return None


def open_count(conn: sqlite3.Connection) -> int:
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM todos WHERE status = 'open'"
        ).fetchone()
        return int(row["n"] or 0)
    except sqlite3.OperationalError:
        return 0


MAX_FILE_BYTES = 15 * 1024 * 1024
BLOCKED_EXTS = {
    ".exe", ".bat", ".cmd", ".com", ".msi", ".scr", ".ps1", ".vbs", ".js",
    ".dll", ".sys", ".apk",
}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".heic"}
SHARE_MAX = 3200


def _safe_ext(name: str) -> str:
    ext = Path(name or "").suffix.lower()
    if not ext or len(ext) > 12 or not re.fullmatch(r"\.[a-z0-9]+", ext):
        return ""
    return ext


def _file_view(row: dict) -> dict:
    name = row.get("original_name") or "file"
    ext = _safe_ext(name)
    ctype = (row.get("content_type") or "").lower()
    is_image = ctype.startswith("image/") or ext in IMAGE_EXTS
    size = int(row.get("size_bytes") or 0)
    if size >= 1024 * 1024:
        size_label = f"{size / (1024 * 1024):.1f} MB"
    elif size >= 1024:
        size_label = f"{max(1, round(size / 1024))} KB"
    else:
        size_label = f"{size} B"
    todo_id = int(row["todo_id"])
    file_id = int(row["id"])
    return {
        **row,
        "id": file_id,
        "todo_id": todo_id,
        "is_image": is_image,
        "size_label": size_label,
        "url": f"/v2/todo/{todo_id}/files/{file_id}",
    }


def get_file(conn: sqlite3.Connection, todo_id: int, file_id: int) -> dict | None:
    row = conn.execute(
        "SELECT * FROM todo_files WHERE id = ? AND todo_id = ?",
        (int(file_id), int(todo_id)),
    ).fetchone()
    return dict(row) if row else None


def file_path(row: dict) -> Path:
    return todo_file_dir(int(row["todo_id"])) / str(row["stored_name"])


def add_file(
    conn: sqlite3.Connection,
    todo_id: int,
    *,
    original_name: str,
    data: bytes,
    content_type: str = "",
    created_by: str = "",
) -> dict:
    if get_todo(conn, todo_id) is None:
        raise ValueError("Task not found.")
    raw_name = Path(original_name or "file").name.strip() or "file"
    ext = _safe_ext(raw_name)
    if ext in BLOCKED_EXTS:
        raise ValueError("That file type cannot be attached.")
    if not data:
        raise ValueError("Choose a file to upload.")
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("File is larger than 15 MB.")
    stored = f"{uuid.uuid4().hex}{ext}"
    dest = todo_file_dir(todo_id) / stored
    dest.write_bytes(data)
    cur = conn.execute(
        "INSERT INTO todo_files(todo_id, original_name, stored_name, content_type, "
        "size_bytes, created_at, created_by) VALUES(?,?,?,?,?,?,?)",
        (
            int(todo_id),
            raw_name[:180],
            stored,
            (content_type or "")[:120],
            len(data),
            now_iso(),
            (created_by or "").strip(),
        ),
    )
    conn.execute(
        "UPDATE todos SET updated_at = ? WHERE id = ?",
        (now_iso(), int(todo_id)),
    )
    row = get_file(conn, todo_id, int(cur.lastrowid))
    return _file_view(row or {})


def delete_file(conn: sqlite3.Connection, todo_id: int, file_id: int) -> None:
    row = get_file(conn, todo_id, file_id)
    if row is None:
        return
    path = file_path(row)
    conn.execute(
        "DELETE FROM todo_files WHERE id = ? AND todo_id = ?",
        (int(file_id), int(todo_id)),
    )
    if path.exists():
        path.unlink(missing_ok=True)


def _clip(text: str) -> str:
    body = (text or "").strip()
    if len(body) <= SHARE_MAX:
        return body
    return body[: SHARE_MAX - 20].rstrip() + "\n… (list truncated)"


def share_task_text(item: dict) -> str:
    from .operator_profile import brand_name

    lines = [f"{brand_name()} ToDo", (item.get("title") or "").strip()]
    bits = [PRIORITY_LABELS.get(item.get("priority") or "", item.get("priority") or "")]
    if item.get("eta_label"):
        bits.append("ETA " + item["eta_label"])
    if item.get("status") == "done":
        bits.append("Done")
    lines.append(" · ".join(b for b in bits if b))
    names = [c.get("name") for c in (item.get("customers") or []) if c.get("name")]
    if names:
        lines.append("Customer: " + ", ".join(names))
    for c in item.get("comments") or []:
        note = (c.get("body") or "").strip()
        if note:
            lines.append("Note: " + note)
    files = [f.get("original_name") for f in (item.get("files") or []) if f.get("original_name")]
    if files:
        lines.append("Files: " + ", ".join(files))
    return _clip("\n".join(lines))


def _share_item_lines(item: dict, index: int) -> list[str]:
    lines = [f"{index}. {item.get('title') or ''}"]
    bits = [PRIORITY_LABELS.get(item.get("priority") or "", "")]
    if item.get("eta_label"):
        bits.append("ETA " + item["eta_label"])
    if item.get("overdue"):
        bits.append("overdue")
    extra = " · ".join(b for b in bits if b)
    if extra:
        lines.append("   " + extra)
    names = [c.get("name") for c in (item.get("customers") or []) if c.get("name")]
    if names:
        lines.append("   Customer: " + ", ".join(names))
    comments = item.get("comments") or []
    if comments:
        last = (comments[-1].get("body") or "").strip()
        if last:
            lines.append("   Note: " + last)
    files = [f.get("original_name") for f in (item.get("files") or []) if f.get("original_name")]
    if files:
        lines.append("   Files: " + ", ".join(files))
    return lines


def share_board_text(board: dict) -> str:
    today_s = board.get("today") or today().isoformat()
    view = board.get("view") or "open"
    from .operator_profile import brand_name

    header = f"{brand_name()} ToDo"
    if view == "done":
        header += " · Done"
    elif view == "all":
        header += " · All"
    else:
        header += " · Open"
    lines = [header, fmt_date_display(today_s), ""]
    if view != "done":
        for g in board.get("groups") or []:
            items = (board.get("by_group") or {}).get(int(g["id"])) or []
            lines.append(f"*{g['name']}* ({len(items)})")
            if not items:
                lines.append("No open tasks")
            for i, item in enumerate(items, 1):
                lines.extend(_share_item_lines(item, i))
            lines.append("")
    if view != "open":
        done = board.get("done_items") or []
        lines.append(f"*Done* ({len(done)})")
        if not done:
            lines.append("No completed tasks")
        for i, item in enumerate(done, 1):
            lines.extend(_share_item_lines(item, i))
    return _clip("\n".join(lines).strip())
