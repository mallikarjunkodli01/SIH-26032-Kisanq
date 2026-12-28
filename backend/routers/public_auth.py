"""Public catalogue, location, capacity, and authentication routes."""

from __future__ import annotations

from datetime import datetime, timedelta
import math
import secrets
from typing import Optional
import uuid

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from auth import create_access_token
from core import (
    APP_ENV,
    EKYC_MODE,
    IST,
    LOCATION_DATA,
    AdminLoginRequest,
    FarmerEKYCStartRequest,
    FarmerEKYCVerifyRequest,
    FarmerForgotPinRequest,
    FarmerLoginRequest,
    FarmerRegisterRequest,
    SendOTPRequest,
    StaffLoginRequest,
    VerifyOTPRequest,
    aadhaar_ref,
    accepted_crop,
    audit,
    build_status_steps,
    canonical_date,
    centre_capacity,
    db,
    estimated_wait,
    fetch_open_meteo_weather,
    get_centre,
    hash_otp,
    hash_pin,
    is_holiday,
    load_status,
    locations_db,
    mask_aadhaar,
    normalise_aadhaar,
    normalize_centre_code,
    now_iso,
    queue_count,
    rows,
    scheduled_quantity,
    today_str,
    upgrade_pin,
    verify_otp_hash,
    verify_pin,
)

router = APIRouter()


def _new_farmer_id(conn) -> str:
    year = datetime.now(IST).year
    for _ in range(100):
        candidate = f"KQ{year}{secrets.randbelow(10000):04d}"
        if not conn.execute("SELECT 1 FROM farmers WHERE farmer_id=?", (candidate,)).fetchone():
            return candidate
    raise HTTPException(500, "Unable to generate Farmer ID")


def _db_status() -> dict:
    from db import get_db_path

    conn = db()
    try:
        conn.execute("SELECT 1").fetchone()
        farmers = conn.execute("SELECT COUNT(*) FROM farmers").fetchone()[0]
        centres = conn.execute("SELECT COUNT(*) FROM centres").fetchone()[0]
        bookings = conn.execute("SELECT COUNT(*) FROM bookings").fetchone()[0]
        payments = conn.execute("SELECT COUNT(*) FROM payments").fetchone()[0]
        vehicles = conn.execute("SELECT COUNT(*) FROM vehicles").fetchone()[0]
        recent_audit = rows(
            conn.execute(
                "SELECT actor_id, actor_role, action, entity, entity_id, new_value, created_at FROM audit_logs ORDER BY id DESC LIMIT 12"
            )
        )
        return {
            "status": "connected",
            "engine": "SQLite",
            "path": get_db_path(),
            "counts": {
                "farmers": farmers,
                "centres": centres,
                "bookings": bookings,
                "payments": payments,
                "vehicles": vehicles,
            },
            "recent_audit": recent_audit,
        }
    finally:
        conn.close()


@router.get("/monitor/data")
def monitor_data(request: Request):
    db_info = _db_status()
    started = getattr(request.app.state, "start_time", None)
    recent_reqs = list(getattr(request.app.state, "recent_requests", []))
    return {
        "status": "ok",
        "backend": "running",
        "started_at": started.isoformat() if started else "",
        "database": db_info,
        "recent_requests": recent_reqs[:20],
    }


