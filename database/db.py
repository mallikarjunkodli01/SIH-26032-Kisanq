"""Database connection, schema initialization, and PIN hashing helpers for KisanQ."""

from __future__ import annotations

import gzip
import hashlib
import os
import secrets
import shutil
import sqlite3
from pathlib import Path

DATABASE_DIR = Path(__file__).resolve().parent
SCHEMA_PATH = DATABASE_DIR / "schema.sql"
DEFAULT_DB_PATH = DATABASE_DIR / "kisanq.db"
LOCATIONS_DB_PATH = DATABASE_DIR / "india_locations.db"
LOCATIONS_PARTS_DIR = DATABASE_DIR / "india_locations_parts"


def get_db_path() -> str:
    """Return the active SQLite database path."""
    return os.getenv("KISANQ_DB_PATH", str(DEFAULT_DB_PATH))


def ensure_locations_db() -> bool:
    """Reassemble india_locations.db from compressed GitHub-safe chunks if missing."""
    if LOCATIONS_DB_PATH.exists() and LOCATIONS_DB_PATH.stat().st_size > 0:
        return True
    if not LOCATIONS_PARTS_DIR.exists():
        return False
    parts = sorted(LOCATIONS_PARTS_DIR.glob("india_locations.db.gz.part*"))
    if not parts:
        return False

    tmp_gz = LOCATIONS_DB_PATH.with_suffix(".tmp.gz")
    tmp_db = LOCATIONS_DB_PATH.with_suffix(".tmp.db")
    try:
        with open(tmp_gz, "wb") as out_gz:
            for part in parts:
                with open(part, "rb") as src:
                    shutil.copyfileobj(src, out_gz)
        with gzip.open(tmp_gz, "rb") as gz_in, open(tmp_db, "wb") as db_out:
            shutil.copyfileobj(gz_in, db_out)
        tmp_db.replace(LOCATIONS_DB_PATH)
        return True
    finally:
        if tmp_gz.exists():
            tmp_gz.unlink()
        if tmp_db.exists():
            tmp_db.unlink()


def get_locations_connection() -> sqlite3.Connection | None:
    """Open the indexed All-India LGD locations SQLite database if present."""
    if not ensure_locations_db():
        return None
    conn = sqlite3.connect(str(LOCATIONS_DB_PATH), timeout=10.0)
    conn.row_factory = sqlite3.Row
    return conn


def get_connection(db_path: str | None = None) -> sqlite3.Connection:
    """Open a SQLite connection with Row factory and foreign keys enabled."""
    target = db_path or get_db_path()
    os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
    conn = sqlite3.connect(target, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def rows(cur: sqlite3.Cursor) -> list[dict]:
    """Convert all rows from a SQLite cursor into dictionaries."""
    return [dict(item) for item in cur.fetchall()]


def hash_pin(pin: str) -> str:
    """Hash a user PIN/password with PBKDF2-HMAC-SHA256."""
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt.encode("utf-8"), 180000).hex()
    return f"pbkdf2_sha256$180000${salt}${digest}"


def verify_pin(pin: str, stored: str) -> bool:
    """Verify a plaintext PIN against a PBKDF2 hash or legacy plaintext value."""
    if not stored:
        return False
    if stored.startswith("pbkdf2_sha256$"):
        try:
            _, rounds, salt, digest = stored.split("$", 3)
            check = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt.encode("utf-8"), int(rounds)).hex()
            return secrets.compare_digest(check, digest)
        except Exception:
            return False
    return secrets.compare_digest(pin, stored)


def upgrade_pin(conn: sqlite3.Connection, table: str, id_col: str, ident: str, pin: str, stored: str) -> None:
    """Upgrade any legacy plaintext PIN in place after a successful verification."""
    if stored and not stored.startswith("pbkdf2_sha256$"):
        conn.execute(f"UPDATE {table} SET pin=? WHERE {id_col}=?", (hash_pin(pin), ident))


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def init_schema(db_path: str | None = None) -> None:
    """Create all tables/indexes and apply additive column upgrades safely."""
    ensure_locations_db()
    conn = get_connection(db_path)
    try:
        schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
        conn.executescript(schema_sql)
        _ensure_column(conn, "admin_users", "is_super_admin", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "farmers", "state", "TEXT NOT NULL DEFAULT 'Karnataka'")
        _ensure_column(conn, "farmers", "district", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "farmers", "taluka", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "farmers", "village", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "farmers", "bank_account_name", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "farmers", "bank_account_number", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "farmers", "bank_ifsc", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "farmers", "bank_name", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "farmers", "upi_id", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "payments", "credited_by", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "payments", "credited_at", "TEXT")
        _ensure_column(conn, "crop_rates", "market_rate_per_q", "REAL NOT NULL DEFAULT 0")
        _ensure_column(conn, "vehicle_bookings", "booking_token", "TEXT")
        _ensure_column(conn, "vehicle_bookings", "released_at", "TEXT")
        conn.commit()
    finally:
        conn.close()

