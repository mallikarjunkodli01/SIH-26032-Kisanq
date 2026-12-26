"""Shared database wiring, domain helpers, and Pydantic schemas for KisanQ."""

from __future__ import annotations

import base64
from datetime import date, datetime, timedelta, timezone
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import secrets
import sys
from typing import Optional
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from pydantic import BaseModel, Field

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATABASE_DIR = PROJECT_ROOT / "database"
if str(DATABASE_DIR) not in sys.path:
    sys.path.insert(0, str(DATABASE_DIR))

from db import (  # noqa: E402
    get_connection,
    get_locations_connection,
    hash_pin,
    init_schema,
    rows,
    upgrade_pin,
    verify_pin,
)
from seed import INDIAN_CROP_CATALOG, ensure_default_slots, seed_database  # noqa: E402

try:
    IST = ZoneInfo("Asia/Kolkata")
except Exception:
    IST = timezone(timedelta(hours=5, minutes=30), "IST")
APP_ENV = os.getenv("KISANQ_ENV", "dev").strip().lower()
EKYC_MODE = os.getenv("KISANQ_EKYC_MODE", "demo").strip().lower()
EKYC_SECRET = os.getenv("KISANQ_EKYC_SECRET", "kisanq-demo-ekyc-change-me")
OTP_SECRET = os.getenv("KISANQ_OTP_SECRET", EKYC_SECRET)


def db():
    return get_connection()


def locations_db():
    return get_locations_connection()


def today_str() -> str:
    return datetime.now(IST).date().isoformat()


def now_iso() -> str:
    return datetime.now(IST).isoformat()


def parse_date(value: str) -> date:
    for fmt in ("%Y-%m-%d", "%d %B %Y", "%d %b %Y"):
        try:
            return datetime.strptime(value.strip(), fmt).date()
        except ValueError:
            pass
    raise HTTPException(400, "Invalid date. Use YYYY-MM-DD.")


def canonical_date(value: str) -> str:
    return parse_date(value).isoformat()


def display_date(value: str) -> str:
    try:
        return datetime.strptime(value, "%Y-%m-%d").strftime("%d %B %Y")
    except Exception:
        return value


def hash_otp(otp: str) -> str:
    return hmac.new(OTP_SECRET.encode("utf-8"), otp.encode("utf-8"), hashlib.sha256).hexdigest()


def verify_otp_hash(otp: str, stored_hash: str) -> bool:
    return secrets.compare_digest(hash_otp(otp), stored_hash)


def normalise_aadhaar(value: str) -> str:
    return "".join(ch for ch in (value or "") if ch.isdigit())


def aadhaar_ref(aadhaar: str) -> str:
    return hmac.new(EKYC_SECRET.encode("utf-8"), aadhaar.encode("utf-8"), hashlib.sha256).hexdigest()


def mask_aadhaar(aadhaar: str) -> str:
    return "XXXX-XXXX-" + aadhaar[-4:]