@router.get("/")
def home(request: Request):
    db_info = _db_status()
    accept = (request.headers.get("accept") or "").lower()
    if "text/html" in accept:
        html = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>KisanQ Backend & Database Live Monitor</title>
  <style>
    body { font-family: system-ui, Arial, sans-serif; background: #0f1712; color: #e8f1ea; margin: 0; padding: 24px; }
    .wrap { max-width: 1100px; margin: 0 auto; }
    .top { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; margin-bottom: 20px; }
    .pill { background: #173a21; color: #6ee787; padding: 8px 14px; border-radius: 999px; font-weight: 700; font-size: 14px; }
    .links a { color: #8be29e; margin-left: 14px; text-decoration: none; font-weight: 600; }
    .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; margin-bottom: 20px; }
    .card { background: #18231c; border: 1px solid #283a2e; border-radius: 12px; padding: 14px; }
    .card strong { display: block; font-size: 24px; color: #7ef095; }
    .card small { color: #9db0a2; }
    .panel { background: #18231c; border: 1px solid #283a2e; border-radius: 12px; padding: 16px; margin-bottom: 18px; }
    .panel h3 { margin: 0 0 10px; font-size: 16px; }
    table { width: 100%; border-collapse: collapse; font-size: 13px; }
    th, td { text-align: left; padding: 8px; border-bottom: 1px solid #25342b; }
    th { color: #9db0a2; }
    .ok { color: #6ee787; font-weight: 700; }
    .err { color: #f87171; font-weight: 700; }
    code { background: #101913; padding: 3px 6px; border-radius: 6px; color: #b7f5c5; }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="top">
      <div>
        <h1 style="margin:0;">🌾 KisanQ Backend & Database Live Monitor</h1>
        <small style="color:#9db0a2;">Auto-refreshes every 3 seconds • Active DB: <code id="db-path">...</code></small>
      </div>
      <div>
        <span class="pill" id="live-pill">🟢 Backend & DB Running</span>
        <span class="links">
          <a href="/docs" target="_blank">📘 API Docs (/docs)</a>
          <a href="/health" target="_blank">🩺 Health JSON</a>
        </span>
      </div>
    </div>

    <div class="grid" id="counts-grid"></div>

    <div class="panel">
      <h3>⚡ Important Live Backend Activity (Logins, Bookings, Staff/Admin Actions & Errors)</h3>
      <table>
        <thead><tr><th>Time</th><th>Method</th><th>Endpoint</th><th>Status</th><th>Speed</th></tr></thead>
        <tbody id="req-body"></tbody>
      </table>
    </div>

    <div class="panel">
      <h3>🗄️ Recent Database Activity (audit_logs)</h3>
      <table>
        <thead><tr><th>Actor</th><th>Action</th><th>Entity</th><th>Details</th><th>Time</th></tr></thead>
        <tbody id="audit-body"></tbody>
      </table>
    </div>
  </div>
  <script>
    async function refresh() {
      try {
        const res = await fetch('/monitor/data');
        const d = await res.json();
        document.getElementById('db-path').textContent = d.database.path;
        document.getElementById('live-pill').textContent = '🟢 Backend & DB Running';
        const c = d.database.counts;
        document.getElementById('counts-grid').innerHTML = [
          ['Farmers', c.farmers], ['Centres', c.centres], ['Bookings', c.bookings], ['Payments', c.payments], ['Vehicles', c.vehicles]
        ].map(([k, v]) => `<div class="card"><strong>${v}</strong><small>${k}</small></div>`).join('');
        document.getElementById('req-body').innerHTML = (d.recent_requests || []).map(r =>
          `<tr><td>${r.time}</td><td><code>${r.method}</code></td><td>${r.path}</td><td class="${r.status < 400 ? 'ok' : 'err'}">${r.status}</td><td>${r.ms} ms</td></tr>`
        ).join('') || '<tr><td colspan="5">Waiting for API requests...</td></tr>';
        document.getElementById('audit-body').innerHTML = (d.database.recent_audit || []).map(a =>
          `<tr><td>${a.actor_id} (${a.actor_role})</td><td>${a.action}</td><td>${a.entity}:${a.entity_id}</td><td>${a.new_value}</td><td>${a.created_at}</td></tr>`
        ).join('') || '<tr><td colspan="5">No database activity yet.</td></tr>';
      } catch (e) {
        document.getElementById('live-pill').textContent = '🔴 Disconnected';
      }
    }
    refresh();
    setInterval(refresh, 3000);
  </script>
</body>
</html>"""
        return HTMLResponse(content=html)

    return {
        "message": "Welcome to KisanQ Procurement Coordination System",
        "status": "Backend and Database are running",
        "backend": "running",
        "database": db_info,
        "docs": "/docs",
    }


@router.get("/health")
def health():
    db_info = _db_status()
    return {
        "status": "ok",
        "service": "KisanQ Backend",
        "backend": "running",
        "database": db_info,
    }


# ============================================================
# AUTHENTICATION & REGISTRATION
# ============================================================


@router.post("/send-otp")
def send_otp(request: SendOTPRequest):
    mobile = request.mobile.strip()
    if not mobile.isdigit() or len(mobile) != 10:
        raise HTTPException(400, "Please enter a valid 10-digit mobile number")
    conn = db()
    try:
        farmer = conn.execute("SELECT farmer_id FROM farmers WHERE mobile=? AND active=1", (mobile,)).fetchone()
        if not farmer:
            raise HTTPException(404, "No active farmer found for this mobile number")
        otp = f"{secrets.randbelow(1000000):06d}"
        now = datetime.now(IST)
        expires = (now + timedelta(minutes=5)).isoformat()
        conn.execute(
            """INSERT INTO otp_sessions(mobile, otp_hash, expires_at, created_at)
               VALUES(?,?,?,?)
               ON CONFLICT(mobile) DO UPDATE SET
                 otp_hash=excluded.otp_hash, expires_at=excluded.expires_at, created_at=excluded.created_at""",
            (mobile, hash_otp(otp), expires, now.isoformat()),
        )
        conn.commit()
    finally:
        conn.close()

    resp = {
        "success": True,
        "message": "OTP generated. Connect an SMS provider for real delivery.",
        "mobile": mobile,
    }
    if APP_ENV in ("dev", "demo", "local"):
        resp["demo_otp"] = otp
    return resp


@router.post("/verify-otp")
def verify_otp(request: VerifyOTPRequest):
    mobile = request.mobile.strip()
    otp = request.otp.strip()
    conn = db()
    try:
        entry = conn.execute("SELECT * FROM otp_sessions WHERE mobile=?", (mobile,)).fetchone()
        if not entry:
            raise HTTPException(401, "Invalid or expired OTP")
        if datetime.now(IST) > datetime.fromisoformat(entry["expires_at"]) or not verify_otp_hash(otp, entry["otp_hash"]):
            raise HTTPException(401, "Invalid or expired OTP")
        conn.execute("DELETE FROM otp_sessions WHERE mobile=?", (mobile,))
        row = conn.execute(
            "SELECT farmer_id, name, mobile, aadhaar_masked, kyc_status FROM farmers WHERE mobile=? AND active=1",
            (mobile,),
        ).fetchone()
        conn.commit()
        if not row:
            raise HTTPException(404, "Farmer not found")
        farmer = dict(row)
    finally:
        conn.close()

    token = create_access_token(farmer["farmer_id"], "farmer", {"name": farmer["name"]})
    return {
        "success": True,
        "message": "OTP verified successfully",
        "access_token": token,
        "token_type": "bearer",
        "farmer_id": farmer["farmer_id"],
        "mobile": mobile,
        "farmer": farmer,
    }


@router.post("/farmer/forgot-pin")
def farmer_forgot_pin(request: FarmerForgotPinRequest):
    mobile = (request.mobile or "").strip()
    otp = (request.otp or "").strip()
    new_pin = (request.new_pin or "").strip()
    confirm_pin = (request.confirm_pin or "").strip()

    if not mobile.isdigit() or len(mobile) != 10:
        raise HTTPException(400, "Please enter a valid 10-digit mobile number")
    if not otp.isdigit() or len(otp) != 6:
        raise HTTPException(400, "Please enter the 6-digit OTP")
    if not new_pin.isdigit() or len(new_pin) != 4:
        raise HTTPException(400, "New PIN must be exactly 4 digits")
    if new_pin != confirm_pin:
        raise HTTPException(400, "New PIN and Confirm PIN do not match")

    conn = db()
    try:
        entry = conn.execute("SELECT * FROM otp_sessions WHERE mobile=?", (mobile,)).fetchone()
        if not entry:
            raise HTTPException(401, "Invalid or expired OTP")
        if datetime.now(IST) > datetime.fromisoformat(entry["expires_at"]) or not verify_otp_hash(otp, entry["otp_hash"]):
            raise HTTPException(401, "Invalid or expired OTP")
        row = conn.execute(
            "SELECT farmer_id, active FROM farmers WHERE mobile=?",
            (mobile,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "No farmer account found for this mobile number")
        if not row["active"]:
            raise HTTPException(403, "Farmer account is deactivated. Contact Admin.")
        conn.execute("DELETE FROM otp_sessions WHERE mobile=?", (mobile,))
        conn.execute("UPDATE farmers SET pin=? WHERE farmer_id=?", (hash_pin(new_pin), row["farmer_id"]))
        audit(conn, row["farmer_id"], "farmer", "FORGOT_PIN_RESET", "farmer", row["farmer_id"], "***", "PIN reset via OTP")
        conn.commit()
        return {
            "success": True,
            "message": f"PIN reset successfully for Farmer ID {row['farmer_id']}. You can now log in.",
            "farmer_id": row["farmer_id"],
        }
    finally:
        conn.close()


@router.post("/farmer/ekyc/send-otp")
def farmer_ekyc_send_otp(request: FarmerEKYCStartRequest):
    aadhaar = normalise_aadhaar(request.aadhaar_number)
    mobile = request.mobile.strip()
    if len(aadhaar) != 12:
        raise HTTPException(400, "Please enter a valid 12-digit Aadhaar number")
    if not mobile.isdigit() or len(mobile) != 10:
        raise HTTPException(400, "Please enter a valid 10-digit mobile number")
    if not request.consent:
        raise HTTPException(400, "Aadhaar eKYC consent is required")
    if EKYC_MODE != "demo":
        raise HTTPException(
            501,
            "Real Aadhaar eKYC is not configured. Connect an authorized UIDAI/AUA/KUA/ASA or approved eKYC provider before production use.",
        )

    ref = aadhaar_ref(aadhaar)
    masked = mask_aadhaar(aadhaar)
    transaction_id = f"EKYC-{uuid.uuid4().hex[:16].upper()}"
    otp = f"{secrets.randbelow(1000000):06d}"
    now = datetime.now(IST)
    expires = (now + timedelta(minutes=5)).isoformat()

    conn = db()
    try:
        existing = conn.execute("SELECT farmer_id FROM farmers WHERE aadhaar_ref=? OR mobile=?", (ref, mobile)).fetchone()
        if existing:
            raise HTTPException(
                409,
                "A farmer account already exists for this Aadhaar reference or mobile number. Please use Farmer Login.",
            )
        conn.execute(
            """INSERT INTO ekyc_transactions(
                transaction_id, aadhaar_ref, aadhaar_masked, mobile, otp_hash, verified, verified_at, expires_at, created_at
            ) VALUES (?,?,?,?,?,0,NULL,?,?)""",
            (transaction_id, ref, masked, mobile, hash_otp(otp), expires, now.isoformat()),
        )
        conn.commit()
    finally:
        conn.close()

    resp = {
        "success": True,
        "mode": EKYC_MODE,
        "transaction_id": transaction_id,
        "message": "Demo eKYC OTP generated. Replace demo mode with an authorized provider for real Aadhaar verification.",
        "mobile": mobile,
        "masked_aadhaar": masked,
    }
    if APP_ENV in ("dev", "demo", "local"):
        resp["demo_otp"] = otp
    return resp


@router.post("/farmer/ekyc/verify")
def farmer_ekyc_verify(request: FarmerEKYCVerifyRequest):
    txn_id = request.transaction_id.strip()
    conn = db()
    try:
        txn = conn.execute("SELECT * FROM ekyc_transactions WHERE transaction_id=?", (txn_id,)).fetchone()
        if not txn or datetime.now(IST) > datetime.fromisoformat(txn["expires_at"]):
            raise HTTPException(401, "eKYC transaction is invalid or expired")
        if not verify_otp_hash(request.otp.strip(), txn["otp_hash"]):
            raise HTTPException(401, "Invalid eKYC OTP")
        verified_at = now_iso()
        conn.execute(
            "UPDATE ekyc_transactions SET verified=1, verified_at=? WHERE transaction_id=?",
            (verified_at, txn_id),
        )
        conn.commit()
        mobile = txn["mobile"]
        masked = txn["aadhaar_masked"]
    finally:
        conn.close()

    return {
        "success": True,
        "message": "Aadhaar eKYC verified successfully in demo mode.",
        "transaction_id": txn_id,
        "mobile": mobile,
        "masked_aadhaar": masked,
        "kyc_status": "Verified",
    }


@router.post("/farmer/register")
def farmer_register(request: FarmerRegisterRequest):
    txn_id = request.transaction_id.strip()
    name = " ".join(request.name.strip().split())
    mobile = request.mobile.strip()
    pin = request.pin.strip()
    confirm_pin = request.confirm_pin.strip()
    if len(name) < 2:
        raise HTTPException(400, "Please enter your full name")
    if not mobile.isdigit() or len(mobile) != 10:
        raise HTTPException(400, "Please enter a valid 10-digit mobile number")
    if not pin.isdigit() or len(pin) != 4:
        raise HTTPException(400, "PIN must be exactly 4 digits")
    if pin != confirm_pin:
        raise HTTPException(400, "PIN and Confirm PIN do not match")

    conn = db()
    try:
        txn = conn.execute("SELECT * FROM ekyc_transactions WHERE transaction_id=?", (txn_id,)).fetchone()
        if not txn or not txn["verified"] or datetime.now(IST) > datetime.fromisoformat(txn["expires_at"]):
            raise HTTPException(400, "Complete Aadhaar eKYC verification before registration")
        if mobile != txn["mobile"]:
            raise HTTPException(400, "Mobile number does not match the verified eKYC transaction")

        duplicate = conn.execute(
            "SELECT farmer_id FROM farmers WHERE mobile=? OR aadhaar_ref=?",
            (mobile, txn["aadhaar_ref"]),
        ).fetchone()
        if duplicate:
            raise HTTPException(409, "A farmer account already exists for this mobile number or Aadhaar")

        farmer_id = _new_farmer_id(conn)
        now = now_iso()
        conn.execute(
            """INSERT INTO farmers(
                farmer_id,name,mobile,pin,active,created_at,
                aadhaar_ref,aadhaar_masked,kyc_status,kyc_verified_at,mobile_verified
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                farmer_id,
                name,
                mobile,
                hash_pin(pin),
                1,
                now,
                txn["aadhaar_ref"],
                txn["aadhaar_masked"],
                "Verified",
                txn["verified_at"] or now,
                1,
            ),
        )
        conn.execute("DELETE FROM ekyc_transactions WHERE transaction_id=?", (txn_id,))
        conn.commit()
        masked = txn["aadhaar_masked"]
    finally:
        conn.close()

    return {
        "success": True,
        "message": "Farmer registration completed successfully",
        "farmer": {
            "farmer_id": farmer_id,
            "name": name,
            "mobile": mobile,
            "aadhaar_masked": masked,
            "kyc_status": "Verified",
        },
    }


@router.post("/farmer-login")
def farmer_login(request: FarmerLoginRequest):
    ident = request.farmer_id.strip()
    pin = request.pin.strip()
    conn = db()
    try:
        row = conn.execute(
            "SELECT farmer_id,name,mobile,pin,active,aadhaar_masked,kyc_status FROM farmers WHERE farmer_id=?",
            (ident,),
        ).fetchone()
        if not row or not verify_pin(pin, row["pin"]):
            raise HTTPException(401, "Invalid Farmer ID or PIN")
        if not row["active"]:
            raise HTTPException(403, "Your farmer account is deactivated. Please contact Admin.")
        upgrade_pin(conn, "farmers", "farmer_id", ident, pin, row["pin"])
        conn.commit()
        farmer = {
            "farmer_id": row["farmer_id"],
            "name": row["name"],
            "mobile": row["mobile"],
            "aadhaar_masked": row["aadhaar_masked"] or "",
            "kyc_status": row["kyc_status"] or "Not Verified",
        }
    finally:
        conn.close()

    token = create_access_token(farmer["farmer_id"], "farmer", {"name": farmer["name"]})
    return {
        "success": True,
        "message": "Login successful",
        "role": "farmer",
        "access_token": token,
        "token_type": "bearer",
        "farmer": farmer,
    }


@router.post("/staff-login")
def staff_login(request: StaffLoginRequest):
    ident = request.staff_id.strip()
    pin = request.pin.strip()
    conn = db()
    try:
        row = conn.execute(
            "SELECT staff_id,name,centre,active,pin FROM staff_users WHERE staff_id=?",
            (ident,),
        ).fetchone()
        if not row or not verify_pin(pin, row["pin"]):
            raise HTTPException(401, "Invalid Staff ID or PIN")
        if not row["active"]:
            raise HTTPException(403, "Your staff account is deactivated. Please contact Admin.")
        upgrade_pin(conn, "staff_users", "staff_id", ident, pin, row["pin"])
        conn.commit()
        staff = {
            "staff_id": row["staff_id"],
            "name": row["name"],
            "centre": row["centre"],
            "active": row["active"],
        }
    finally:
        conn.close()

    token = create_access_token(staff["staff_id"], "staff", {"centre": staff["centre"], "name": staff["name"]})
    return {
        "success": True,
        "role": "staff",
        "access_token": token,
        "token_type": "bearer",
        "staff": staff,
    }


@router.post("/admin-login")
def admin_login(request: AdminLoginRequest):
    ident = request.admin_id.strip()
    pin = request.pin.strip()
    conn = db()
    try:
        row = conn.execute(
            "SELECT admin_id,name,is_super_admin,active,pin FROM admin_users WHERE admin_id=?",
            (ident,),
        ).fetchone()
        if not row or not verify_pin(pin, row["pin"]):
            raise HTTPException(401, "Invalid Admin ID or PIN")
        if not row["active"]:
            raise HTTPException(403, "Your admin account is deactivated. Contact the Main Admin (ADMIN001).")
        upgrade_pin(conn, "admin_users", "admin_id", ident, pin, row["pin"])
        conn.commit()
        admin = {
            "admin_id": row["admin_id"],
            "name": row["name"],
            "is_super_admin": bool(row["is_super_admin"]),
            "active": row["active"],
        }
    finally:
        conn.close()

    token = create_access_token(
        admin["admin_id"],
        "admin",
        {"name": admin["name"], "is_super_admin": admin["is_super_admin"]},
    )
    return {
        "success": True,
        "role": "admin",
        "access_token": token,
        "token_type": "bearer",
        "admin": admin,
    }


# ============================================================
# PUBLIC CATALOGUE, LOCATIONS, CENTRES, CAPACITY & SLOTS
# ============================================================


@router.get("/crops")
def public_crops():
    conn = db()
    try:
        result = rows(conn.execute("SELECT name FROM crops WHERE active=1 ORDER BY name"))
        return {"success": True, "crops": [x["name"] for x in result]}
    finally:
        conn.close()


@router.get("/crop-rates")
def public_crop_rates():
    conn = db()
    try:
        result = rows(
            conn.execute(
                """SELECT c.name AS crop,
                          COALESCE(r.rate_per_q, 0) AS rate_per_q,
                          COALESCE(r.market_rate_per_q, 0) AS market_rate_per_q,
                          COALESCE(r.updated_at, c.created_at) AS updated_at
                   FROM crops c
                   LEFT JOIN crop_rates r ON lower(r.crop)=lower(c.name)
                   WHERE c.active=1
                   ORDER BY c.name"""
            )
        )
        return {"success": True, "rates": result}
    finally:
        conn.close()


@router.get("/locations/stats")
def get_location_stats():
    lconn = locations_db()
    if lconn is not None:
        try:
            return {
                "source": "All-India LGD Directory",
                "states": lconn.execute("SELECT COUNT(DISTINCT state) FROM india_locations").fetchone()[0],
                "districts": lconn.execute(
                    "SELECT COUNT(DISTINCT state || '|' || district) FROM india_locations"
                ).fetchone()[0],
                "talukas": lconn.execute(
                    "SELECT COUNT(DISTINCT state || '|' || district || '|' || taluka) FROM india_locations"
                ).fetchone()[0],
                "villages": lconn.execute("SELECT COUNT(*) FROM india_locations").fetchone()[0],
            }
        finally:
            lconn.close()
    states = list(LOCATION_DATA.keys())
    districts = sum(len(v) for v in LOCATION_DATA.values())
    talukas = sum(len(t) for s in LOCATION_DATA.values() for t in s.values())
    villages = sum(len(vs) for s in LOCATION_DATA.values() for d in s.values() for vs in d.values())
    return {"source": "fallback", "states": len(states), "districts": districts, "talukas": talukas, "villages": villages}


@router.get("/locations/states")
def get_states():
    lconn = locations_db()
    if lconn is not None:
        try:
            cur = lconn.execute("SELECT DISTINCT state FROM india_locations ORDER BY state")
            return {"states": [r[0] for r in cur.fetchall()]}
        finally:
            lconn.close()
    return {"states": sorted(LOCATION_DATA.keys())}


@router.get("/locations/districts/{state}")
def get_districts(state: str):
    lconn = locations_db()
    if lconn is not None:
        try:
            cur = lconn.execute(
                "SELECT DISTINCT district FROM india_locations WHERE state=? ORDER BY district",
                (state,),
            )
            items = [r[0] for r in cur.fetchall()]
            if items:
                return {"districts": items}
        finally:
            lconn.close()
    if state in LOCATION_DATA:
        return {"districts": sorted(LOCATION_DATA[state].keys())}
    raise HTTPException(404, "State not found")


@router.get("/locations/talukas/{state}/{district}")
def get_talukas(state: str, district: str):
    lconn = locations_db()
    if lconn is not None:
        try:
            cur = lconn.execute(
                "SELECT DISTINCT taluka FROM india_locations WHERE state=? AND district=? ORDER BY taluka",
                (state, district),
            )
            items = [r[0] for r in cur.fetchall()]
            if items:
                return {"talukas": items}
        finally:
            lconn.close()
    if state in LOCATION_DATA and district in LOCATION_DATA[state]:
        return {"talukas": sorted(LOCATION_DATA[state][district].keys())}
    raise HTTPException(404, "District not found")


@router.get("/locations/villages/{state}/{district}/{taluka}")
def get_villages(state: str, district: str, taluka: str):
    lconn = locations_db()
    if lconn is not None:
        try:
            cur = lconn.execute(
                "SELECT DISTINCT village FROM india_locations WHERE state=? AND district=? AND taluka=? ORDER BY village",
                (state, district, taluka),
            )
            items = [r[0] for r in cur.fetchall()]
            if items:
                return {"villages": items}
        finally:
            lconn.close()
    try:
        return {"villages": sorted(LOCATION_DATA[state][district][taluka])}
    except KeyError as exc:
        raise HTTPException(404, "Taluka not found") from exc


@router.get("/centres")
def get_centres(date: str = Query(default=None)):
    booking_date = canonical_date(date) if date else today_str()
    conn = db()
    try:
        result = {}
        for c in rows(conn.execute("SELECT * FROM centres WHERE active=1 ORDER BY name")):
            cap, open_ = centre_capacity(conn, c["centre_code"], booking_date)
            booked = scheduled_quantity(conn, c["centre_code"], booking_date)
            queue = queue_count(conn, c["centre_code"], booking_date)
            result[c["centre_code"]] = {
                "centre": c["centre_code"],
                "name": c["name"],
                "state": c["state"],
                "district": c["district"],
                "taluka": c["taluka"],
                "village": c["village"],
                "operating_start": c["operating_start"],
                "operating_end": c["operating_end"],
                "capacity": cap,
                "booked": booked,
                "remaining": max(cap - booked, 0),
                "queue": queue,
                "wait": estimated_wait(conn, c["centre_code"], booking_date),
                "distance": 0,
                "crop": c["accepted_crops"].split(",")[0] if c["accepted_crops"] else "",
                "accepted_crops": c["accepted_crops"],
                "status": c["status"] if open_ else "Closed",
                "latitude": c["latitude"],
                "longitude": c["longitude"],
                "load_percentage": round((booked / cap * 100) if cap else 100, 2),
            }
        return result
    finally:
        conn.close()


@router.get("/public/track-token/{token}")
def public_track_token(token: str):
    cleaned = (token or "").strip()
    if not cleaned:
        raise HTTPException(400, "Enter a booking token number")
    conn = db()
    try:
        row = conn.execute(
            """SELECT b.token, b.centre_code, b.crop, b.booking_date, b.slot, b.quantity,
                      b.accepted_quantity, b.queue_position, b.status AS booking_status,
                      b.procurement_status, b.quality_status,
                      c.name AS centre_name, c.state, c.district, c.taluka, c.village,
                      c.latitude, c.longitude, c.operating_start, c.operating_end
               FROM bookings b
               LEFT JOIN centres c ON c.centre_code=b.centre_code
               WHERE UPPER(TRIM(b.token))=UPPER(?)""",
            (cleaned,),
        ).fetchone()
        if not row:
            raise HTTPException(404, f"No slot booking found for token '{cleaned}'")
        b = dict(row)
        pay = conn.execute(
            "SELECT status, amount, reference FROM payments WHERE token=?",
            (b["token"],),
        ).fetchone()
        wait_minutes = (
            0
            if b["procurement_status"] in ("Procurement Completed", "Cancelled", "No Show")
            else estimated_wait(conn, b["centre_code"], b["booking_date"])
        )
        address = ", ".join(p for p in [b.get("village"), b.get("taluka"), b.get("district"), b.get("state")] if p)
        return {
            "success": True,
            "token": b["token"],
            "centre_code": b["centre_code"],
            "centre_name": b.get("centre_name") or b["centre_code"],
            "centre_address": address,
            "operating_hours": f"{b.get('operating_start') or '09:00'} - {b.get('operating_end') or '17:00'}",
            "latitude": b.get("latitude"),
            "longitude": b.get("longitude"),
            "crop": b["crop"],
            "booking_date": b["booking_date"],
            "slot": b["slot"],
            "quantity": b["quantity"],
            "accepted_quantity": b["accepted_quantity"],
            "queue_position": b["queue_position"],
            "estimated_wait_minutes": wait_minutes,
            "booking_status": b["booking_status"],
            "procurement_status": b["procurement_status"],
            "quality_status": b["quality_status"],
            "steps": build_status_steps(b["procurement_status"]),
            "payment_status": pay["status"] if pay else "Pending",
            "payment_amount": pay["amount"] if pay else 0,
            "payment_reference": pay["reference"] if pay else "",
        }
    finally:
        conn.close()


@router.get("/centres/nearby/{village}")
def nearby_centres(
    village: str,
    crop: Optional[str] = None,
    latitude: Optional[float] = None,
    longitude: Optional[float] = None,
):
    conn = db()
    try:
        centres = rows(conn.execute("SELECT * FROM centres WHERE active=1 ORDER BY name"))
        output = []
        today = today_str()
        for c in centres:
            if crop and not accepted_crop(c, crop):
                continue
            booked = scheduled_quantity(conn, c["centre_code"], today)
            cap, open_ = centre_capacity(conn, c["centre_code"], today)
            distance_km = 0.0
            if latitude is not None and longitude is not None and c["latitude"] and c["longitude"]:
                lat1, lon1, lat2, lon2 = map(math.radians, [latitude, longitude, c["latitude"], c["longitude"]])
                a = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
                distance_km = round(6371 * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a)), 2)
            output.append(
                {
                    "name": c["name"],
                    "centre": c["centre_code"],
                    "crop": c["accepted_crops"],
                    "accepted_crops": c["accepted_crops"],
                    "distance_km": distance_km,
                    "status": c["status"] if open_ else "Closed",
                    "remaining_capacity": max(cap - booked, 0),
                    "queue": queue_count(conn, c["centre_code"], today),
                    "wait_minutes": estimated_wait(conn, c["centre_code"], today),
                    "latitude": c["latitude"],
                    "longitude": c["longitude"],
                }
            )
        output.sort(key=lambda x: x["distance_km"])
        return {"village": village, "centres": output}
    finally:
        conn.close()


@router.get("/capacity/{centre}")
def check_capacity(centre: str, date: str, quantity: float):
    booking_date = canonical_date(date)
    conn = db()
    try:
        code = normalize_centre_code(conn, centre)
        cap, open_ = centre_capacity(conn, code, booking_date)
        booked = scheduled_quantity(conn, code, booking_date)
        remaining = max(cap - booked, 0)
        holiday, holiday_reason = is_holiday(conn, booking_date)
        centre_row = get_centre(conn, code)
        centre_open = open_ and not holiday and centre_row["status"] in ("Open", "Limited")
        return {
            "centre": code,
            "date": booking_date,
            "daily_capacity": cap,
            "already_scheduled": booked,
            "requested_quantity": quantity,
            "remaining_before_booking": remaining,
            "remaining_after_booking": max(remaining - quantity, 0),
            "is_holiday": holiday,
            "holiday_reason": holiday_reason,
            "can_book": centre_open and quantity <= remaining,
        }
    finally:
        conn.close()


@router.get("/slots/{centre}")
def get_slots(centre: str, date: Optional[str] = None):
    booking_date = canonical_date(date) if date else today_str()
    conn = db()
    try:
        code = normalize_centre_code(conn, centre)
        cap, open_ = centre_capacity(conn, code, booking_date)
        booked = scheduled_quantity(conn, code, booking_date)
        settings = {r["key"]: r["value"] for r in rows(conn.execute("SELECT key,value FROM system_settings"))}
        centre_row = get_centre(conn, code)
        holiday, holiday_reason = is_holiday(conn, booking_date)

        slot_rows = rows(
            conn.execute(
                "SELECT slot_label,start_time,end_time FROM slots WHERE centre_code=? AND active=1 ORDER BY start_time",
                (code,),
            )
        )
        op_start = centre_row.get("operating_start") or settings.get("operating_start") or "00:00"
        op_end = centre_row.get("operating_end") or settings.get("operating_end") or "23:59"
        slot_rows = [x for x in slot_rows if x["start_time"] >= op_start and x["end_time"] <= op_end]

        centre_open = open_ and not holiday and centre_row["status"] in ("Open", "Limited")
        available = [] if (not centre_open or booked >= cap) else [x["slot_label"] for x in slot_rows]
        return {
            "centre": code,
            "date": booking_date,
            "daily_capacity": cap,
            "already_scheduled": booked,
            "load_percentage": round((booked / cap * 100) if cap else 100, 2),
            "is_holiday": holiday,
            "holiday_reason": holiday_reason,
            "available_slots": available,
        }
    finally:
        conn.close()


@router.get("/settings")
def public_settings():
    conn = db()
    try:
        settings = {r["key"]: r["value"] for r in rows(conn.execute("SELECT key,value FROM system_settings"))}
        return {"success": True, "settings": settings}
    finally:
        conn.close()


@router.get("/holidays")
def public_holidays():
    conn = db()
    try:
        return {"success": True, "holidays": rows(conn.execute("SELECT * FROM holidays ORDER BY holiday_date"))}
    finally:
        conn.close()


@router.get("/system/status")
def system_status():
    conn = db()
    try:
        settings = {r["key"]: r["value"] for r in rows(conn.execute("SELECT key,value FROM system_settings"))}
        return {
            "success": True,
            "procurement_active": settings.get("procurement_active", "1") == "1",
            "settings": settings,
        }
    finally:
        conn.close()


@router.get("/announcements")
def public_announcements(audience: str = "all"):
    conn = db()
    try:
        result = rows(
            conn.execute(
                "SELECT * FROM announcements WHERE active=1 AND (audience='all' OR audience=?) ORDER BY created_at DESC",
                (audience,),
            )
        )
        return {"success": True, "announcements": result}
    finally:
        conn.close()


@router.get("/centre-capacity")
def centre_capacity_dashboard(date: Optional[str] = None):
    booking_date = canonical_date(date) if date else today_str()
    conn = db()
    try:
        result = []
        for c in rows(conn.execute("SELECT * FROM centres WHERE active=1")):
            cap, _ = centre_capacity(conn, c["centre_code"], booking_date)
            booked = scheduled_quantity(conn, c["centre_code"], booking_date)
            result.append(
                {
                    "centre": c["centre_code"],
                    "name": c["name"],
                    "capacity": cap,
                    "booked": booked,
                    "remaining": max(cap - booked, 0),
                    "queue": queue_count(conn, c["centre_code"], booking_date),
                    "wait": estimated_wait(conn, c["centre_code"], booking_date),
                    "status": load_status(booked, cap),
                }
            )
        return {"success": True, "date": booking_date, "centres": result}
    finally:
        conn.close()


@router.get("/updates")
def centre_updates():
    conn = db()
    try:
        updates = rows(
            conn.execute(
                """SELECT d.*, c.name centre_name FROM disruptions d
                   JOIN centres c ON c.centre_code=d.centre_code
                   WHERE d.active=1 ORDER BY d.created_at DESC"""
            )
        )
        published_updates = rows(
            conn.execute(
                """SELECT u.*, c.name centre_name FROM centre_updates u
                   JOIN centres c ON c.centre_code=u.centre_code
                   WHERE u.active=1 ORDER BY u.created_at DESC"""
            )
        )
        alternatives = []
        today = today_str()
        for u in updates:
            for c in rows(conn.execute("SELECT * FROM centres WHERE active=1 AND centre_code<>?", (u["centre_code"],))):
                cap, _ = centre_capacity(conn, c["centre_code"], today)
                booked = scheduled_quantity(conn, c["centre_code"], today)
                if c["status"] == "Open" and cap > booked:
                    alternatives.append(
                        {
                            "centre": c["centre_code"],
                            "name": c["name"],
                            "remaining_capacity": cap - booked,
                            "status": "Available",
                            "crop": c["accepted_crops"],
                        }
                    )
                    break
        return {
            "success": True,
            "updates": updates,
            "centre_updates": published_updates,
            "suggested_alternatives": alternatives,
        }
    finally:
        conn.close()


@router.get("/weather/centre/{centre_code}")
def get_centre_weather(centre_code: str):
    """Return free live weather and rain risk alert for a procurement centre via Open-Meteo."""
    code = normalize_centre_code(centre_code)
    conn = db()
    try:
        centre = get_centre(conn, code)
        weather = fetch_open_meteo_weather(centre.get("latitude") or 14.25, centre.get("longitude") or 75.93)
        return {
            "success": True,
            "centre_code": centre["centre_code"],
            "centre_name": centre["name"],
            **weather,
        }
    finally:
        conn.close()

