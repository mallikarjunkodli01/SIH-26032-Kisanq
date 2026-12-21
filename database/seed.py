"""Idempotent seed helpers for KisanQ."""

from __future__ import annotations

from datetime import datetime
import sqlite3

from db import get_connection, hash_pin, init_schema

DEFAULT_SLOTS = [
    ("9:00 AM - 10:00 AM", "09:00", "10:00"),
    ("11:00 AM - 12:00 PM", "11:00", "12:00"),
    ("12:00 PM - 1:00 PM", "12:00", "13:00"),
    ("2:00 PM - 3:00 PM", "14:00", "15:00"),
]

# Official GOI 2025-26 MSP rates (rate_per_q) paired with benchmark APMC/Mandi market prices (market_rate_per_q).
INDIAN_CROP_CATALOG = [
    {"crop": "Paddy", "season": "Kharif", "rate_per_q": 2369, "market_rate_per_q": 2180, "max_quantity": 20},
    {"crop": "Wheat", "season": "Rabi", "rate_per_q": 2425, "market_rate_per_q": 2310, "max_quantity": 20},
    {"crop": "Maize", "season": "Kharif", "rate_per_q": 2400, "market_rate_per_q": 2240, "max_quantity": 18},
    {"crop": "Ragi", "season": "Kharif", "rate_per_q": 4886, "market_rate_per_q": 4520, "max_quantity": 15},
    {"crop": "Jowar", "season": "Kharif", "rate_per_q": 3699, "market_rate_per_q": 3480, "max_quantity": 15},
    {"crop": "Bajra", "season": "Kharif", "rate_per_q": 2775, "market_rate_per_q": 2590, "max_quantity": 15},
    {"crop": "Tur (Arhar)", "season": "Kharif", "rate_per_q": 8000, "market_rate_per_q": 7650, "max_quantity": 12},
    {"crop": "Moong", "season": "Kharif", "rate_per_q": 8768, "market_rate_per_q": 8350, "max_quantity": 10},
    {"crop": "Urad", "season": "Kharif", "rate_per_q": 7800, "market_rate_per_q": 7420, "max_quantity": 10},
    {"crop": "Groundnut", "season": "Kharif", "rate_per_q": 7263, "market_rate_per_q": 6890, "max_quantity": 15},
    {"crop": "Soybean", "season": "Kharif", "rate_per_q": 5328, "market_rate_per_q": 4980, "max_quantity": 15},
    {"crop": "Cotton", "season": "Kharif", "rate_per_q": 7710, "market_rate_per_q": 7350, "max_quantity": 15},
    {"crop": "Gram (Chana)", "season": "Rabi", "rate_per_q": 5875, "market_rate_per_q": 5560, "max_quantity": 12},
    {"crop": "Rapeseed & Mustard", "season": "Rabi", "rate_per_q": 6200, "market_rate_per_q": 5890, "max_quantity": 12},
]


def ensure_default_slots(conn: sqlite3.Connection, centre_code: str) -> int:
    """Insert default arrival slots for a centre if it has none."""
    existing = conn.execute("SELECT COUNT(*) FROM slots WHERE centre_code=?", (centre_code,)).fetchone()[0]
    if existing > 0:
        return 0
    conn.executemany(
        "INSERT OR IGNORE INTO slots(centre_code, slot_label, start_time, end_time, active) VALUES (?,?,?,?,1)",
        [(centre_code, label, start, end) for label, start, end in DEFAULT_SLOTS],
    )
    return len(DEFAULT_SLOTS)


def seed_database(db_path: str | None = None) -> None:
    """Populate starter records only when tables are empty and repair missing slots."""
    init_schema(db_path)
    conn = get_connection(db_path)
    now = datetime.now().isoformat()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO system_settings(key,value,updated_at) VALUES(?,?,?)",
            ("booking_open_days", "2", now),
        )
        conn.execute(
            "INSERT OR IGNORE INTO system_settings(key,value,updated_at) VALUES(?,?,?)",
            ("procurement_active", "1", now),
        )

        if conn.execute("SELECT COUNT(*) FROM admin_users").fetchone()[0] == 0:
            conn.execute(
                "INSERT INTO admin_users(admin_id, name, pin, is_super_admin, active, created_at) VALUES (?,?,?,?,?,?)",
                ("ADMIN001", "KisanQ Main Administrator", hash_pin("admin123"), 1, 1, now),
            )
        else:
            # Ensure Main Admin is always marked super admin and remains active.
            conn.execute(
                "UPDATE admin_users SET is_super_admin=1, active=1 WHERE admin_id='ADMIN001'"
            )

        for item in INDIAN_CROP_CATALOG:
            conn.execute(
                "INSERT OR IGNORE INTO crops(name,active,created_at) VALUES (?,?,?)",
                (item["crop"], 1, now),
            )
            existing_rate = conn.execute(
                "SELECT crop, rate_per_q, market_rate_per_q FROM crop_rates WHERE lower(crop)=lower(?)",
                (item["crop"],),
            ).fetchone()
            if not existing_rate:
                conn.execute(
                    "INSERT INTO crop_rates(crop,rate_per_q,market_rate_per_q,updated_at) VALUES(?,?,?,?)",
                    (item["crop"], item["rate_per_q"], item["market_rate_per_q"], now),
                )
            elif not existing_rate["market_rate_per_q"]:
                conn.execute(
                    "UPDATE crop_rates SET market_rate_per_q=?, updated_at=? WHERE crop=?",
                    (item["market_rate_per_q"], now, existing_rate["crop"]),
                )

        for row in conn.execute("SELECT centre_code FROM centres").fetchall():
            ensure_default_slots(conn, row["centre_code"])

        for item in INDIAN_CROP_CATALOG:
            has_rule = conn.execute(
                "SELECT 1 FROM eligibility_rules WHERE lower(crop)=lower(?)",
                (item["crop"],),
            ).fetchone()
            if not has_rule:
                start_d = "2026-11-01" if item["season"] == "Rabi" else "2026-06-01"
                conn.execute(
                    "INSERT INTO eligibility_rules(crop,season,start_date,end_date,max_quantity,active,reason,created_at) VALUES (?,?,?,?,?,?,?,?)",
                    (item["crop"], item["season"], start_d, "2027-04-30", item["max_quantity"], 1, "", now),
                )

        conn.commit()
    finally:
        conn.close()


if __name__ == "__main__":
    seed_database()
    print("Seeded KisanQ database successfully.")

