"""Build a Hathway-only demo database from a slice of real live data.

Does NOT modify vk_platform.db. Writes only data/vk_platform_demo.db.

  python scripts/seed_hathway_demo.py --reset
  python run_demo.py

Login on port 8801:  demo / demo123  (admin)
Collectors:          dilipa / demo123 , Shivu / demo123
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
LIVE_DB = PROJECT_DIR / "data" / "vk_platform.db"
DEMO_DB = PROJECT_DIR / "data" / "vk_platform_demo.db"

if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

# Whole Tiptur sub-areas — enough for ~300 customers, then dues are trimmed.
DEMO_SUB_AREAS = (
    "Dodpete",
    "DODPETE",
    "Anjenayaswamy temple Road",
    "Changalrayappa Beedi",
    "Ramamandira Road",
    "Hospete",
    "Poundi Road",
    "Heggadigara Beedi",
    "Lalbadodi",
    "Railway station road",
    "Railway Station Road",
    "Pandurangaswamy Temple",
    "Basavanappa compound",
    "BUS STAND",
    "BUS Stand",
    "Sunnada Beedi",
    "SVP Compound",
    "Kallappa Garden",
    "Veternary Hospital",
    "KK Compound",
    "MG Road",
    "Kodi",
    "Goods shed Raod",
    "Nalanda Compound",
    "RST Road",
)

TARGET_DUE_PAISE = 100_000 * 100  # show about ₹1,00,000 outstanding
DEMO_PASSWORD = "demo123"
DEMO_OPERATOR = "VK Digital · Hathway Demo"

# Tables copied when they reference selected customers / agents (same IDs).
CUSTOMER_TABLES = (
    "customers",
    "connections",
    "bills",
    "payments",
    "bill_payments",
    "complaints",
    "pay_intents",
)
AGENT_TABLES = ("agents", "agent_areas")
PACKAGE_TABLE = "packages"


def _setup_demo_env() -> None:
    os.environ["VK_PLATFORM_DB"] = str(DEMO_DB)
    os.environ["VK_PLATFORM_UPSTREAM_MODE"] = "simulate"
    os.environ["VK_PLATFORM_WORKER_ENABLED"] = "0"
    os.environ["WHATSAPP_WEB_AUTO_SEND"] = "0"
    os.environ["VK_PLATFORM_OPERATOR"] = DEMO_OPERATOR


def _open_live() -> sqlite3.Connection:
    if not LIVE_DB.is_file():
        raise SystemExit(f"Live database not found: {LIVE_DB}")
    conn = sqlite3.connect(f"file:{LIVE_DB.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _cols(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


def _copy_rows(
    live: sqlite3.Connection,
    demo: sqlite3.Connection,
    table: str,
    where_sql: str = "",
    params: tuple = (),
) -> int:
    cols = _cols(live, table)
    if not cols:
        return 0
    # Only columns that exist in both (demo schema may lag live slightly).
    demo_cols = set(_cols(demo, table))
    cols = [c for c in cols if c in demo_cols]
    if not cols:
        return 0
    marks = ",".join("?" * len(cols))
    col_list = ",".join(cols)
    sql = f"SELECT {col_list} FROM {table}"
    if where_sql:
        sql += f" WHERE {where_sql}"
    rows = live.execute(sql, params).fetchall()
    if not rows:
        return 0
    demo.execute(f"DELETE FROM {table}")  # only safe when we control the whole table copy order
    demo.executemany(
        f"INSERT INTO {table}({col_list}) VALUES({marks})",
        [tuple(r[c] for c in cols) for r in rows],
    )
    return len(rows)


def _copy_rows_filtered(
    live: sqlite3.Connection,
    demo: sqlite3.Connection,
    table: str,
    where_sql: str,
    params: tuple,
    *,
    clear: bool = False,
) -> int:
    cols = _cols(live, table)
    demo_cols = set(_cols(demo, table))
    cols = [c for c in cols if c in demo_cols]
    if not cols:
        return 0
    marks = ",".join("?" * len(cols))
    col_list = ",".join(cols)
    rows = live.execute(f"SELECT {col_list} FROM {table} WHERE {where_sql}", params).fetchall()
    if clear:
        demo.execute(f"DELETE FROM {table}")
    if not rows:
        return 0
    demo.executemany(
        f"INSERT OR REPLACE INTO {table}({col_list}) VALUES({marks})",
        [tuple(r[c] for c in cols) for r in rows],
    )
    return len(rows)


def _selected_customer_ids(live: sqlite3.Connection) -> list[int]:
    marks = ",".join("?" * len(DEMO_SUB_AREAS))
    rows = live.execute(
        f"""
        SELECT DISTINCT c.id
        FROM customers c
        JOIN connections cn ON cn.customer_id = c.id AND cn.provider = 'hathway'
        WHERE c.sub_area IN ({marks})
        ORDER BY c.id
        """,
        DEMO_SUB_AREAS,
    ).fetchall()
    return [int(r["id"]) for r in rows]


def _reset_agent_passwords(demo: sqlite3.Connection) -> None:
    from app.auth import hash_password, permissions_for_role
    from app.money import now_iso

    stamp = now_iso()
    # Keep Dilip / Shivu (Hathway collectors). Drop full admin and unused agents.
    keep = {
        "dilipa": ("Dilip", "collector", "hathway"),
        "Shivu": ("Shivu", "collector", "hathway"),
    }
    for username, (name, role, scope) in keep.items():
        row = demo.execute("SELECT id FROM agents WHERE username = ?", (username,)).fetchone()
        if row:
            demo.execute(
                "UPDATE agents SET name = ?, password_hash = ?, role = ?, permissions = ?, "
                "provider_scope = ?, active = 1, updated_at = ? WHERE id = ?",
                (
                    name,
                    hash_password(DEMO_PASSWORD),
                    role,
                    json.dumps(permissions_for_role(role)),
                    scope,
                    stamp,
                    int(row["id"]),
                ),
            )
        else:
            demo.execute(
                "INSERT INTO agents(name, username, password_hash, role, permissions, phone, "
                "provider_scope, active, created_at, updated_at) VALUES(?,?,?,?,?,'',?,1,?,?)",
                (
                    name,
                    username,
                    hash_password(DEMO_PASSWORD),
                    role,
                    json.dumps(permissions_for_role(role)),
                    scope,
                    stamp,
                    stamp,
                ),
            )

    # Remove real admin and anyone else; add demo admin.
    demo.execute("DELETE FROM agents WHERE username NOT IN ('demo', 'dilipa', 'Shivu')")
    row = demo.execute("SELECT id FROM agents WHERE username = 'demo'").fetchone()
    perms = json.dumps(permissions_for_role("admin"))
    if row:
        demo.execute(
            "UPDATE agents SET name = ?, password_hash = ?, role = 'admin', permissions = ?, "
            "provider_scope = 'hathway', active = 1, updated_at = ? WHERE id = ?",
            ("Demo Admin", hash_password(DEMO_PASSWORD), perms, stamp, int(row["id"])),
        )
    else:
        demo.execute(
            "INSERT INTO agents(name, username, password_hash, role, permissions, phone, "
            "provider_scope, active, created_at, updated_at) VALUES(?,?,?,'admin',?,'','hathway',1,?,?)",
            ("Demo Admin", "demo", hash_password(DEMO_PASSWORD), perms, stamp, stamp),
        )


def _trim_outstanding(demo: sqlite3.Connection, target_paise: int) -> dict:
    """Write down dues with demo adjustments until total outstanding ≈ target."""
    from app import billing

    dues: list[tuple[int, int]] = []
    for r in demo.execute("SELECT id FROM customers"):
        cid = int(r["id"])
        due = max(0, int(billing.customer_ledger(demo, cid)["net_due_paise"]))
        if due:
            dues.append((cid, due))
    total = sum(d for _, d in dues)
    if total <= target_paise:
        return {"before_paise": total, "after_paise": total, "trimmed": 0}

    # Keep a proportional share of each customer's due so the books still look real.
    ratio = target_paise / total
    trimmed = 0
    for cid, due in sorted(dues, key=lambda x: -x[1]):
        keep = int(due * ratio)
        # Round small leftovers to zero so we don't leave ₹1–20 noise.
        if keep < 5000:
            keep = 0
        if keep >= due:
            continue
        billing.set_customer_due(
            demo,
            cid,
            keep,
            actor="Demo Admin",
            reason="Demo showcase — opening balance reduced for operator demo",
        )
        trimmed += due - keep

    after = 0
    for r in demo.execute("SELECT id FROM customers"):
        after += max(0, int(billing.customer_ledger(demo, int(r["id"]))["net_due_paise"]))
    return {"before_paise": total, "after_paise": after, "trimmed": trimmed}


def seed(*, reset: bool, target_due_paise: int) -> dict:
    if DEMO_DB.resolve() == LIVE_DB.resolve():
        raise SystemExit("Refusing to overwrite the live database.")

    if reset and DEMO_DB.is_file():
        DEMO_DB.unlink()

    DEMO_DB.parent.mkdir(parents=True, exist_ok=True)
    _setup_demo_env()

    from app.db import _write_lock, init_db, log_activity, set_setting, settings as db_settings
    from app.money import now_iso
    import sqlite3 as _sqlite3

    live = _open_live()
    customer_ids = _selected_customer_ids(live)
    if len(customer_ids) < 250:
        live.close()
        raise SystemExit(
            f"Only {len(customer_ids)} Hathway customers matched the demo areas — "
            "edit DEMO_SUB_AREAS in this script."
        )

    init_db()
    id_marks = ",".join("?" * len(customer_ids))
    id_params = tuple(customer_ids)

    # Foreign keys must be turned off before BEGIN — SQLite ignores the pragma mid-transaction.
    with _write_lock:
        demo = _sqlite3.connect(str(db_settings.db_path), timeout=30, isolation_level=None)
        demo.row_factory = _sqlite3.Row
        try:
            demo.execute("PRAGMA foreign_keys = OFF")
            demo.execute("BEGIN IMMEDIATE")
            live_tables = {
                r[0] for r in live.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }

            _copy_rows(live, demo, "agents")
            if "agent_areas" in live_tables:
                _copy_rows(live, demo, "agent_areas")

            pkg_where = (
                f"provider = 'hathway' OR id IN ("
                f"SELECT DISTINCT package_id FROM connections "
                f"WHERE customer_id IN ({id_marks}) AND package_id IS NOT NULL)"
            )
            _copy_rows_filtered(live, demo, "packages", pkg_where, id_params, clear=True)
            _copy_rows_filtered(live, demo, "customers", f"id IN ({id_marks})", id_params, clear=True)
            # Null bill/payment connection_ids that point at Railtel lines we are not copying.
            n_conn = _copy_rows_filtered(
                live, demo, "connections",
                f"customer_id IN ({id_marks}) AND provider = 'hathway'", id_params, clear=True,
            )
            _copy_rows_filtered(live, demo, "bills", f"customer_id IN ({id_marks})", id_params, clear=True)
            hw_conn_ids = {int(r["id"]) for r in demo.execute("SELECT id FROM connections")}
            if "connection_id" in _cols(demo, "bills"):
                for r in list(demo.execute("SELECT id, connection_id FROM bills WHERE connection_id IS NOT NULL")):
                    if int(r["connection_id"]) not in hw_conn_ids:
                        demo.execute("UPDATE bills SET connection_id = NULL WHERE id = ?", (r["id"],))
            _copy_rows_filtered(live, demo, "payments", f"customer_id IN ({id_marks})", id_params, clear=True)
            if "connection_id" in _cols(demo, "payments"):
                for r in list(demo.execute("SELECT id, connection_id FROM payments WHERE connection_id IS NOT NULL")):
                    if int(r["connection_id"]) not in hw_conn_ids:
                        demo.execute("UPDATE payments SET connection_id = NULL WHERE id = ?", (r["id"],))
            bill_ids = [int(r["id"]) for r in demo.execute("SELECT id FROM bills")]
            pay_ids = [int(r["id"]) for r in demo.execute("SELECT id FROM payments")]
            demo.execute("DELETE FROM bill_payments")
            if bill_ids and pay_ids:
                bmarks = ",".join("?" * len(bill_ids))
                pmarks = ",".join("?" * len(pay_ids))
                _copy_rows_filtered(
                    live, demo, "bill_payments",
                    f"bill_id IN ({bmarks}) AND payment_id IN ({pmarks})",
                    tuple(bill_ids) + tuple(pay_ids),
                )
            _copy_rows_filtered(
                live, demo, "complaints", f"customer_id IN ({id_marks})", id_params, clear=True,
            )
            if "inventory_items" in live_tables and _cols(live, "inventory_items"):
                _copy_rows(live, demo, "inventory_items")

            _reset_agent_passwords(demo)
            keep_ids = [
                int(r["id"])
                for r in demo.execute(
                    "SELECT id FROM agents WHERE username IN ('demo','dilipa','Shivu')"
                )
            ]
            if keep_ids:
                dilip = demo.execute("SELECT id FROM agents WHERE username = 'dilipa'").fetchone()
                fallback = int(dilip["id"]) if dilip else keep_ids[0]
                marks = ",".join("?" * len(keep_ids))
                demo.execute(
                    f"UPDATE customers SET assigned_agent_id = ? "
                    f"WHERE assigned_agent_id IS NOT NULL AND assigned_agent_id NOT IN ({marks})",
                    (fallback, *keep_ids),
                )
                for col in ("assigned_agent_id", "resolved_agent_id"):
                    if col in _cols(demo, "complaints"):
                        demo.execute(
                            f"UPDATE complaints SET {col} = NULL "
                            f"WHERE {col} IS NOT NULL AND {col} NOT IN ({marks})",
                            keep_ids,
                        )
                if "collected_agent_id" in _cols(demo, "payments"):
                    demo.execute(
                        f"UPDATE payments SET collected_agent_id = ? "
                        f"WHERE collected_agent_id IS NOT NULL AND collected_agent_id NOT IN ({marks})",
                        (fallback, *keep_ids),
                    )
                if "agent_areas" in live_tables:
                    demo.execute(
                        f"DELETE FROM agent_areas WHERE agent_id NOT IN ({marks})", keep_ids,
                    )

            from app.db import SCHEMA_VERSION

            demo.execute("DELETE FROM settings")
            set_setting(demo, "schema_version", str(SCHEMA_VERSION))
            set_setting(demo, "operator_name", DEMO_OPERATOR)
            set_setting(demo, "demo_hathway_slice", "1")

            trim = _trim_outstanding(demo, target_due_paise)

            areas = [
                dict(r)
                for r in demo.execute(
                    "SELECT COALESCE(NULLIF(trim(sub_area), ''), '(blank)') AS sub_area, "
                    "COUNT(*) AS n FROM customers GROUP BY 1 ORDER BY n DESC"
                )
            ]
            stats = {
                "customers": demo.execute("SELECT COUNT(*) FROM customers").fetchone()[0],
                "connections": n_conn,
                "bills": demo.execute("SELECT COUNT(*) FROM bills").fetchone()[0],
                "payments": demo.execute("SELECT COUNT(*) FROM payments").fetchone()[0],
                "complaints": demo.execute("SELECT COUNT(*) FROM complaints").fetchone()[0],
                "agents": demo.execute("SELECT COUNT(*) FROM agents").fetchone()[0],
                "areas": areas,
                "due_before_paise": trim["before_paise"],
                "due_after_paise": trim["after_paise"],
            }
            log_activity(
                demo,
                "demo_seed",
                f"Hathway demo ready — {stats['customers']} customers, "
                f"due ₹{stats['due_after_paise']/100:,.0f}",
                actor="Demo Admin",
            )
            demo.execute("COMMIT")
        except Exception:
            demo.execute("ROLLBACK")
            raise
        finally:
            demo.close()

    live.close()
    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description="Seed Hathway showcase demo DB from live slice")
    parser.add_argument("--reset", action="store_true", help="Delete demo DB and rebuild")
    parser.add_argument(
        "--due-rupees",
        type=int,
        default=TARGET_DUE_PAISE // 100,
        help="Target total outstanding in rupees (default 100000)",
    )
    args = parser.parse_args()
    if not args.reset and DEMO_DB.is_file():
        print("Demo DB already exists. Pass --reset to rebuild it.")
        print(f"  {DEMO_DB}")
        return 1

    stats = seed(reset=True, target_due_paise=max(80_000, args.due_rupees) * 100)
    print(f"Demo database: {DEMO_DB}")
    print(f"  Customers   : {stats['customers']}")
    print(f"  Connections : {stats['connections']} (Hathway only)")
    print(f"  Bills       : {stats['bills']}")
    print(f"  Payments    : {stats['payments']}")
    print(f"  Complaints  : {stats['complaints']}")
    print(f"  Agents      : {stats['agents']}")
    print(f"  Due before  : ₹{stats['due_before_paise']/100:,.0f}")
    print(f"  Due after   : ₹{stats['due_after_paise']/100:,.0f}")
    print()
    print("Areas included:")
    for a in stats["areas"]:
        print(f"  {a['n']:3d}  {a['sub_area']}")
    print()
    print("Login:  demo / demo123          (admin)")
    print("        dilipa / demo123        (Hathway collector)")
    print("        Shivu / demo123         (Hathway collector)")
    print("Start:  python run_demo.py      (port 8801 — live stays on 8800)")
    print()
    print("Your production database (vk_platform.db) was NOT modified.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
