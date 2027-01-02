"""Admin / Government control routes: overview, rules, crops, centres, payments, users, analytics."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Optional
import uuid

from fastapi import APIRouter, Body, Depends, HTTPException, Query

from auth import require_role
from core import (
    INDIAN_CROP_CATALOG,
    AdminCreateRequest,
    AdminUpdateRequest,
    AnnouncementRequest,
    CentreDateOverrideRequest,
    CentreRequest,
    CropRateRequest,
    CropRequest,
    CropStatusRequest,
    HolidayRequest,
    ProcurementToggleRequest,
    ResetOperationalRequest,
    RuleRequest,
    ScheduleRequest,
    StaffCreateRequest,
    StaffUpdateRequest,
    UserStatusBody,
    VehicleCreateRequest,
    audit,
    canonical_date,
    centre_capacity,
    db,
    ensure_default_slots,
    estimated_wait,
    get_admin,
    get_setting,
    hash_pin,
    normalize_centre_code,
    now_iso,
    parse_date,
    procured_quantity,
    queue_count,
    rows,
    scheduled_quantity,
    set_setting,
    sync_agmarknet_mandi_prices,
    today_str,
)

router = APIRouter()


def _resolve_admin(conn, claims: dict, requested_admin_id: Optional[str] = None) -> dict:
    aid = claims.get("sub")
    if requested_admin_id and requested_admin_id != aid:
        raise HTTPException(403, "Admin identity mismatch")
    return get_admin(conn, requested_admin_id or aid)


# ============================================================
# DASHBOARD, ANALYTICS, AUDIT & ALERTS
# ============================================================


@router.get("/admin/dashboard/{admin_id}")
def admin_dashboard(
    admin_id: str,
    date: Optional[str] = None,
    claims: dict = Depends(require_role("admin")),
):
    booking_date = canonical_date(date) if date else today_str()
    conn = db()
    try:
        admin = _resolve_admin(conn, claims, admin_id)
        farmers = conn.execute("SELECT COUNT(*) c FROM farmers WHERE active=1").fetchone()["c"]
        centres = conn.execute("SELECT COUNT(*) c FROM centres WHERE active=1").fetchone()["c"]
        bookings_count = conn.execute("SELECT COUNT(*) c FROM bookings").fetchone()["c"]
        vehicles = conn.execute("SELECT COUNT(*) c FROM vehicles").fetchone()["c"]
        capacity = scheduled = procured = waiting = 0.0
        centre_summary = []

        for c in rows(conn.execute("SELECT * FROM centres WHERE active=1 ORDER BY name")):
            cap, open_ = centre_capacity(conn, c["centre_code"], booking_date)
            sch = scheduled_quantity(conn, c["centre_code"], booking_date)
            pro = procured_quantity(conn, c["centre_code"], booking_date)
            wait = queue_count(conn, c["centre_code"], booking_date)
            capacity += cap
            scheduled += sch
            procured += pro
            waiting += wait
            centre_summary.append(
                {
                    "centre": c["centre_code"],
                    "name": c["name"],
                    "capacity": cap,
                    "scheduled": sch,
                    "booked": sch,
                    "procured": pro,
                    "remaining": max(cap - sch, 0),
                    "queue": wait,
                    "status": c["status"] if open_ else "Closed",
                    "utilization": round(sch / cap * 100, 2) if cap else 100,
                }
            )

        no_shows = conn.execute("SELECT COUNT(*) c FROM bookings WHERE booking_date=? AND status='No Show'", (booking_date,)).fetchone()["c"]
        delayed = conn.execute(
            "SELECT COUNT(*) c FROM delays d JOIN bookings b ON b.token=d.token WHERE b.booking_date=? AND d.status='Reported'",
            (booking_date,),
        ).fetchone()["c"]
        payment_processing = conn.execute("SELECT COUNT(*) c FROM payments WHERE status='Processing'").fetchone()["c"]
        active_rules = conn.execute("SELECT COUNT(*) c FROM eligibility_rules WHERE active=1").fetchone()["c"]
        recent = rows(
            conn.execute(
                """SELECT b.*,f.name farmer_name,c.name centre_name
                   FROM bookings b JOIN farmers f ON f.farmer_id=b.farmer_id
                   JOIN centres c ON c.centre_code=b.centre_code
                   ORDER BY b.created_at DESC LIMIT 20"""
            )
        )
        return {
            "success": True,
            "admin": {"admin_id": admin["admin_id"], "name": admin["name"]},
            "date": booking_date,
            "summary": {
                "farmers": farmers,
                "bookings": bookings_count,
                "vehicles": vehicles,
                "centres": centres,
                "total_capacity": capacity,
                "total_booked": scheduled,
                "total_scheduled": scheduled,
                "total_procured": procured,
                "remaining_capacity": max(capacity - scheduled, 0),
                "waiting_farmers": int(waiting),
                "no_shows": no_shows,
                "delayed": delayed,
                "payment_processing": payment_processing,
                "active_rules": active_rules,
            },
            "centres": centre_summary,
            "recent_bookings": recent,
        }
    finally:
        conn.close()


@router.get("/admin/analytics")
def admin_analytics(
    admin_id: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    claims: dict = Depends(require_role("admin")),
):
    conn = db()
    try:
        _resolve_admin(conn, claims, admin_id)
        today = parse_date(today_str())
        start = canonical_date(start_date) if start_date else (today - timedelta(days=30)).isoformat()
        end = canonical_date(end_date) if end_date else (today + timedelta(days=30)).isoformat()

        total = conn.execute("SELECT COUNT(*) c FROM bookings WHERE booking_date BETWEEN ? AND ?", (start, end)).fetchone()["c"]
        scheduled = conn.execute(
            "SELECT COALESCE(SUM(quantity),0) q FROM bookings WHERE booking_date BETWEEN ? AND ? AND status NOT IN ('Cancelled','No Show')",
            (start, end),
        ).fetchone()["q"]
        procured = conn.execute(
            "SELECT COALESCE(SUM(accepted_quantity),0) q FROM bookings WHERE booking_date BETWEEN ? AND ? AND procurement_status='Procurement Completed'",
            (start, end),
        ).fetchone()["q"]
        no_shows = conn.execute(
            "SELECT COUNT(*) c FROM bookings WHERE booking_date BETWEEN ? AND ? AND status='No Show'", (start, end)
        ).fetchone()["c"]
        reschedules = conn.execute("SELECT COUNT(*) c FROM delays WHERE status='Reported'").fetchone()["c"]
        registrations = conn.execute("SELECT COUNT(*) c FROM farmers WHERE active=1").fetchone()["c"]

        crop = rows(
            conn.execute(
                """SELECT crop,SUM(quantity) scheduled_quantity,SUM(accepted_quantity) procured_quantity
                   FROM bookings WHERE booking_date BETWEEN ? AND ? GROUP BY crop ORDER BY crop""",
                (start, end),
            )
        )
        centres = rows(
            conn.execute(
                """SELECT c.name centre, b.centre_code, SUM(b.quantity) scheduled_quantity,
                          SUM(b.accepted_quantity) procured_quantity, COUNT(*) bookings
                   FROM bookings b JOIN centres c ON c.centre_code=b.centre_code
                   WHERE b.booking_date BETWEEN ? AND ? GROUP BY b.centre_code ORDER BY c.name""",
                (start, end),
            )
        )
        return {
            "success": True,
            "period": {"start": start, "end": end},
            "farmer_analytics": {
                "registrations": registrations,
                "bookings": total,
                "attendance": total - no_shows,
                "no_shows": no_shows,
                "reschedules": reschedules,
            },
            "procurement": {
                "scheduled_quantity": float(scheduled or 0),
                "procured_quantity": float(procured or 0),
            },
            "crop_analytics": crop,
            "centre_analytics": centres,
        }
    finally:
        conn.close()


@router.get("/admin/audit-logs")
def audit_logs(admin_id: Optional[str] = None, limit: int = 100, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        _resolve_admin(conn, claims, admin_id)
        result = rows(conn.execute("SELECT * FROM audit_logs ORDER BY created_at DESC LIMIT ?", (min(limit, 500),)))
        return {"success": True, "logs": result}
    finally:
        conn.close()


@router.get("/admin/alerts")
def admin_alerts(
    admin_id: Optional[str] = None,
    date: Optional[str] = None,
    claims: dict = Depends(require_role("admin")),
):
    booking_date = canonical_date(date) if date else today_str()
    conn = db()
    try:
        _resolve_admin(conn, claims, admin_id)
        alerts = []
        for c in rows(conn.execute("SELECT * FROM centres WHERE active=1")):
            cap, open_ = centre_capacity(conn, c["centre_code"], booking_date)
            booked = scheduled_quantity(conn, c["centre_code"], booking_date)
            if not open_ or c["status"] not in ("Open", "Limited"):
                alerts.append({"level": "critical", "type": "Centre unavailable", "centre": c["centre_code"], "message": c["name"] + " is unavailable."})
            elif cap and booked / cap >= 0.9:
                alerts.append({"level": "warning", "type": "Capacity nearly full", "centre": c["centre_code"], "message": f"{booked:g} Q scheduled of {cap:g} Q."})
            if estimated_wait(conn, c["centre_code"], booking_date) > 120:
                alerts.append({"level": "warning", "type": "High waiting time", "centre": c["centre_code"], "message": "Estimated waiting time is high."})
        delayed = conn.execute(
            "SELECT COUNT(*) c FROM delays d JOIN bookings b ON b.token=d.token WHERE b.booking_date=? AND d.status='Reported'",
            (booking_date,),
        ).fetchone()["c"]
        if delayed:
            alerts.append({"level": "info", "type": "Booking disruption", "message": f"{delayed} delayed farmer(s) require attention."})
        return {"success": True, "alerts": alerts}
    finally:
        conn.close()


# ============================================================
# PAYMENTS (LIST & CREDIT)
# ============================================================


@router.get("/admin/payments")
def admin_payments(claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        _resolve_admin(conn, claims)
        data = rows(
            conn.execute(
                """SELECT p.*, b.farmer_id, f.name AS farmer_name, f.mobile AS farmer_mobile,
                          f.kyc_status AS farmer_kyc_status, f.bank_account_name, f.bank_account_number,
                          f.bank_ifsc, f.bank_name, f.upi_id,
                          b.centre_code, b.crop, b.booking_date, b.procurement_status
                   FROM payments p
                   JOIN bookings b ON b.token=p.token
                   JOIN farmers f ON f.farmer_id=b.farmer_id
                   ORDER BY p.updated_at DESC"""
            )
        )
        return {"success": True, "payments": data}
    finally:
        conn.close()


@router.post("/payment/credit/{token}")
def credit_payment(
    token: str,
    admin_id: Optional[str] = None,
    claims: dict = Depends(require_role("admin")),
):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims, admin_id)
        p = conn.execute("SELECT * FROM payments WHERE token=?", (token,)).fetchone()
        if not p:
            raise HTTPException(404, "Payment not found")
        if p["status"] == "Pending":
            raise HTTPException(400, "Procurement must be completed before crediting payment")
        ref = "KQ-" + uuid.uuid4().hex[:10].upper()
        now = now_iso()
        conn.execute(
            "UPDATE payments SET status='Credited',reference=?,credited_by=?,credited_at=?,updated_at=? WHERE token=?",
            (ref, admin["admin_id"], now, now, token),
        )
        audit(conn, admin["admin_id"], "admin", "CREDIT_PAYMENT", "payment", token, p["status"], "Credited")
        conn.commit()
        return {"success": True, "status": "Credited", "reference": ref}
    finally:
        conn.close()


# ============================================================
# ELIGIBILITY RULES, CROPS & RATES
# ============================================================


@router.get("/admin/eligibility-rules")
def admin_rules(admin_id: Optional[str] = None, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        _resolve_admin(conn, claims, admin_id)
        result = rows(conn.execute("SELECT * FROM eligibility_rules ORDER BY crop,start_date"))
        return {"success": True, "rules": result}
    finally:
        conn.close()


@router.post("/admin/eligibility-rules")
def create_rule(request: RuleRequest, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims, request.admin_id)
        start, end = canonical_date(request.start_date), canonical_date(request.end_date)
        if parse_date(start) > parse_date(end):
            raise HTTPException(400, "Start date must be before end date")
        cur = conn.execute(
            """INSERT INTO eligibility_rules(crop,season,start_date,end_date,max_quantity,active,reason,created_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            (request.crop.strip().title(), request.season, start, end, request.max_quantity, int(request.active), request.reason, now_iso()),
        )
        audit(conn, admin["admin_id"], "admin", "CREATE_RULE", "eligibility_rule", cur.lastrowid, "", request.max_quantity)
        conn.commit()
        return {"success": True, "rule_id": cur.lastrowid}
    finally:
        conn.close()