def get_setting(conn, key: str, default=None):
    row = conn.execute("SELECT value FROM system_settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(conn, key: str, value) -> None:
    conn.execute(
        "INSERT INTO system_settings(key,value,updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
        (key, str(value), now_iso()),
    )


def audit(conn, actor_id, role, action, entity, entity_id, old="", new="", centre="") -> None:
    conn.execute(
        """INSERT INTO audit_logs
        (actor_id,actor_role,action,entity,entity_id,old_value,new_value,centre_code,created_at)
        VALUES (?,?,?,?,?,?,?,?,?)""",
        (actor_id, role, action, entity, str(entity_id), str(old), str(new), centre, now_iso()),
    )


def get_farmer(conn, farmer_id: str) -> dict:
    row = conn.execute("SELECT * FROM farmers WHERE farmer_id=? AND active=1", (farmer_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Farmer not found")
    return dict(row)


def get_staff(conn, staff_id: str) -> dict:
    row = conn.execute("SELECT * FROM staff_users WHERE staff_id=? AND active=1", (staff_id,)).fetchone()
    if not row:
        raise HTTPException(401, "Invalid or inactive staff account")
    return dict(row)


def get_admin(conn, admin_id: str) -> dict:
    row = conn.execute("SELECT * FROM admin_users WHERE admin_id=? AND active=1", (admin_id,)).fetchone()
    if not row:
        raise HTTPException(403, "Unauthorized admin account")
    return dict(row)


def get_centre(conn, code: str) -> dict:
    row = conn.execute("SELECT * FROM centres WHERE centre_code=? AND active=1", (code,)).fetchone()
    if not row:
        raise HTTPException(404, "Procurement centre not found")
    return dict(row)


def normalize_centre_code(conn, value: str) -> str:
    value = value.strip()
    row = conn.execute(
        """SELECT centre_code FROM centres
           WHERE lower(centre_code)=lower(?)
              OR lower(name)=lower(?)
              OR lower(village)=lower(?)
              OR lower(name) LIKE lower(?)""",
        (value, value, value, f"%{value}%"),
    ).fetchone()
    if not row:
        raise HTTPException(404, "Procurement centre not found")
    return row["centre_code"]


def is_holiday(conn, booking_date: str) -> tuple[bool, str]:
    row = conn.execute("SELECT reason FROM holidays WHERE holiday_date=?", (booking_date,)).fetchone()
    if row:
        return True, row["reason"] or "Declared holiday"
    legacy_holiday = (get_setting(conn, "holiday", "") or "").strip()
    if legacy_holiday == booking_date:
        return True, "Declared procurement holiday"
    return False, ""


def centre_capacity(conn, code: str, booking_date: str) -> tuple[float, bool]:
    centre = get_centre(conn, code)
    override = conn.execute(
        "SELECT capacity_override, open FROM centre_dates WHERE centre_code=? AND booking_date=?",
        (code, booking_date),
    ).fetchone()
    if override:
        if not override["open"]:
            return 0.0, False
        capacity = override["capacity_override"] if override["capacity_override"] is not None else centre["daily_capacity"]
    else:
        capacity = centre["daily_capacity"]
    return float(capacity), True


def scheduled_quantity(conn, code: str, booking_date: str) -> float:
    row = conn.execute(
        """SELECT COALESCE(SUM(quantity),0) q FROM bookings
           WHERE centre_code=? AND booking_date=? AND status NOT IN ('Cancelled','No Show')""",
        (code, booking_date),
    ).fetchone()
    return float(row["q"])


def procured_quantity(conn, code: str, booking_date: str) -> float:
    row = conn.execute(
        """SELECT COALESCE(SUM(accepted_quantity),0) q FROM bookings
           WHERE centre_code=? AND booking_date=? AND procurement_status='Procurement Completed'""",
        (code, booking_date),
    ).fetchone()
    return float(row["q"])


def queue_count(conn, code: str, booking_date: str) -> int:
    row = conn.execute(
        """SELECT COUNT(*) c FROM bookings
           WHERE centre_code=? AND booking_date=?
           AND status NOT IN ('Cancelled','No Show')
           AND procurement_status NOT IN ('Procurement Completed','Rejected')""",
        (code, booking_date),
    ).fetchone()
    return int(row["c"])


def estimated_wait(conn, code: str, booking_date: str) -> int:
    centre = get_centre(conn, code)
    q = queue_count(conn, code, booking_date)
    processing = max(float(centre["processing_capacity"]), 1.0)
    return int(math.ceil((q / processing) * 60))


def load_status(booked: float, capacity: float) -> str:
    if capacity <= 0:
        return "Unavailable"
    pct = booked / capacity * 100
    if pct >= 100:
        return "Full"
    if pct >= 90:
        return "Overloaded"
    if pct >= 70:
        return "High Load"
    return "Healthy"


def accepted_crop(centre: dict, crop: str) -> bool:
    accepted = [x.strip().title() for x in (centre.get("accepted_crops") or "").split(",") if x.strip()]
    return not accepted or crop.strip().title() in accepted


def active_rule(conn, crop: str, when: str) -> dict | None:
    row = conn.execute(
        """SELECT * FROM eligibility_rules
           WHERE lower(crop)=lower(?) AND active=1
           AND start_date<=? AND end_date>=?
           ORDER BY rule_id DESC LIMIT 1""",
        (crop, when, when),
    ).fetchone()
    return dict(row) if row else None


def already_procured_for_crop(conn, farmer_id: str, crop: str) -> float:
    """Sum both completed accepted quantity and active scheduled quantity for this crop."""
    row = conn.execute(
        """SELECT COALESCE(SUM(
               CASE
                   WHEN procurement_status='Procurement Completed' THEN accepted_quantity
                   WHEN status NOT IN ('Cancelled','No Show','Completed')
                        AND procurement_status NOT IN ('Cancelled','No Show','Rejected','Procurement Completed')
                       THEN quantity
                   ELSE 0
               END
           ), 0) q
           FROM bookings
           WHERE farmer_id=? AND lower(crop)=lower(?)""",
        (farmer_id, crop),
    ).fetchone()
    return float(row["q"])


def eligibility_calc(conn, farmer_id: str, crop: str, when: str | None = None, land_area: float | None = None) -> dict:
    farmer = get_farmer(conn, farmer_id)
    when = when or today_str()
    try:
        when = canonical_date(when)
    except Exception:
        when = today_str()
    crop = crop.strip().title()

    if land_area is None:
        survey = conn.execute(
            "SELECT land_area FROM surveys WHERE farmer_id=? AND lower(crop)=lower(?) ORDER BY created_at DESC LIMIT 1",
            (farmer_id, crop),
        ).fetchone()
        land_area = float(survey["land_area"]) if survey else 0.0
    else:
        land_area = float(land_area)

    already = already_procured_for_crop(conn, farmer_id, crop)
    rule = active_rule(conn, crop, when)

    if not rule:
        # Respect admin deactivation: if rules exist for this crop and all are inactive, do not bypass.
        total_rules = conn.execute(
            "SELECT COUNT(*) FROM eligibility_rules WHERE lower(crop)=lower(?)", (crop,)
        ).fetchone()[0]
        latest_active = conn.execute(
            "SELECT * FROM eligibility_rules WHERE lower(crop)=lower(?) AND active=1 ORDER BY rule_id DESC LIMIT 1",
            (crop,),
        ).fetchone()
        if total_rules > 0 and not latest_active:
            return {
                "farmer_id": farmer_id,
                "farmer_name": farmer["name"],
                "crop": crop,
                "land_area": land_area,
                "applicable_eligibility": 0,
                "applicable_limit": 0,
                "per_acre_limit": 0,
                "already_procured": already,
                "remaining_eligibility": 0,
                "eligible": False,
                "status": "NOT ELIGIBLE",
                "reason": f"Eligibility rule for {crop} is currently inactive.",
                "season": None,
                "procurement_date": when,
                "unit": "Quintals",
            }
        rule = dict(latest_active) if latest_active else None

    default_per_acre = {"Paddy": 20.0, "Ragi": 15.0, "Maize": 18.0, "Wheat": 20.0}
    per_acre = float(rule["max_quantity"]) if rule else default_per_acre.get(crop, 0.0)
    if per_acre <= 0:
        return {
            "farmer_id": farmer_id,
            "farmer_name": farmer["name"],
            "crop": crop,
            "land_area": land_area,
            "applicable_eligibility": 0,
            "applicable_limit": 0,
            "per_acre_limit": 0,
            "already_procured": already,
            "remaining_eligibility": 0,
            "eligible": False,
            "status": "NOT ELIGIBLE",
            "reason": f"No per-acre eligibility limit is configured for {crop}.",
            "season": None,
            "procurement_date": when,
            "unit": "Quintals",
        }

    gross_limit = round(per_acre * max(land_area, 0), 2)
    remaining = round(max(gross_limit - already, 0), 2)
    return {
        "farmer_id": farmer_id,
        "farmer_name": farmer["name"],
        "crop": crop,
        "season": rule["season"] if rule else "Default",
        "land_area": land_area,
        "applicable_eligibility": gross_limit,
        "applicable_limit": gross_limit,
        "per_acre_limit": per_acre,
        "already_procured": already,
        "remaining_eligibility": remaining,
        "eligible": remaining > 0,
        "status": "ELIGIBLE" if remaining > 0 else "NOT ELIGIBLE",
        "reason": (rule["reason"] if rule and remaining <= 0 else ""),
        "rule_id": rule["rule_id"] if rule else None,
        "procurement_date": when,
        "unit": "Quintals",
    }


def release_booking_vehicles(conn, token: str, reason_status: str = "Released") -> int:
    """Release any vehicles currently allotted to a procurement booking token."""
    allotted = rows(
        conn.execute(
            "SELECT vehicle_booking_id, vehicle_id FROM vehicle_bookings WHERE booking_token=? AND status='Allotted'",
            (token,),
        )
    )
    if not allotted:
        return 0
    now = now_iso()
    for vb in allotted:
        conn.execute(
            "UPDATE vehicle_bookings SET status=?, released_at=? WHERE vehicle_booking_id=?",
            (reason_status, now, vb["vehicle_booking_id"]),
        )
        if vb.get("vehicle_id"):
            conn.execute("UPDATE vehicles SET available=1 WHERE vehicle_id=?", (vb["vehicle_id"],))
    return len(allotted)


def send_sms_via_twilio(to_number: str, message: str) -> dict:
    sid = os.getenv("TWILIO_ACCOUNT_SID", "").strip()
    auth = os.getenv("TWILIO_AUTH_TOKEN", "").strip()
    from_number = os.getenv("TWILIO_FROM_NUMBER", "").strip()
    if not sid or not auth or not from_number:
        raise HTTPException(
            503,
            "SMS service is not configured. Add TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN and TWILIO_FROM_NUMBER.",
        )

    payload = urllib.parse.urlencode({"To": to_number, "From": from_number, "Body": message}).encode("utf-8")
    request = urllib.request.Request(
        f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
        data=payload,
        method="POST",
        headers={
            "Authorization": "Basic " + base64.b64encode(f"{sid}:{auth}".encode()).decode(),
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception as exc:
        detail = getattr(exc, "read", lambda: b"")()
        try:
            detail_text = detail.decode("utf-8") if detail else str(exc)
        except Exception:
            detail_text = str(exc)
        raise HTTPException(502, f"SMS provider failed: {detail_text[:300]}")


_WEATHER_CACHE: dict[str, tuple[datetime, dict]] = {}
_WMO_WEATHER_MAP = {
    0: ("Clear Sky", "☀️", False),
    1: ("Mainly Clear", "🌤️", False),
    2: ("Partly Cloudy", "⛅", False),
    3: ("Overcast", "☁️", False),
    45: ("Foggy", "🌫️", False),
    48: ("Dense Fog", "🌫️", False),
    51: ("Light Drizzle", "🌦️", True),
    53: ("Drizzle", "🌦️", True),
    55: ("Heavy Drizzle", "🌧️", True),
    61: ("Light Rain", "🌧️", True),
    63: ("Moderate Rain", "🌧️", True),
    65: ("Heavy Rain", "⛈️", True),
    80: ("Rain Showers", "🌦️", True),
    81: ("Moderate Showers", "🌧️", True),
    82: ("Heavy Showers", "⛈️", True),
    95: ("Thunderstorm", "⛈️", True),
    96: ("Thunderstorm & Hail", "⛈️", True),
    99: ("Severe Storm", "⛈️", True),
}


def fetch_open_meteo_weather(latitude: float, longitude: float) -> dict:
    """Fetch free live weather and rain probability from Open-Meteo (no API key required)."""
    lat = round(float(latitude or 14.25), 3)
    lon = round(float(longitude or 75.93), 3)
    cache_key = f"{lat},{lon}"
    now = datetime.now(IST)
    cached = _WEATHER_CACHE.get(cache_key)
    if cached and (now - cached[0]) < timedelta(minutes=15):
        return cached[1]

    url = (
        f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
        "&current=temperature_2m,relative_humidity_2m,precipitation,rain,weather_code,wind_speed_10m"
        "&hourly=precipitation_probability&forecast_days=1&timezone=Asia%2FKolkata"
    )
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "KisanQ/2.0"})
        with urllib.request.urlopen(req, timeout=6) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        current = payload.get("current") or {}
        hourly_probs = (payload.get("hourly") or {}).get("precipitation_probability") or []
        hour_idx = min(now.hour, max(len(hourly_probs) - 1, 0))
        rain_prob = int(hourly_probs[hour_idx] or 0) if hourly_probs else 0
        code = int(current.get("weather_code") or 0)
        label, icon, code_rain = _WMO_WEATHER_MAP.get(code, ("Fair Weather", "🌤️", False))
        precip_mm = float(current.get("precipitation") or current.get("rain") or 0)
        rain_alert = code_rain or precip_mm > 0.2 or rain_prob >= 50
        result = {
            "available": True,
            "source": "Open-Meteo (Free Live Weather)",
            "temperature_c": round(float(current.get("temperature_2m") or 0), 1),
            "humidity_pct": int(current.get("relative_humidity_2m") or 0),
            "wind_kmh": round(float(current.get("wind_speed_10m") or 0), 1),
            "rain_probability": rain_prob,
            "precipitation_mm": round(precip_mm, 1),
            "condition": label,
            "icon": icon,
            "rain_alert": rain_alert,
            "advice": (
                "Cover grain bags with waterproof tarpaulin before transport."
                if rain_alert
                else "Dry weather conditions — suitable for crop transport and open weighing."
            ),
            "fetched_at": now.strftime("%H:%M IST"),
        }
        _WEATHER_CACHE[cache_key] = (now, result)
        return result
    except Exception:
        return {
            "available": False,
            "source": "Open-Meteo (Offline fallback)",
            "temperature_c": None,
            "humidity_pct": None,
            "wind_kmh": None,
            "rain_probability": 0,
            "precipitation_mm": 0,
            "condition": "Weather Check Unavailable",
            "icon": "🌤️",
            "rain_alert": False,
            "advice": "Live weather feed is temporarily unreachable; check local forecast before dispatch.",
            "fetched_at": now.strftime("%H:%M IST"),
        }


def _normalise_india_whatsapp(mobile: str) -> str:
    digits = "".join(ch for ch in str(mobile or "") if ch.isdigit())
    if len(digits) == 10:
        return f"91{digits}"
    if len(digits) == 11 and digits.startswith("0"):
        return f"91{digits[1:]}"
    return digits


def build_whatsapp_link(mobile: str, message: str) -> str:
    """Build a 100% free click-to-chat wa.me URL (works without any API key)."""
    wa_num = _normalise_india_whatsapp(mobile)
    return f"https://wa.me/{wa_num}?text={urllib.parse.quote(message)}"


def send_whatsapp_via_meta(to_number: str, message: str) -> dict:
    """Send WhatsApp text via Meta Cloud API when free sandbox/live token is configured."""
    token = os.getenv("WHATSAPP_ACCESS_TOKEN", "").strip()
    phone_id = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "").strip()
    wa_link = build_whatsapp_link(to_number, message)
    if not token or not phone_id:
        return {"sent": False, "mode": "free_click_to_chat", "wa_link": wa_link, "message_id": ""}

    wa_num = _normalise_india_whatsapp(to_number)
    body = json.dumps(
        {
            "messaging_product": "whatsapp",
            "to": wa_num,
            "type": "text",
            "text": {"preview_url": False, "body": message},
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"https://graph.facebook.com/v20.0/{phone_id}/messages",
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        msg_id = ((data.get("messages") or [{}])[0]).get("id") or ""
        return {"sent": True, "mode": "meta_cloud_api", "wa_link": wa_link, "message_id": msg_id}
    except Exception as exc:
        detail = getattr(exc, "read", lambda: b"")()
        try:
            detail_text = detail.decode("utf-8") if detail else str(exc)
        except Exception:
            detail_text = str(exc)
        raise HTTPException(502, f"Meta WhatsApp Cloud API failed: {detail_text[:300]}")


def sync_agmarknet_mandi_prices(conn, crops_list: list[str]) -> dict:
    """Optionally sync free Indian mandi prices from data.gov.in Agmarknet API when DATA_GOV_API_KEY is set."""
    api_key = os.getenv("DATA_GOV_API_KEY", "").strip()
    if not api_key:
        return {
            "configured": False,
            "updated": 0,
            "message": "Add free DATA_GOV_API_KEY from data.gov.in in backend/.env to sync live Agmarknet mandi rates.",
        }

    # Agmarknet Current Daily Price dataset on data.gov.in
    url = (
        "https://api.data.gov.in/resource/9ef84268-d588-465a-a308-a864a43d0070"
        f"?api-key={urllib.parse.quote(api_key)}&format=json&limit=250"
    )
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "KisanQ/2.0"})
        with urllib.request.urlopen(req, timeout=12) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        raise HTTPException(502, f"Agmarknet data.gov.in sync failed: {str(exc)[:220]}")

    records = payload.get("records") or []
    crop_lookup = {c.lower(): c for c in crops_list}
    updated_crops = []
    now = now_iso()

    for crop_low, crop_name in crop_lookup.items():
        base_token = crop_low.split("(")[0].strip()
        matches = []
        for rec in records:
            comm = str(rec.get("commodity") or "").strip().lower()
            if not comm:
                continue
            if base_token in comm or comm in base_token:
                try:
                    modal = float(rec.get("modal_price") or 0)
                    if modal > 0:
                        matches.append(modal)
                except (TypeError, ValueError):
                    pass
        if matches:
            avg_modal = round(sum(matches) / len(matches))
            existing = conn.execute("SELECT rate_per_q FROM crop_rates WHERE lower(crop)=lower(?)", (crop_name,)).fetchone()
            gov_rate = float(existing["rate_per_q"]) if existing else avg_modal
            conn.execute(
                """INSERT INTO crop_rates(crop,rate_per_q,market_rate_per_q,updated_at) VALUES(?,?,?,?)
                   ON CONFLICT(crop) DO UPDATE SET
                     market_rate_per_q=excluded.market_rate_per_q,
                     updated_at=excluded.updated_at""",
                (crop_name, gov_rate, avg_modal, now),
            )
            updated_crops.append({"crop": crop_name, "market_rate_per_q": avg_modal})

    return {
        "configured": True,
        "updated": len(updated_crops),
        "crops": updated_crops,
        "records_scanned": len(records),
    }


LOCATION_DATA = {
    "Karnataka": {
        "Davanagere": {
            "Channagiri": ["Honnur", "Channagiri", "Santebennur"],
            "Harihar": ["Harihar", "Kondajji"],
            "Davanagere": ["Davanagere", "Kakkaragol"],
        },
        "Vijayanagara": {
            "Harapanahalli": ["Harapanahalli", "Teligi", "Huvina Hadagali"],
        },
        "Haveri": {
            "Haveri": ["Haveri", "Agalur"],
            "Byadgi": ["Byadgi", "Motebennur"],
        },
        "Shivamogga": {
            "Shivamogga": ["Shivamogga", "Holehonnur"],
            "Sagara": ["Sagara", "Talaguppa"],
        },
    }
}

PROCUREMENT_STATUS_STEPS = [
    "Slot Booked",
    "Farmer Arrived",
    "Verification",
    "Weighing",
    "Quality Check",
    "Accepted / Partial / Rejected",
    "Procurement Completed",
    "Payment",
]


def build_status_steps(current: str) -> list[dict]:
    """Return the 8-stage procurement timeline with completed/current/pending markers."""
    index = PROCUREMENT_STATUS_STEPS.index(current) if current in PROCUREMENT_STATUS_STEPS else 0
    result = []
    for i, title in enumerate(PROCUREMENT_STATUS_STEPS):
        if i < index:
            s = "completed"
        elif i == index:
            s = "current"
        else:
            s = "pending"
        result.append({"step": i + 1, "title": title, "status": s})
    return result


# ============================================================
# REQUEST MODELS
# ============================================================


class FarmerLoginRequest(BaseModel):
    farmer_id: str
    pin: str


class StaffLoginRequest(BaseModel):
    staff_id: str
    pin: str


class AdminLoginRequest(BaseModel):
    admin_id: str
    pin: str


class SendOTPRequest(BaseModel):
    mobile: str


class VerifyOTPRequest(BaseModel):
    mobile: str
    otp: str


class FarmerEKYCStartRequest(BaseModel):
    aadhaar_number: str
    mobile: str
    consent: bool


class FarmerEKYCVerifyRequest(BaseModel):
    transaction_id: str
    otp: str


class FarmerRegisterRequest(BaseModel):
    transaction_id: str
    name: str
    mobile: str
    pin: str
    confirm_pin: str


class SurveyRequest(BaseModel):
    farmer_id: str
    crop: str
    survey_number: str
    land_area: float = 1


class EligibilityRequest(BaseModel):
    farmer_id: str
    crop: str
    survey_number: str
    land_area: float = Field(gt=0)
    procurement_date: Optional[str] = None


class EligibilityCheckRequest(BaseModel):
    farmer_id: str
    crop: str
    requested_quantity: float = Field(gt=0)
    survey_number: Optional[str] = None


class BookingRequest(BaseModel):
    farmer_id: str
    centre: str
    crop: str
    date: str
    slot: str
    quantity: float = Field(gt=0)


class VehicleBookingRequest(BaseModel):
    farmer_id: str
    distance: float = Field(gt=0, lt=50)
    quantity_q: float = Field(gt=0)
    centre_code: Optional[str] = None
    farmer_latitude: Optional[float] = None
    farmer_longitude: Optional[float] = None


class VehicleCreateRequest(BaseModel):
    admin_id: Optional[str] = None
    vehicle_number: str
    max_load_q: float = Field(gt=0)
    rate_per_km: float = Field(gt=0)
    available: bool = True


class ResetOperationalRequest(BaseModel):
    admin_id: Optional[str] = None


class StaffVehicleCreateRequest(BaseModel):
    staff_id: Optional[str] = None
    vehicle_number: str
    max_load_q: float = Field(gt=0)
    rate_per_km: float = Field(gt=0)
    available: bool = True


class StaffCreateRequest(BaseModel):
    admin_id: Optional[str] = None
    staff_id: str
    name: str
    pin: str = Field(min_length=4)
    centre: str
    active: bool = True


class AdminCreateRequest(BaseModel):
    admin_id: Optional[str] = None
    new_admin_id: str
    name: str
    pin: str = Field(min_length=4)
    active: bool = True


class DelayRequest(BaseModel):
    farmer_id: str
    token: str
    delay: str


class NoShowRequest(BaseModel):
    farmer_id: str
    token: str
    action: str


class RescheduleRequest(BaseModel):
    farmer_id: str
    token: str
    slot: str


class WeighingRequest(BaseModel):
    staff_id: Optional[str] = None
    token: str
    weighed_quantity: float = Field(ge=0)


class QualityRequest(BaseModel):
    staff_id: Optional[str] = None
    token: str
    quality_status: str
    moisture: Optional[float] = None
    grade: str = ""
    accepted_quantity: Optional[float] = None
    reason: str = ""


class CapacityUpdateRequest(BaseModel):
    staff_id: Optional[str] = None
    centre_code: str
    capacity: float = Field(gt=0)
    processing_capacity: Optional[float] = None


class SlotUpdateRequest(BaseModel):
    staff_id: Optional[str] = None
    centre_code: str
    slot: str
    active: bool


class SlotCreateRequest(BaseModel):
    slot_label: str
    start_time: str
    end_time: str


class DisruptionRequest(BaseModel):
    staff_id: Optional[str] = None
    centre_code: str
    reason: str
    message: str = ""


class BookingStatusRequest(BaseModel):
    staff_id: Optional[str] = None
    token: str
    action: str


class StaffDelayRequest(BaseModel):
    staff_id: Optional[str] = None
    token: str
    action: str


class StaffSMSRequest(BaseModel):
    staff_id: Optional[str] = None
    token: str
    message: Optional[str] = None


class StaffNoShowRequest(BaseModel):
    staff_id: Optional[str] = None
    token: str


class RuleRequest(BaseModel):
    admin_id: Optional[str] = None
    crop: str
    season: str
    start_date: str
    end_date: str
    max_quantity: float = Field(gt=0)
    active: bool = True
    reason: str = ""


class CropRequest(BaseModel):
    admin_id: Optional[str] = None
    name: str
    active: bool = True


class CropRateRequest(BaseModel):
    admin_id: Optional[str] = None
    crop: str
    rate_per_q: float = Field(gt=0)
    market_rate_per_q: Optional[float] = Field(default=None, ge=0)


class CentreRequest(BaseModel):
    admin_id: Optional[str] = None
    centre_code: str
    name: str
    state: str = "Karnataka"
    district: str = ""
    taluka: str = ""
    village: str = ""
    latitude: float = 0
    longitude: float = 0
    daily_capacity: float = Field(gt=0)
    processing_capacity: float = Field(gt=0)
    operating_start: str = "09:00"
    operating_end: str = "17:00"
    status: str = "Open"
    active: bool = True
    accepted_crops: str = ""


class AnnouncementRequest(BaseModel):
    admin_id: Optional[str] = None
    title: str
    message: str
    audience: str = "all"
    active: bool = True


class CropStatusRequest(BaseModel):
    admin_id: Optional[str] = None
    active: bool


class UserStatusBody(BaseModel):
    active: bool


class ScheduleRequest(BaseModel):
    admin_id: Optional[str] = None
    start_date: str
    end_date: str
    booking_open_days: int = Field(ge=0, le=30)
    operating_start: str = "09:00"
    operating_end: str = "17:00"
    holiday: Optional[str] = None
    procurement_active: bool = True


class HolidayRequest(BaseModel):
    holiday_date: str
    reason: str = "Declared procurement holiday"


class CentreUpdateRequest(BaseModel):
    staff_id: Optional[str] = None
    title: str
    message: str


class ProcurementToggleRequest(BaseModel):
    admin_id: Optional[str] = None
    active: bool


class FarmerProfileUpdateRequest(BaseModel):
    name: str
    mobile: str
    state: Optional[str] = ""
    district: Optional[str] = ""
    taluka: Optional[str] = ""
    village: Optional[str] = ""
    bank_account_name: Optional[str] = ""
    bank_account_number: Optional[str] = ""
    bank_ifsc: Optional[str] = ""
    bank_name: Optional[str] = ""
    upi_id: Optional[str] = ""


class FarmerChangePinRequest(BaseModel):
    old_pin: str
    new_pin: str
    confirm_pin: str


class FarmerRekycStartRequest(BaseModel):
    aadhaar_number: str
    mobile: str
    consent: bool = False


class FarmerRekycVerifyRequest(BaseModel):
    transaction_id: str
    otp: str


class CentreDateOverrideRequest(BaseModel):
    centre_code: str
    booking_date: str
    capacity_override: Optional[float] = None
    open: bool = True


class FarmerForgotPinRequest(BaseModel):
    mobile: str
    otp: str
    new_pin: str
    confirm_pin: str


class StaffUpdateRequest(BaseModel):
    admin_id: Optional[str] = None
    name: str
    centre: str
    pin: Optional[str] = None


class AdminUpdateRequest(BaseModel):
    admin_id: Optional[str] = None
    name: str
    pin: Optional[str] = None

