"""Safe data migration from backend/kisanq_dynamic.db into database/kisanq.db."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import shutil
import sqlite3

from db import DATABASE_DIR, get_connection, hash_pin, init_schema
from seed import ensure_default_slots, seed_database

PROJECT_ROOT = DATABASE_DIR.parent
LEGACY_DYNAMIC_DB = PROJECT_ROOT / "backend" / "kisanq_dynamic.db"
BACKUP_DIR = DATABASE_DIR / "backups"
TARGET_DB = DATABASE_DIR / "kisanq.db"


def _copy_table(src: sqlite3.Connection, dst: sqlite3.Connection, table: str, order_by: str | None = None) -> int:
    src_cols = [r[1] for r in src.execute(f"PRAGMA table_info({table})").fetchall()]
    dst_cols = [r[1] for r in dst.execute(f"PRAGMA table_info({table})").fetchall()]
    common = [c for c in src_cols if c in dst_cols]
    if not common:
        return 0
    col_list = ", ".join(common)
    placeholders = ", ".join(["?"] * len(common))
    sql = f"SELECT {col_list} FROM {table}"
    if order_by:
        sql += f" ORDER BY {order_by}"
    items = src.execute(sql).fetchall()
    if not items:
        return 0
    dst.executemany(
        f"INSERT OR IGNORE INTO {table} ({col_list}) VALUES ({placeholders})",
        [tuple(row[c] for c in common) for row in items],
    )
    return len(items)


def _hash_plaintext_pins(conn: sqlite3.Connection) -> int:
    upgraded = 0
    for table, id_col in [("farmers", "farmer_id"), ("staff_users", "staff_id"), ("admin_users", "admin_id")]:
        rows = conn.execute(f"SELECT {id_col} AS ident, pin FROM {table}").fetchall()
        for row in rows:
            pin = row["pin"] or ""
            if pin and not pin.startswith("pbkdf2_sha256$"):
                conn.execute(
                    f"UPDATE {table} SET pin=? WHERE {id_col}=?",
                    (hash_pin(pin), row["ident"]),
                )
                upgraded += 1
    return upgraded


def migrate() -> None:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    if TARGET_DB.exists():
        shutil.copy2(TARGET_DB, BACKUP_DIR / f"kisanq_pre_migrate_{stamp}.db")
        TARGET_DB.unlink()

    if LEGACY_DYNAMIC_DB.exists():
        shutil.copy2(LEGACY_DYNAMIC_DB, BACKUP_DIR / f"kisanq_dynamic_{stamp}.db")

    init_schema(str(TARGET_DB))
    if not LEGACY_DYNAMIC_DB.exists():
        seed_database(str(TARGET_DB))
        print(f"No legacy DB found. Created fresh database at {TARGET_DB}")
        return

    src = sqlite3.connect(str(LEGACY_DYNAMIC_DB))
    src.row_factory = sqlite3.Row
    dst = get_connection(str(TARGET_DB))

    # Copy parent tables before child tables to satisfy foreign keys.
    table_order = [
        ("farmers", None),
        ("staff_users", None),
        ("admin_users", None),
        ("crops", "crop_id"),
        ("crop_rates", None),
        ("eligibility_rules", "rule_id"),
        ("surveys", None),
        ("centres", None),
        ("centre_dates", "id"),
        ("slots", "slot_id"),
        ("bookings", None),
        ("payments", None),
        ("vehicles", None),
        ("vehicle_bookings", None),
        ("delays", None),
        ("announcements", "id"),
        ("disruptions", "id"),
        ("centre_updates", "id"),
        ("system_settings", None),
        ("audit_logs", "id"),
    ]

    try:
        copied = {}
        for table, order_by in table_order:
            exists = src.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            if exists:
                copied[table] = _copy_table(src, dst, table, order_by)

        # Repair: ensure every centre has arrival slots so newly added centres work.
        repaired_slots = 0
        for row in dst.execute("SELECT centre_code FROM centres").fetchall():
            repaired_slots += ensure_default_slots(dst, row["centre_code"])

        # Repair: if all eligibility rules were inactive, activate the 4 core starter rules.
        active_rules = dst.execute("SELECT COUNT(*) FROM eligibility_rules WHERE active=1").fetchone()[0]
        if active_rules == 0:
            dst.execute(
                "UPDATE eligibility_rules SET active=1 WHERE rule_id IN (1, 2, 3, 4)"
            )

        # Migrate single holiday setting into the dedicated holidays table.
        holiday_row = dst.execute("SELECT value FROM system_settings WHERE key='holiday'").fetchone()
        if holiday_row and (holiday_row["value"] or "").strip():
            dst.execute(
                "INSERT OR IGNORE INTO holidays(holiday_date, reason, created_by, created_at) VALUES (?,?,?,?)",
                (holiday_row["value"].strip(), "Configured procurement holiday", "MIGRATION", datetime.now().isoformat()),
            )

        hashed_count = _hash_plaintext_pins(dst)
        dst.commit()
        print("Migration complete ->", TARGET_DB)
        print("Copied rows:", copied)
        print("Default slots added for existing centres:", repaired_slots)
        print("Plaintext PINs upgraded to PBKDF2:", hashed_count)
    finally:
        src.close()
        dst.close()


if __name__ == "__main__":
    migrate()