@router.put("/admin/eligibility-rules/{rule_id}")
def update_rule(rule_id: int, request: RuleRequest, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims, request.admin_id)
        old = conn.execute("SELECT * FROM eligibility_rules WHERE rule_id=?", (rule_id,)).fetchone()
        if not old:
            raise HTTPException(404, "Rule not found")
        start, end = canonical_date(request.start_date), canonical_date(request.end_date)
        if parse_date(start) > parse_date(end):
            raise HTTPException(400, "Start date must be before end date")
        conn.execute(
            """UPDATE eligibility_rules SET crop=?,season=?,start_date=?,end_date=?,max_quantity=?,active=?,reason=?
               WHERE rule_id=?""",
            (request.crop.strip().title(), request.season, start, end, request.max_quantity, int(request.active), request.reason, rule_id),
        )
        audit(conn, admin["admin_id"], "admin", "UPDATE_RULE", "eligibility_rule", rule_id, dict(old), request.max_quantity)
        conn.commit()
        return {"success": True, "rule_id": rule_id}
    finally:
        conn.close()


@router.put("/admin/eligibility-rules/{rule_id}/status")
def toggle_rule_status(
    rule_id: int,
    active: bool,
    admin_id: Optional[str] = None,
    claims: dict = Depends(require_role("admin")),
):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims, admin_id)
        row = conn.execute("SELECT * FROM eligibility_rules WHERE rule_id=?", (rule_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Rule not found")
        conn.execute("UPDATE eligibility_rules SET active=? WHERE rule_id=?", (int(active), rule_id))
        audit(conn, admin["admin_id"], "admin", "UPDATE_RULE_STATUS", "eligibility_rule", rule_id, row["active"], active)
        conn.commit()
        return {"success": True, "rule_id": rule_id, "active": active}
    finally:
        conn.close()


@router.delete("/admin/eligibility-rules/{rule_id}")
def delete_rule(rule_id: int, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims)
        old = conn.execute("SELECT * FROM eligibility_rules WHERE rule_id=?", (rule_id,)).fetchone()
        if not old:
            raise HTTPException(404, "Rule not found")
        conn.execute("DELETE FROM eligibility_rules WHERE rule_id=?", (rule_id,))
        audit(conn, admin["admin_id"], "admin", "DELETE_RULE", "eligibility_rule", rule_id, f"{old['crop']} ({old['season']})", "deleted")
        conn.commit()
        return {"success": True, "rule_id": rule_id}
    finally:
        conn.close()


@router.get("/admin/crops")
def admin_crops(admin_id: Optional[str] = None, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        _resolve_admin(conn, claims, admin_id)
        result = rows(
            conn.execute(
                """SELECT c.*,
                          COALESCE(r.rate_per_q, 0) AS rate_per_q,
                          COALESCE(r.market_rate_per_q, 0) AS market_rate_per_q,
                          r.updated_at AS rate_updated_at
                   FROM crops c LEFT JOIN crop_rates r ON lower(r.crop)=lower(c.name)
                   ORDER BY c.name"""
            )
        )
        return {"success": True, "crops": result, "catalog": INDIAN_CROP_CATALOG}
    finally:
        conn.close()


@router.post("/admin/crops")
def add_crop(request: CropRequest, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims, request.admin_id)
        crop_name = " ".join(request.name.strip().split())
        if not crop_name:
            raise HTTPException(400, "Enter crop name")
        try:
            cur = conn.execute(
                "INSERT INTO crops(name,active,created_at) VALUES(?,?,?)",
                (crop_name, int(request.active), now_iso()),
            )
            audit(conn, admin["admin_id"], "admin", "ADD_CROP", "crop", cur.lastrowid, "", crop_name)
            conn.commit()
        except Exception as exc:
            raise HTTPException(400, "Crop already exists") from exc
        return {"success": True, "crop_id": cur.lastrowid}
    finally:
        conn.close()


@router.put("/admin/crops/{crop_id}")
@router.put("/admin/crops/{crop_id}/status")
@router.post("/admin/crops/{crop_id}/status")
def toggle_crop_status(crop_id: int, request: CropStatusRequest, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims, request.admin_id)
        row = conn.execute("SELECT * FROM crops WHERE crop_id=?", (crop_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Crop not found")
        conn.execute("UPDATE crops SET active=? WHERE crop_id=?", (int(request.active), crop_id))
        audit(conn, admin["admin_id"], "admin", "UPDATE_CROP_STATUS", "crop", crop_id, row["active"], request.active)
        conn.commit()
        return {"success": True, "crop_id": crop_id, "active": request.active}
    finally:
        conn.close()


@router.delete("/admin/crops/{crop_id}")
def delete_crop(crop_id: int, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims)
        old = conn.execute("SELECT * FROM crops WHERE crop_id=?", (crop_id,)).fetchone()
        if not old:
            raise HTTPException(404, "Crop not found")
        crop_name = old["name"]
        conn.execute("DELETE FROM crop_rates WHERE lower(crop)=lower(?)", (crop_name,))
        conn.execute("DELETE FROM crops WHERE crop_id=?", (crop_id,))
        audit(conn, admin["admin_id"], "admin", "DELETE_CROP", "crop", crop_id, crop_name, "deleted")
        conn.commit()
        return {"success": True, "crop_id": crop_id, "crop": crop_name}
    finally:
        conn.close()


@router.post("/admin/crop-rates")
def set_crop_rate(request: CropRateRequest, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims, request.admin_id)
        crop = " ".join(request.crop.strip().split())
        if not crop:
            raise HTTPException(400, "Enter crop name")
        existing = conn.execute("SELECT market_rate_per_q FROM crop_rates WHERE lower(crop)=lower(?)", (crop,)).fetchone()
        market_rate = (
            float(request.market_rate_per_q)
            if request.market_rate_per_q is not None
            else (float(existing["market_rate_per_q"]) if existing else 0.0)
        )
        conn.execute(
            """INSERT INTO crop_rates(crop,rate_per_q,market_rate_per_q,updated_at) VALUES(?,?,?,?)
               ON CONFLICT(crop) DO UPDATE SET
                 rate_per_q=excluded.rate_per_q,
                 market_rate_per_q=excluded.market_rate_per_q,
                 updated_at=excluded.updated_at""",
            (crop, request.rate_per_q, market_rate, now_iso()),
        )
        audit(
            conn,
            admin["admin_id"],
            "admin",
            "SET_CROP_RATE",
            "crop_rate",
            crop,
            "",
            f"Gov ₹{request.rate_per_q} | Market ₹{market_rate}",
        )
        conn.commit()
        return {
            "success": True,
            "crop": crop,
            "rate_per_q": request.rate_per_q,
            "market_rate_per_q": market_rate,
        }
    finally:
        conn.close()


@router.post("/admin/sync-live-mandi-prices")
def sync_live_mandi_prices(claims: dict = Depends(require_role("admin"))):
    """Sync daily market prices from free data.gov.in Agmarknet API when DATA_GOV_API_KEY is set."""
    conn = db()
    try:
        admin = _resolve_admin(conn, claims)
        crops_list = [r["name"] for r in conn.execute("SELECT name FROM crops WHERE active=1").fetchall()]
        result = sync_agmarknet_mandi_prices(conn, crops_list)
        if not result.get("configured"):
            return {"success": False, **result}
        audit(
            conn,
            admin["admin_id"],
            "admin",
            "SYNC_MANDI_PRICES",
            "crop_rate",
            "agmarknet",
            "",
            f"Updated {result.get('updated', 0)} crops from data.gov.in",
        )
        conn.commit()
        return {"success": True, **result}
    finally:
        conn.close()


# ============================================================
# CENTRES, SCHEDULE, HOLIDAYS & ANNOUNCEMENTS
# ============================================================


@router.get("/admin/centres")
def admin_centres(admin_id: Optional[str] = None, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        _resolve_admin(conn, claims, admin_id)
        result = rows(conn.execute("SELECT * FROM centres ORDER BY name"))
        return {"success": True, "centres": result}
    finally:
        conn.close()


@router.post("/admin/centres")
def add_centre(request: CentreRequest, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims, request.admin_id)
        code = request.centre_code.strip().upper()
        try:
            conn.execute(
                "INSERT INTO centres VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    code,
                    request.name,
                    request.state,
                    request.district,
                    request.taluka,
                    request.village,
                    request.latitude,
                    request.longitude,
                    request.daily_capacity,
                    request.processing_capacity,
                    request.operating_start,
                    request.operating_end,
                    request.status,
                    int(request.active),
                    request.accepted_crops,
                    now_iso(),
                ),
            )
            ensure_default_slots(conn, code)
            audit(conn, admin["admin_id"], "admin", "ADD_CENTRE", "centre", code, "", request.name, code)
            conn.commit()
        except Exception as exc:
            raise HTTPException(400, "Centre code already exists") from exc
        return {"success": True, "centre": code}
    finally:
        conn.close()


@router.put("/admin/centres/{centre_code}")
def update_centre(centre_code: str, request: CentreRequest, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims, request.admin_id)
        code = centre_code.strip().upper()
        old = conn.execute("SELECT * FROM centres WHERE centre_code=?", (code,)).fetchone()
        if not old:
            raise HTTPException(404, "Centre not found")
        conn.execute(
            """UPDATE centres SET name=?,state=?,district=?,taluka=?,village=?,latitude=?,longitude=?,
               daily_capacity=?,processing_capacity=?,operating_start=?,operating_end=?,status=?,active=?,accepted_crops=?
               WHERE centre_code=?""",
            (
                request.name,
                request.state,
                request.district,
                request.taluka,
                request.village,
                request.latitude,
                request.longitude,
                request.daily_capacity,
                request.processing_capacity,
                request.operating_start,
                request.operating_end,
                request.status,
                int(request.active),
                request.accepted_crops,
                code,
            ),
        )
        audit(conn, admin["admin_id"], "admin", "UPDATE_CENTRE", "centre", code, dict(old), request.name, code)
        conn.commit()
        return {"success": True, "centre": code}
    finally:
        conn.close()


@router.post("/admin/centres/{centre_code}/status")
def toggle_centre_status(
    centre_code: str,
    active: bool,
    admin_id: Optional[str] = None,
    claims: dict = Depends(require_role("admin")),
):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims, admin_id)
        code = centre_code.upper()
        row = conn.execute("SELECT * FROM centres WHERE centre_code=?", (code,)).fetchone()
        if not row:
            raise HTTPException(404, "Centre not found")
        conn.execute("UPDATE centres SET active=? WHERE centre_code=?", (int(active), code))
        audit(conn, admin["admin_id"], "admin", "UPDATE_CENTRE_STATUS", "centre", code, row["active"], active, code)
        conn.commit()
        return {"success": True, "centre": code, "active": active}
    finally:
        conn.close()


@router.delete("/admin/centres/{centre_code}")
def delete_centre(centre_code: str, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims)
        code = centre_code.strip().upper()
        old = conn.execute("SELECT * FROM centres WHERE centre_code=?", (code,)).fetchone()
        if not old:
            raise HTTPException(404, "Centre not found")
        booking_cnt = conn.execute("SELECT COUNT(*) FROM bookings WHERE centre_code=?", (code,)).fetchone()[0]
        if booking_cnt > 0:
            raise HTTPException(400, f"Cannot delete centre '{code}': it has {booking_cnt} booking(s). Reset operational data first.")
        staff_cnt = conn.execute("SELECT COUNT(*) FROM staff_users WHERE centre=?", (code,)).fetchone()[0]
        if staff_cnt > 0:
            raise HTTPException(400, f"Cannot delete centre '{code}': {staff_cnt} staff account(s) are assigned to it. Delete or reassign them first.")
        conn.execute("DELETE FROM slots WHERE centre_code=?", (code,))
        conn.execute("DELETE FROM centre_dates WHERE centre_code=?", (code,))
        conn.execute("DELETE FROM disruptions WHERE centre_code=?", (code,))
        conn.execute("DELETE FROM centre_updates WHERE centre_code=?", (code,))
        conn.execute("DELETE FROM centres WHERE centre_code=?", (code,))
        audit(conn, admin["admin_id"], "admin", "DELETE_CENTRE", "centre", code, old["name"], "deleted", code)
        conn.commit()
        return {"success": True, "centre_code": code}
    finally:
        conn.close()


@router.get("/admin/centre-dates")
def list_centre_date_overrides(admin_id: Optional[str] = None, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        _resolve_admin(conn, claims, admin_id)
        data = rows(
            conn.execute(
                """SELECT cd.*, c.name AS centre_name, c.daily_capacity AS default_capacity
                   FROM centre_dates cd
                   JOIN centres c ON c.centre_code=cd.centre_code
                   ORDER BY cd.booking_date DESC, cd.centre_code ASC"""
            )
        )
        return {"success": True, "overrides": data}
    finally:
        conn.close()


@router.post("/admin/centre-dates")
def upsert_centre_date_override(
    request: CentreDateOverrideRequest,
    claims: dict = Depends(require_role("admin")),
):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims)
        code = normalize_centre_code(conn, request.centre_code)
        booking_date = canonical_date(request.booking_date)
        cap = request.capacity_override
        if request.open and cap is not None and cap <= 0:
            raise HTTPException(400, "Override capacity must be greater than 0 when centre is open")

        existing = conn.execute(
            "SELECT * FROM centre_dates WHERE centre_code=? AND booking_date=?",
            (code, booking_date),
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE centre_dates SET capacity_override=?, open=? WHERE id=?",
                (cap, int(request.open), existing["id"]),
            )
        else:
            conn.execute(
                "INSERT INTO centre_dates(centre_code, booking_date, capacity_override, open) VALUES(?,?,?,?)",
                (code, booking_date, cap, int(request.open)),
            )
        audit(
            conn,
            admin["admin_id"],
            "admin",
            "CENTRE_DATE_OVERRIDE",
            "centre_dates",
            f"{code}:{booking_date}",
            dict(existing) if existing else "",
            f"open={request.open}, cap={cap}",
            code,
        )
        conn.commit()
        return {"success": True, "centre_code": code, "booking_date": booking_date, "open": request.open, "capacity_override": cap}
    finally:
        conn.close()


@router.delete("/admin/centre-dates/{override_id}")
def delete_centre_date_override(
    override_id: int,
    claims: dict = Depends(require_role("admin")),
):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims)
        old = conn.execute("SELECT * FROM centre_dates WHERE id=?", (override_id,)).fetchone()
        if not old:
            raise HTTPException(404, "Centre date override not found")
        conn.execute("DELETE FROM centre_dates WHERE id=?", (override_id,))
        audit(
            conn,
            admin["admin_id"],
            "admin",
            "DELETE_CENTRE_DATE_OVERRIDE",
            "centre_dates",
            str(override_id),
            dict(old),
            "deleted",
            old["centre_code"],
        )
        conn.commit()
        return {"success": True}
    finally:
        conn.close()


@router.get("/admin/schedule")
def admin_schedule(admin_id: Optional[str] = None, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        _resolve_admin(conn, claims, admin_id)
        settings = {r["key"]: r["value"] for r in rows(conn.execute("SELECT key,value FROM system_settings"))}
        holidays = rows(conn.execute("SELECT * FROM holidays ORDER BY holiday_date"))
        return {"success": True, "schedule": settings, "holidays": holidays}
    finally:
        conn.close()


@router.post("/admin/schedule")
def save_schedule(request: ScheduleRequest, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims, request.admin_id)
        start, end = canonical_date(request.start_date), canonical_date(request.end_date)
        if parse_date(start) > parse_date(end):
            raise HTTPException(400, "Start date must be before end date")
        holiday_val = canonical_date(request.holiday) if request.holiday else ""
        values = {
            "procurement_start": start,
            "procurement_end": end,
            "booking_open_days": str(request.booking_open_days),
            "operating_start": request.operating_start,
            "operating_end": request.operating_end,
            "holiday": holiday_val,
            "procurement_active": "1" if request.procurement_active else "0",
        }
        for key, value in values.items():
            set_setting(conn, key, value)
        if holiday_val:
            conn.execute(
                "INSERT OR IGNORE INTO holidays(holiday_date,reason,created_by,created_at) VALUES(?,?,?,?)",
                (holiday_val, "Schedule Holiday", admin["admin_id"], now_iso()),
            )
        audit(conn, admin["admin_id"], "admin", "UPDATE_SCHEDULE", "system_settings", "schedule", "", values)
        conn.commit()
        return {"success": True, "schedule": values}
    finally:
        conn.close()


@router.post("/admin/holidays")
def add_holiday(request: HolidayRequest, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims)
        hdate = canonical_date(request.holiday_date)
        conn.execute(
            """INSERT INTO holidays(holiday_date,reason,created_by,created_at) VALUES(?,?,?,?)
               ON CONFLICT(holiday_date) DO UPDATE SET reason=excluded.reason""",
            (hdate, request.reason.strip() or "Declared holiday", admin["admin_id"], now_iso()),
        )
        audit(conn, admin["admin_id"], "admin", "ADD_HOLIDAY", "holiday", hdate, "", request.reason)
        conn.commit()
        return {"success": True, "holiday_date": hdate}
    finally:
        conn.close()


@router.delete("/admin/holidays/{holiday_date}")
def delete_holiday(holiday_date: str, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims)
        hdate = canonical_date(holiday_date)
        conn.execute("DELETE FROM holidays WHERE holiday_date=?", (hdate,))
        audit(conn, admin["admin_id"], "admin", "DELETE_HOLIDAY", "holiday", hdate, hdate, "removed")
        conn.commit()
        return {"success": True, "holiday_date": hdate}
    finally:
        conn.close()


@router.post("/admin/procurement-toggle")
def admin_procurement_toggle(request: ProcurementToggleRequest, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims, request.admin_id)
        old = get_setting(conn, "procurement_active", "1") == "1"
        set_setting(conn, "procurement_active", "1" if request.active else "0")
        audit(conn, admin["admin_id"], "admin", "PROCUREMENT_TOGGLE", "system", "procurement_active", old, request.active)
        conn.commit()
        return {"success": True, "procurement_active": request.active}
    finally:
        conn.close()


@router.get("/admin/announcements")
def admin_announcements(admin_id: Optional[str] = None, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        _resolve_admin(conn, claims, admin_id)
        result = rows(conn.execute("SELECT * FROM announcements ORDER BY created_at DESC"))
        return {"success": True, "announcements": result}
    finally:
        conn.close()


@router.post("/admin/announcements")
def create_announcement(request: AnnouncementRequest, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims, request.admin_id)
        cur = conn.execute(
            "INSERT INTO announcements(title,message,audience,active,created_at) VALUES(?,?,?,?,?)",
            (request.title, request.message, request.audience, 1, now_iso()),
        )
        audit(conn, admin["admin_id"], "admin", "CREATE_ANNOUNCEMENT", "announcement", cur.lastrowid, "", request.title)
        conn.commit()
        return {"success": True, "announcement_id": cur.lastrowid}
    finally:
        conn.close()


@router.put("/admin/announcements/{announcement_id}/status")
def toggle_announcement_status(
    announcement_id: int,
    active: bool,
    admin_id: Optional[str] = None,
    claims: dict = Depends(require_role("admin")),
):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims, admin_id)
        row = conn.execute("SELECT * FROM announcements WHERE id=?", (announcement_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Announcement not found")
        conn.execute("UPDATE announcements SET active=? WHERE id=?", (int(active), announcement_id))
        audit(conn, admin["admin_id"], "admin", "UPDATE_ANNOUNCEMENT_STATUS", "announcement", announcement_id, row["active"], active)
        conn.commit()
        return {"success": True, "announcement_id": announcement_id, "active": active}
    finally:
        conn.close()


@router.delete("/admin/announcements/{announcement_id}")
def delete_announcement(announcement_id: int, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims)
        old = conn.execute("SELECT * FROM announcements WHERE id=?", (announcement_id,)).fetchone()
        if not old:
            raise HTTPException(404, "Announcement not found")
        conn.execute("DELETE FROM announcements WHERE id=?", (announcement_id,))
        audit(conn, admin["admin_id"], "admin", "DELETE_ANNOUNCEMENT", "announcement", announcement_id, old["title"], "deleted")
        conn.commit()
        return {"success": True, "announcement_id": announcement_id}
    finally:
        conn.close()


# ============================================================
# VEHICLES & OPERATIONAL RESET
# ============================================================


@router.get("/admin/vehicles")
def admin_vehicles(admin_id: Optional[str] = None, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        _resolve_admin(conn, claims, admin_id)
        data = rows(conn.execute("SELECT * FROM vehicles ORDER BY vehicle_number"))
        return {"success": True, "vehicles": data}
    finally:
        conn.close()


@router.post("/admin/vehicles")
def admin_add_vehicle(request: VehicleCreateRequest, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims, request.admin_id)
        vid = "VEH-" + uuid.uuid4().hex[:8].upper()
        try:
            conn.execute(
                "INSERT INTO vehicles(vehicle_id,vehicle_number,available,rate_per_km,created_at,max_load_q,active) VALUES(?,?,?,?,?,?,1)",
                (vid, request.vehicle_number.strip().upper(), 1 if request.available else 0, request.rate_per_km, now_iso(), request.max_load_q),
            )
            audit(conn, admin["admin_id"], "admin", "vehicle_added", "vehicle", vid, "", request.vehicle_number)
            conn.commit()
        except Exception as exc:
            raise HTTPException(400, "Vehicle number already exists") from exc
        return {"success": True, "vehicle_id": vid}
    finally:
        conn.close()


@router.post("/admin/vehicles/{vehicle_id}/availability")
def admin_vehicle_availability(vehicle_id: str, request: CropStatusRequest, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims, request.admin_id)
        old = conn.execute("SELECT * FROM vehicles WHERE vehicle_id=?", (vehicle_id,)).fetchone()
        if not old:
            raise HTTPException(404, "Vehicle not found")
        if not old["active"] and request.active:
            raise HTTPException(400, "Activate the vehicle before marking it available")
        conn.execute("UPDATE vehicles SET available=? WHERE vehicle_id=?", (int(request.active), vehicle_id))
        audit(conn, admin["admin_id"], "admin", "vehicle_availability", "vehicle", vehicle_id, old["available"], int(request.active))
        conn.commit()
        return {"success": True, "available": bool(request.active)}
    finally:
        conn.close()


@router.post("/admin/vehicles/{vehicle_id}/status")
def admin_vehicle_status(vehicle_id: str, request: CropStatusRequest, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims, request.admin_id)
        old = conn.execute("SELECT active FROM vehicles WHERE vehicle_id=?", (vehicle_id,)).fetchone()
        if not old:
            raise HTTPException(404, "Vehicle not found")
        conn.execute(
            "UPDATE vehicles SET active=?,available=CASE WHEN ?=1 THEN available ELSE 0 END WHERE vehicle_id=?",
            (int(request.active), int(request.active), vehicle_id),
        )
        audit(conn, admin["admin_id"], "admin", "vehicle_status", "vehicle", vehicle_id, str(old["active"]), str(int(request.active)))
        conn.commit()
        return {"success": True, "active": request.active}
    finally:
        conn.close()


@router.delete("/admin/vehicles/{vehicle_id}")
def delete_vehicle(vehicle_id: str, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims)
        old = conn.execute("SELECT * FROM vehicles WHERE vehicle_id=?", (vehicle_id,)).fetchone()
        if not old:
            raise HTTPException(404, "Vehicle not found")
        allotted = conn.execute(
            "SELECT COUNT(*) FROM vehicle_bookings WHERE vehicle_id=? AND status='Allotted'",
            (vehicle_id,),
        ).fetchone()[0]
        if allotted > 0:
            raise HTTPException(400, "Release this currently allotted vehicle before deleting it.")
        conn.execute("UPDATE vehicle_bookings SET vehicle_id=NULL WHERE vehicle_id=?", (vehicle_id,))
        conn.execute("DELETE FROM vehicles WHERE vehicle_id=?", (vehicle_id,))
        audit(conn, admin["admin_id"], "admin", "DELETE_VEHICLE", "vehicle", vehicle_id, old["vehicle_number"], "deleted")
        conn.commit()
        return {"success": True, "vehicle_id": vehicle_id}
    finally:
        conn.close()


@router.post("/admin/reset-operational")
def admin_reset_operational(request: ResetOperationalRequest, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims, request.admin_id)
        conn.execute("DELETE FROM sms_logs")
        conn.execute("DELETE FROM payments")
        conn.execute("DELETE FROM vehicle_bookings")
        conn.execute("DELETE FROM delays")
        conn.execute("DELETE FROM disruptions")
        conn.execute("DELETE FROM centre_updates")
        conn.execute("DELETE FROM bookings")
        conn.execute("UPDATE vehicles SET available=1 WHERE active=1")
        audit(conn, admin["admin_id"], "admin", "reset_operational", "system", "operational", "", "reset")
        conn.commit()
        return {"success": True, "message": "Operational data reset"}
    finally:
        conn.close()


# ============================================================
# USERS & ACCESS MANAGEMENT
# ============================================================


@router.post("/admin/staff")
def admin_create_staff(request: StaffCreateRequest, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims, request.admin_id)
        centre = normalize_centre_code(conn, request.centre)
        sid = request.staff_id.strip().upper()
        try:
            conn.execute(
                "INSERT INTO staff_users(staff_id,name,pin,centre,active,created_at) VALUES(?,?,?,?,?,?)",
                (sid, request.name.strip(), hash_pin(request.pin.strip()), centre, int(request.active), now_iso()),
            )
        except Exception as exc:
            raise HTTPException(400, "Staff ID already exists") from exc
        audit(conn, admin["admin_id"], "admin", "ADD_STAFF", "staff", sid, "", request.name, centre)
        conn.commit()
        return {"success": True, "staff_id": sid, "centre": centre}
    finally:
        conn.close()


@router.post("/admin/admins")
def admin_create_admin(request: AdminCreateRequest, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims, request.admin_id)
        if not admin.get("is_super_admin"):
            raise HTTPException(403, "Only the Main Admin can create new admin accounts.")
        new_id = request.new_admin_id.strip().upper()
        try:
            conn.execute(
                "INSERT INTO admin_users(admin_id,name,pin,is_super_admin,active,created_at) VALUES(?,?,?,0,?,?)",
                (new_id, request.name.strip(), hash_pin(request.pin.strip()), int(request.active), now_iso()),
            )
        except Exception as exc:
            raise HTTPException(400, "Admin ID already exists") from exc
        audit(conn, admin["admin_id"], "admin", "ADD_ADMIN", "admin", new_id, "", request.name)
        conn.commit()
        return {"success": True, "admin_id": new_id}
    finally:
        conn.close()


@router.put("/admin/users/staff/{staff_id}")
def admin_update_staff(staff_id: str, request: StaffUpdateRequest, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims, request.admin_id)
        sid = staff_id.strip().upper()
        old = conn.execute("SELECT * FROM staff_users WHERE staff_id=?", (sid,)).fetchone()
        if not old:
            raise HTTPException(404, "Staff account not found")
        name = " ".join((request.name or "").strip().split())
        if len(name) < 2:
            raise HTTPException(400, "Enter a valid staff name")
        centre = normalize_centre_code(conn, request.centre)
        new_pin = (request.pin or "").strip()
        if new_pin:
            if len(new_pin) < 4:
                raise HTTPException(400, "PIN must be at least 4 characters")
            conn.execute(
                "UPDATE staff_users SET name=?, centre=?, pin=? WHERE staff_id=?",
                (name, centre, hash_pin(new_pin), sid),
            )
        else:
            conn.execute(
                "UPDATE staff_users SET name=?, centre=? WHERE staff_id=?",
                (name, centre, sid),
            )
        audit(
            conn,
            admin["admin_id"],
            "admin",
            "UPDATE_STAFF",
            "staff",
            sid,
            f"{old['name']} ({old['centre']})",
            f"{name} ({centre}){' [PIN reset]' if new_pin else ''}",
            centre,
        )
        conn.commit()
        return {"success": True, "staff_id": sid, "name": name, "centre": centre}
    finally:
        conn.close()


@router.put("/admin/users/admins/{target_admin_id}")
def admin_update_admin(target_admin_id: str, request: AdminUpdateRequest, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims, request.admin_id)
        if not admin.get("is_super_admin"):
            raise HTTPException(403, "Only the Main Admin can edit admin accounts.")
        aid = target_admin_id.strip().upper()
        old = conn.execute("SELECT * FROM admin_users WHERE admin_id=?", (aid,)).fetchone()
        if not old:
            raise HTTPException(404, "Admin account not found")
        name = " ".join((request.name or "").strip().split())
        if len(name) < 2:
            raise HTTPException(400, "Enter a valid admin name")
        new_pin = (request.pin or "").strip()
        if new_pin:
            if len(new_pin) < 4:
                raise HTTPException(400, "PIN must be at least 4 characters")
            conn.execute(
                "UPDATE admin_users SET name=?, pin=? WHERE admin_id=?",
                (name, hash_pin(new_pin), aid),
            )
        else:
            conn.execute("UPDATE admin_users SET name=? WHERE admin_id=?", (name, aid))
        audit(
            conn,
            admin["admin_id"],
            "admin",
            "UPDATE_ADMIN",
            "admin",
            aid,
            old["name"],
            f"{name}{' [PIN reset]' if new_pin else ''}",
        )
        conn.commit()
        return {"success": True, "admin_id": aid, "name": name}
    finally:
        conn.close()


@router.get("/admin/users")
def admin_users(admin_id: Optional[str] = None, claims: dict = Depends(require_role("admin"))):
    conn = db()
    try:
        current = _resolve_admin(conn, claims, admin_id)
        farmers = rows(
            conn.execute(
                """SELECT farmer_id, name, mobile, aadhaar_masked, kyc_status, kyc_verified_at,
                          state, district, taluka, village,
                          bank_account_name, bank_account_number, bank_ifsc, bank_name, upi_id,
                          active, created_at
                   FROM farmers ORDER BY created_at DESC"""
            )
        )
        staff = rows(conn.execute("SELECT staff_id,name,centre,active,created_at FROM staff_users ORDER BY staff_id"))
        admins = rows(conn.execute("SELECT admin_id,name,is_super_admin,active,created_at FROM admin_users ORDER BY is_super_admin DESC, admin_id"))
        return {
            "success": True,
            "current_admin": {
                "admin_id": current["admin_id"],
                "is_super_admin": bool(current.get("is_super_admin")),
            },
            "farmers": farmers,
            "staff": staff,
            "admins": admins,
        }
    finally:
        conn.close()


@router.put("/admin/users/{user_role}/{user_id}/status")
def update_user_status(
    user_role: str,
    user_id: str,
    admin_id: Optional[str] = None,
    active: Optional[bool] = Query(default=None),
    body: Optional[UserStatusBody] = Body(default=None),
    claims: dict = Depends(require_role("admin")),
):
    new_active = body.active if body is not None else active
    if new_active is None:
        raise HTTPException(400, "Missing 'active' boolean value")

    conn = db()
    try:
        admin = _resolve_admin(conn, claims, admin_id)
        role_key = user_role.lower()
        table = {"farmers": "farmers", "staff": "staff_users", "admins": "admin_users"}.get(role_key)
        key = {"farmers": "farmer_id", "staff": "staff_id", "admins": "admin_id"}.get(role_key)
        if not table:
            raise HTTPException(400, "Invalid user role")
        row = conn.execute(f"SELECT * FROM {table} WHERE {key}=?", (user_id,)).fetchone()
        if not row:
            raise HTTPException(404, "User not found")

        if role_key == "admins":
            if row["is_super_admin"] and not new_active:
                raise HTTPException(400, "Main Admin account is protected and cannot be deactivated.")
            if user_id == admin["admin_id"] and not new_active:
                raise HTTPException(400, "You cannot deactivate your own currently logged-in admin account.")
            if not admin.get("is_super_admin"):
                raise HTTPException(403, "Only the Main Admin can activate or deactivate other admin accounts.")

        conn.execute(f"UPDATE {table} SET active=? WHERE {key}=?", (int(new_active), user_id))
        audit(conn, admin["admin_id"], "admin", "UPDATE_USER_STATUS", user_role, user_id, row["active"], new_active)
        conn.commit()
        return {"success": True, "role": user_role, "user_id": user_id, "active": new_active}
    finally:
        conn.close()


@router.delete("/admin/users/{user_role}/{user_id}")
def delete_user(
    user_role: str,
    user_id: str,
    claims: dict = Depends(require_role("admin")),
):
    conn = db()
    try:
        admin = _resolve_admin(conn, claims)
        role_key = user_role.lower()
        table = {"farmers": "farmers", "staff": "staff_users", "admins": "admin_users"}.get(role_key)
        key = {"farmers": "farmer_id", "staff": "staff_id", "admins": "admin_id"}.get(role_key)
        if not table:
            raise HTTPException(400, "Invalid user role")

        row = conn.execute(f"SELECT * FROM {table} WHERE {key}=?", (user_id,)).fetchone()
        if not row:
            raise HTTPException(404, "User not found")

        if role_key == "admins":
            if not admin.get("is_super_admin"):
                raise HTTPException(403, "Only the Main Admin can delete admin accounts.")
            if row["is_super_admin"]:
                raise HTTPException(400, "Main Admin account is protected and cannot be deleted.")
            if user_id == admin["admin_id"]:
                raise HTTPException(400, "You cannot delete your own logged-in admin account.")
            conn.execute("DELETE FROM admin_users WHERE admin_id=?", (user_id,))
        elif role_key == "staff":
            conn.execute("DELETE FROM sms_logs WHERE staff_id=?", (user_id,))
            conn.execute("DELETE FROM staff_users WHERE staff_id=?", (user_id,))
        else:
            tokens = [r[0] for r in conn.execute("SELECT token FROM bookings WHERE farmer_id=?", (user_id,)).fetchall()]
            for tok in tokens:
                conn.execute("DELETE FROM sms_logs WHERE token=?", (tok,))
                conn.execute("DELETE FROM payments WHERE token=?", (tok,))
                conn.execute("DELETE FROM delays WHERE token=?", (tok,))
            allotted_vehicles = [
                r[0]
                for r in conn.execute(
                    "SELECT vehicle_id FROM vehicle_bookings WHERE farmer_id=? AND status='Allotted' AND vehicle_id IS NOT NULL",
                    (user_id,),
                ).fetchall()
            ]
            for vid in allotted_vehicles:
                conn.execute("UPDATE vehicles SET available=1 WHERE vehicle_id=?", (vid,))
            conn.execute("DELETE FROM vehicle_bookings WHERE farmer_id=?", (user_id,))
            conn.execute("DELETE FROM bookings WHERE farmer_id=?", (user_id,))
            conn.execute("DELETE FROM surveys WHERE farmer_id=?", (user_id,))
            conn.execute("DELETE FROM farmers WHERE farmer_id=?", (user_id,))

        audit(conn, admin["admin_id"], "admin", "DELETE_USER", user_role, user_id, row["name"], "deleted")
        conn.commit()
        return {"success": True, "role": user_role, "user_id": user_id, "deleted": True}
    finally:
        conn.close()

