"""Build the indexed All-India administrative locations SQLite database.

Normalizes States/UTs (28 States + 8 Union Territories), Districts,
Sub-Districts (Talukas / Tehsils / Mandals / Blocks), and Villages / Towns.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

DATABASE_DIR = Path(__file__).resolve().parent
LOCATIONS_DB_PATH = DATABASE_DIR / "india_locations.db"

UNION_TERRITORIES = {
    "Andaman & Nicobar Islands",
    "Chandigarh",
    "Dadra and Nagar Haveli and Daman and Diu",
    "Delhi",
    "Jammu & Kashmir",
    "Ladakh",
    "Lakshadweep",
    "Puducherry",
}


def build_from_json(source_json: Path, target_db: Path = LOCATIONS_DB_PATH) -> dict[str, int]:
    raw = json.loads(source_json.read_text(encoding="utf-8"))

    tmp_db = target_db.with_suffix(".tmp.db")
    if tmp_db.exists():
        tmp_db.unlink()

    conn = sqlite3.connect(tmp_db)
    try:
        conn.execute("PRAGMA journal_mode=OFF")
        conn.execute("PRAGMA synchronous=OFF")
        conn.execute(
            """
            CREATE TABLE india_locations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                state TEXT NOT NULL,
                state_type TEXT NOT NULL DEFAULT 'State',
                district TEXT NOT NULL,
                taluka TEXT NOT NULL,
                village TEXT NOT NULL,
                UNIQUE(state, district, taluka, village)
            )
            """
        )

        rows_to_insert: list[tuple[str, str, str, str, str]] = []

        # Track Karnataka Bellary / Davanagere sub-districts to also expose Vijayanagara district cleanly.
        vijayanagara_subdistricts: dict[str, list[str]] = {}

        for state_entry in raw:
            orig_state = " ".join((state_entry.get("state") or "").split())
            if not orig_state:
                continue

            for dist_entry in state_entry.get("districts", []):
                district = " ".join((dist_entry.get("district") or "").split())
                if not district:
                    continue

                # Official administrative updates aligned with Government of India LGD:
                if orig_state in ("Dadra & Nagar Haveli", "Daman & Diu"):
                    state = "Dadra and Nagar Haveli and Daman and Diu"
                elif orig_state == "Jammu & Kashmir" and district in ("Leh", "Kargil"):
                    state = "Ladakh"
                else:
                    state = orig_state

                state_type = "Union Territory" if state in UNION_TERRITORIES else "State"

                for sd_entry in dist_entry.get("subDistricts", []):
                    taluka = " ".join((sd_entry.get("subDistrict") or "").split())
                    if not taluka:
                        continue

                    villages = [
                        " ".join(v.split())
                        for v in (sd_entry.get("villages") or [])
                        if isinstance(v, str) and v.strip()
                    ]
                    if not villages:
                        villages = [f"{taluka} (Urban / Town)"]

                    # Ensure Vijayanagara talukas are also present under Karnataka -> Vijayanagara.
                    if state == "Karnataka" and (
                        (district == "Davanagere" and taluka == "Harapanahalli")
                        or (
                            district == "Bellary"
                            and taluka in ("Hadagalli", "Hagaribommanahalli", "Hospet", "Kudligi")
                        )
                    ):
                        mapped_taluka = "Huvina Hadagali" if taluka == "Hadagalli" else taluka
                        vijayanagara_subdistricts.setdefault(mapped_taluka, []).extend(villages)
                        if mapped_taluka == "Harapanahalli":
                            vijayanagara_subdistricts[mapped_taluka].extend(
                                ["Harapanahalli", "Teligi", "Huvina Hadagali"]
                            )
                        continue

                    for village in villages:
                        rows_to_insert.append((state, state_type, district, taluka, village))

        # Add Vijayanagara district (Karnataka) and ensure KisanQ starter village names exist cleanly.
        for taluka, villages in vijayanagara_subdistricts.items():
            for village in villages:
                rows_to_insert.append(("Karnataka", "State", "Vijayanagara", taluka, village))

        starter_additions = [
            ("Karnataka", "State", "Davanagere", "Channagiri", "Honnur"),
            ("Karnataka", "State", "Davanagere", "Channagiri", "Channagiri"),
            ("Karnataka", "State", "Davanagere", "Channagiri", "Santebennur"),
            ("Karnataka", "State", "Davanagere", "Harihar", "Harihar"),
            ("Karnataka", "State", "Davanagere", "Harihar", "Kondajji"),
            ("Karnataka", "State", "Davanagere", "Davanagere", "Davanagere"),
            ("Karnataka", "State", "Haveri", "Haveri", "Haveri"),
            ("Karnataka", "State", "Haveri", "Byadgi", "Byadgi"),
        ]
        rows_to_insert.extend(starter_additions)

        conn.executemany(
            "INSERT OR IGNORE INTO india_locations(state, state_type, district, taluka, village) VALUES (?,?,?,?,?)",
            rows_to_insert,
        )

        conn.execute("CREATE INDEX idx_loc_state ON india_locations(state)")
        conn.execute("CREATE INDEX idx_loc_sd ON india_locations(state, district)")
        conn.execute("CREATE INDEX idx_loc_sdt ON india_locations(state, district, taluka)")
        conn.execute("CREATE INDEX idx_loc_village ON india_locations(village)")
        conn.commit()

        stats = {
            "states": conn.execute("SELECT COUNT(DISTINCT state) FROM india_locations").fetchone()[0],
            "districts": conn.execute("SELECT COUNT(DISTINCT state || '|' || district) FROM india_locations").fetchone()[0],
            "talukas": conn.execute(
                "SELECT COUNT(DISTINCT state || '|' || district || '|' || taluka) FROM india_locations"
            ).fetchone()[0],
            "villages": conn.execute("SELECT COUNT(*) FROM india_locations").fetchone()[0],
        }
    finally:
        conn.close()

    if target_db.exists():
        target_db.unlink()
    tmp_db.replace(target_db)
    return stats


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python build_locations_db.py <path_to_india_data.json>")
        sys.exit(1)
    src = Path(sys.argv[1])
    result = build_from_json(src)
    print("Built india_locations.db:", result)

