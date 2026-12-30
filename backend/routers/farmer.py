"""Farmer-scoped API routes: survey, eligibility, bookings, delays, payments, and transport."""

from __future__ import annotations

from datetime import datetime, timedelta
import re
import secrets
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException

from auth import require_role
from core import (
    APP_ENV,
    EKYC_MODE,
    IST,
    BookingRequest,
    DelayRequest,
    EligibilityCheckRequest,
    EligibilityRequest,
    FarmerChangePinRequest,
    FarmerProfileUpdateRequest,
    FarmerRekycStartRequest,
    FarmerRekycVerifyRequest,
    NoShowRequest,
    RescheduleRequest,
    SurveyRequest,
    VehicleBookingRequest,
    aadhaar_ref,
    accepted_crop,
    audit,
    build_status_steps,
    canonical_date,
    centre_capacity,
    db,
    display_date,
    eligibility_calc,
    estimated_wait,
    get_centre,
    get_farmer,
    get_setting,
    hash_otp,
    hash_pin,
    is_holiday,
    load_status,
    mask_aadhaar,
    normalise_aadhaar,
    normalize_centre_code,
    now_iso,
    queue_count,
    release_booking_vehicles,
    rows,
    scheduled_quantity,
    today_str,
    verify_otp_hash,
    verify_pin,
)
from routers.public_auth import get_slots

router = APIRouter()

def _ensure_farmer_scope(claims: dict, farmer_id: str) -> str:
    role = claims.get("role")
    if role == "farmer" and claims.get("sub") != farmer_id:
        raise HTTPException(403, "You are not authorized to access another farmer's records")
    return farmer_id


def _status_steps(current: str) -> list[dict]:
    return build_status_steps(current)


# ============================================================
# SURVEY + ELIGIBILITY
# ============================================================


@router.post("/survey")
def fetch_survey(request: SurveyRequest, claims: dict = Depends(require_role("farmer"))):
    _ensure_farmer_scope(claims, request.farmer_id)
    conn = db()
    try:
        get_farmer(conn, request.farmer_id)
        survey_number = request.survey_number.strip()
        crop = request.crop.strip().title()
        if not survey_number:
            raise HTTPException(400, "Survey number is required")
        if request.land_area <= 0:
            raise HTTPException(400, "Land area must be positive")
        if not conn.execute("SELECT 1 FROM crops WHERE lower(name)=lower(?) AND active=1", (crop,)).fetchone():
            raise HTTPException(400, "Selected crop is not active")

        survey = {
            "survey_number": survey_number,
            "farmer_id": request.farmer_id,
            "crop": crop,
            "land_area": request.land_area,
            "land_record_found": True,
        }
        conn.execute(
            """INSERT INTO surveys(survey_number,farmer_id,crop,land_area,created_at)
               VALUES(?,?,?,?,?)
               ON CONFLICT(survey_number) DO UPDATE SET
               farmer_id=excluded.farmer_id,crop=excluded.crop,land_area=excluded.land_area""",
            (survey["survey_number"], survey["farmer_id"], survey["crop"], survey["land_area"], now_iso()),
        )
        conn.commit()
        return {"success": True, "message": "Survey number fetched successfully", "survey": survey}
    finally:
        conn.close()


@router.get("/eligibility/{farmer_id}")
def get_farmer_eligibility(
    farmer_id: str,
    crop: str = "Paddy",
    requested_quantity: float = 0,
    claims: dict = Depends(require_role("farmer", "staff", "admin")),
):
    _ensure_farmer_scope(claims, farmer_id)
    conn = db()
    try:
        result = eligibility_calc(conn, farmer_id, crop)
    finally:
        conn.close()
    if requested_quantity > 0:
        result["requested_quantity"] = requested_quantity
        result["eligible"] = requested_quantity <= result["remaining_eligibility"]
        result["status"] = "ELIGIBLE" if result["eligible"] else "NOT ELIGIBLE"
        if not result["eligible"]:
            result["reason"] = (
                f"Requested quantity exceeds remaining eligibility. Maximum: {result['remaining_eligibility']} Q."
            )
    return result


@router.post("/eligibility/check")
def eligibility_check(request: EligibilityCheckRequest, claims: dict = Depends(require_role("farmer"))):
    _ensure_farmer_scope(claims, request.farmer_id)
    conn = db()
    try:
        result = eligibility_calc(conn, request.farmer_id, request.crop)
    finally:
        conn.close()
    requested = request.requested_quantity
    result.update(
        {
            "success": True,
            "survey_number": request.survey_number,
            "requested_quantity": requested,
            "eligible": requested <= result["remaining_eligibility"],
            "status": "ELIGIBLE" if requested <= result["remaining_eligibility"] else "NOT ELIGIBLE",
            "maximum_schedulable": result["remaining_eligibility"],
        }
    )
    if requested > result["remaining_eligibility"]:
        result["reason"] = (
            f"Requested quantity exceeds remaining eligibility. Maximum: {result['remaining_eligibility']} Q."
        )
    return result


@router.post("/eligibility")
def check_eligibility(request: EligibilityRequest, claims: dict = Depends(require_role("farmer"))):
    _ensure_farmer_scope(claims, request.farmer_id)
    conn = db()
    try:
        survey = conn.execute(
            "SELECT * FROM surveys WHERE survey_number=? AND farmer_id=?",
            (request.survey_number.strip(), request.farmer_id),
        ).fetchone()
        if not survey:
            raise HTTPException(400, "Please fetch the survey number first")

        crop = request.crop.strip().title()
        conn.execute(
            "UPDATE surveys SET land_area=?, crop=? WHERE survey_number=? AND farmer_id=?",
            (request.land_area, crop, request.survey_number.strip(), request.farmer_id),
        )
        eligibility_date = canonical_date(request.procurement_date) if request.procurement_date else today_str()
        result = eligibility_calc(
            conn, request.farmer_id, crop, when=eligibility_date, land_area=request.land_area
        )
        conn.commit()
        result.update(
            {
                "success": True,
                "survey_number": request.survey_number,
                "land_area": request.land_area,
                "procurement_date": eligibility_date,
            }
        )
        return result
    finally:
        conn.close()


# ============================================================
# BOOKINGS, STATUS & SYNC
# ============================================================


@router.post("/book-slot")
def book_slot(request: BookingRequest, claims: dict = Depends(require_role("farmer"))):
    _ensure_farmer_scope(claims, request.farmer_id)
    booking_date = canonical_date(request.date)
    conn = db()
    try:
        get_farmer(conn, request.farmer_id)
        if get_setting(conn, "procurement_active", "1") != "1":
            raise HTTPException(400, "Procurement is currently inactive. Slot booking is paused by Admin.")

        if booking_date < today_str():
            raise HTTPException(400, "Cannot book a slot for a past date.")

        proc_start = (get_setting(conn, "procurement_start", "") or "").strip()
        proc_end = (get_setting(conn, "procurement_end", "") or "").strip()
        if proc_start and proc_end and (booking_date < proc_start or booking_date > proc_end):
            raise HTTPException(
                400,
                f"Selected date must be within the active procurement schedule ({display_date(proc_start)} to {display_date(proc_end)}).",
            )

        holiday, reason = is_holiday(conn, booking_date)
        if holiday:
            raise HTTPException(400, f"Procurement is closed on {display_date(booking_date)} ({reason}).")

        code = normalize_centre_code(conn, request.centre)
        centre = get_centre(conn, code)
        crop = request.crop.strip().title()

        if centre["status"] not in ("Open", "Limited") or not centre["active"]:
            raise HTTPException(400, "This centre is currently unavailable.")
        if not accepted_crop(centre, crop):
            raise HTTPException(400, f"{crop} is not accepted at this centre.")

        survey_row = conn.execute(
            "SELECT land_area FROM surveys WHERE farmer_id=? AND lower(crop)=lower(?) ORDER BY created_at DESC LIMIT 1",
            (request.farmer_id, crop),
        ).fetchone()
        if not survey_row or float(survey_row["land_area"] or 0) <= 0:
            raise HTTPException(
                400,
                "Please complete Crop Eligibility with a valid survey number and land area before booking.",
            )

        elig = eligibility_calc(conn, request.farmer_id, crop, booking_date)
        if not elig["eligible"]:
            raise HTTPException(400, elig.get("reason") or f"{crop} is not currently eligible for procurement.")
        if request.quantity > elig["remaining_eligibility"]:
            raise HTTPException(
                400,
                f"Only {elig['remaining_eligibility']} Q is eligible for {crop} on {display_date(booking_date)}.",
            )

        cap, open_ = centre_capacity(conn, code, booking_date)
        booked = scheduled_quantity(conn, code, booking_date)
        if not open_ or request.quantity > max(cap - booked, 0):
            raise HTTPException(
                400,
                f"Only {max(cap - booked, 0)} Q is available on {display_date(booking_date)}.",
            )

        valid_slots = [
            x["slot_label"]
            for x in rows(
                conn.execute(
                    "SELECT slot_label FROM slots WHERE centre_code=? AND active=1 ORDER BY start_time", (code,)
                )
            )
        ]
        if request.slot not in valid_slots:
            raise HTTPException(400, "Invalid or closed slot selected.")

        duplicate = conn.execute(
            """SELECT token FROM bookings
               WHERE farmer_id=? AND booking_date=? AND status NOT IN ('Cancelled','No Show')""",
            (request.farmer_id, booking_date),
        ).fetchone()
        if duplicate:
            raise HTTPException(400, "Farmer already has an active booking for this date.")

        qpos = queue_count(conn, code, booking_date) + 1
        token = f"KQ-{code}-{booking_date.replace('-', '')[2:]}-{uuid.uuid4().hex[:5].upper()}"
        now = now_iso()
        conn.execute(
            """INSERT INTO bookings
            (token,farmer_id,centre_code,crop,booking_date,slot,quantity,queue_position,status,
             procurement_status,declared_quantity,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                token,
                request.farmer_id,
                code,
                crop,
                booking_date,
                request.slot,
                request.quantity,
                qpos,
                "Confirmed",
                "Slot Booked",
                request.quantity,
                now,
            ),
        )
        conn.execute(
            "INSERT INTO payments(token,procurement_id,status,updated_at) VALUES(?,?,?,?)",
            (token, token, "Pending", now),
        )
        audit(conn, request.farmer_id, "farmer", "BOOK_SLOT", "booking", token, "", f"{request.quantity} Q", code)
        conn.commit()

        booking = dict(conn.execute("SELECT * FROM bookings WHERE token=?", (token,)).fetchone())
        booking["estimated_wait_minutes"] = estimated_wait(conn, code, booking_date)
        booking["centre_name"] = centre["name"]
        booking["centre"] = code

        return {
            "success": True,
            "message": "Slot booked successfully",
            "booking": booking,
            "token": token,
            "centre_status": {
                "capacity": cap,
                "booked": booked + request.quantity,
                "remaining": max(cap - booked - request.quantity, 0),
                "queue": qpos,
                "load_percentage": round((booked + request.quantity) / cap * 100, 2) if cap else 100,
                "status": load_status(booked + request.quantity, cap),
            },
        }
    finally:
        conn.close()


@router.get("/booking/{token}")
def get_booking(
    token: str,
    farmer_id: Optional[str] = None,
    staff_id: Optional[str] = None,
    claims: dict = Depends(require_role("farmer", "staff", "admin")),
):
    conn = db()
    try:
        row = conn.execute("SELECT * FROM bookings WHERE token=?", (token,)).fetchone()
        if not row:
            raise HTTPException(404, "Booking not found")
        role = claims.get("role")
        if role == "farmer":
            if row["farmer_id"] != claims.get("sub") or (farmer_id and farmer_id != claims.get("sub")):
                raise HTTPException(403, "You are not authorized to view this booking")
        elif role == "staff":
            sid = staff_id or claims.get("sub")
            staff = conn.execute("SELECT centre FROM staff_users WHERE staff_id=? AND active=1", (sid,)).fetchone()
            if not staff or row["centre_code"] != staff["centre"]:
                raise HTTPException(403, "Staff is not authorized for this booking")
        return {"success": True, "booking": dict(row)}
    finally:
        conn.close()


@router.get("/bookings/farmer/{farmer_id}")
def farmer_bookings(farmer_id: str, claims: dict = Depends(require_role("farmer", "admin"))):
    _ensure_farmer_scope(claims, farmer_id)
    conn = db()
    try:
        get_farmer(conn, farmer_id)
        result = rows(
            conn.execute(
                """SELECT b.*, c.name AS centre_name, p.amount AS payment_amount, p.status AS payment_status, p.reference AS payment_reference
                   FROM bookings b
                   LEFT JOIN centres c ON c.centre_code=b.centre_code
                   LEFT JOIN payments p ON p.token=b.token
                   WHERE b.farmer_id=?
                   ORDER BY b.created_at DESC""",
                (farmer_id,),
            )
        )
        return {"success": True, "bookings": result}
    finally:
        conn.close()


@router.get("/status/{token}")
def procurement_status(
    token: str,
    farmer_id: Optional[str] = None,
    claims: dict = Depends(require_role("farmer", "staff", "admin")),
):
    conn = db()
    try:
        row = conn.execute(
            """SELECT b.*, c.name AS centre_name FROM bookings b
               LEFT JOIN centres c ON c.centre_code=b.centre_code
               WHERE b.token=?""",
            (token,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Booking not found")
        b = dict(row)
        if claims.get("role") == "farmer" and b["farmer_id"] != claims.get("sub"):
            raise HTTPException(403, "You are not authorized to view this status")
        if farmer_id and b["farmer_id"] != farmer_id and claims.get("role") != "admin":
            raise HTTPException(403, "You are not authorized to view this status")
        wait_minutes = (
            0
            if b["procurement_status"] == "Procurement Completed"
            else estimated_wait(conn, b["centre_code"], b["booking_date"])
        )
        return {
            "success": True,
            "token": token,
            "crop": b["crop"],
            "centre": b["centre_code"],
            "centre_name": b.get("centre_name") or b["centre_code"],
            "status": b["procurement_status"],
            "booking_status": b["status"],
            "steps": _status_steps(b["procurement_status"]),
            "estimated_wait_minutes": wait_minutes,
            "booking": b,
        }
    finally:
        conn.close()


@router.get("/sync/{farmer_id}")
def farmer_sync(farmer_id: str, claims: dict = Depends(require_role("farmer"))):
    _ensure_farmer_scope(claims, farmer_id)
    conn = db()
    try:
        get_farmer(conn, farmer_id)
        booking = conn.execute(
            """SELECT * FROM bookings WHERE farmer_id=?
               ORDER BY CASE WHEN status NOT IN ('Cancelled','No Show','Completed')
                             AND procurement_status NOT IN ('Cancelled','No Show','Procurement Completed') THEN 0 ELSE 1 END,
                        datetime(created_at) DESC LIMIT 1""",
            (farmer_id,),
        ).fetchone()
        if not booking:
            return {"success": True, "booking": None, "status": None, "payment": None}
        b = dict(booking)
        p = conn.execute("SELECT * FROM payments WHERE token=?", (b["token"],)).fetchone()
        return {"success": True, "booking": b, "status": b["procurement_status"], "payment": dict(p) if p else None}
    finally:
        conn.close()


# ============================================================
# DELAY / NO-SHOW / RESCHEDULE
# ============================================================


@router.post("/delay")
def report_delay(request: DelayRequest, claims: dict = Depends(require_role("farmer"))):
    _ensure_farmer_scope(claims, request.farmer_id)
    conn = db()
    try:
        b = conn.execute("SELECT * FROM bookings WHERE token=?", (request.token,)).fetchone()
        if not b:
            raise HTTPException(404, "Booking not found")
        if b["farmer_id"] != request.farmer_id:
            raise HTTPException(403, "You are not authorized to modify this booking")

        d = request.delay.strip()
        if d in ("10–20 minutes", "10-20 minutes"):
            decision = "Retain slot"
        elif d in ("20–40 minutes", "20-40 minutes"):
            decision = "Grace period / monitor"
        elif d == "More than 40 minutes":
            decision = "Find new slot"
        elif d.lower() == "cannot reach":
            decision = "Reschedule / release booking"
        else:
            raise HTTPException(400, "Invalid delay option")

        now = now_iso()
        conn.execute(
            """INSERT INTO delays(token,delay,decision,status,updated_at) VALUES(?,?,?,?,?)
               ON CONFLICT(token) DO UPDATE SET
                 delay=excluded.delay,decision=excluded.decision,status='Reported',updated_at=excluded.updated_at""",
            (request.token, d, decision, "Reported", now),
        )
        audit(conn, b["farmer_id"], "farmer", "REPORT_DELAY", "booking", request.token, "", decision, b["centre_code"])
        conn.commit()
        return {
            "success": True,
            "message": "Delay reported successfully",
            "delay": d,
            "decision": decision,
            "slot_retained": decision in ("Retain slot", "Grace period / monitor"),
        }
    finally:
        conn.close()


@router.get("/delay/{token}")
def get_delay(token: str, claims: dict = Depends(require_role("farmer", "staff", "admin"))):
    conn = db()
    try:
        b = conn.execute("SELECT farmer_id, centre_code FROM bookings WHERE token=?", (token,)).fetchone()
        if not b:
            raise HTTPException(404, "Booking not found")
        if claims.get("role") == "farmer" and b["farmer_id"] != claims.get("sub"):
            raise HTTPException(403, "Not authorized")
        if claims.get("role") == "staff" and b["centre_code"] != claims.get("centre"):
            raise HTTPException(403, "Not authorized for this centre")
        row = conn.execute("SELECT * FROM delays WHERE token=?", (token,)).fetchone()
        return {"success": True, "delay": dict(row) if row else {"token": token, "status": "No delay reported"}}
    finally:
        conn.close()


@router.post("/noshow")
def no_show(request: NoShowRequest, claims: dict = Depends(require_role("farmer"))):
    _ensure_farmer_scope(claims, request.farmer_id)
    conn = db()
    try:
        b = conn.execute("SELECT * FROM bookings WHERE token=?", (request.token,)).fetchone()
        if not b:
            raise HTTPException(404, "Booking not found")
        if b["farmer_id"] != request.farmer_id:
            raise HTTPException(403, "You are not authorized to modify this booking")
        action = request.action.lower()
        if action not in ("reschedule", "cancel"):
            raise HTTPException(400, "Action must be reschedule or cancel")

        if action == "cancel":
            conn.execute("UPDATE bookings SET status='Cancelled',procurement_status='Cancelled' WHERE token=?", (request.token,))
            release_booking_vehicles(conn, request.token, "Released")
            audit(conn, b["farmer_id"], "farmer", "CANCEL_BOOKING", "booking", request.token, b["status"], "Cancelled", b["centre_code"])
            conn.commit()
            return {
                "success": True,
                "message": "Booking cancelled and capacity released",
                "status": "Cancelled",
                "released_capacity": b["quantity"],
            }

        available = get_slots(b["centre_code"], b["booking_date"])["available_slots"]
        return {
            "success": True,
            "message": "Rescheduling started",
            "status": "Rescheduling Started",
            "current_booking": dict(b),
            "available_slots": available,
        }
    finally:
        conn.close()


@router.post("/reschedule")
def reschedule_booking(request: RescheduleRequest, claims: dict = Depends(require_role("farmer"))):
    _ensure_farmer_scope(claims, request.farmer_id)
    conn = db()
    try:
        b = conn.execute("SELECT * FROM bookings WHERE token=?", (request.token,)).fetchone()
        if not b:
            raise HTTPException(404, "Booking not found")
        if b["farmer_id"] != request.farmer_id:
            raise HTTPException(403, "You are not authorized to reschedule this booking")
        if b["status"] != "Confirmed" or b["procurement_status"] != "Slot Booked":
            raise HTTPException(
                400,
                f"Only unarrived 'Slot Booked' bookings can be rescheduled (current status: {b['procurement_status']}).",
            )
        slots = get_slots(b["centre_code"], b["booking_date"])["available_slots"]
        if request.slot not in slots:
            raise HTTPException(400, "Selected slot is not available")
        conn.execute(
            "UPDATE bookings SET slot=?,status='Confirmed',procurement_status='Slot Booked' WHERE token=?",
            (request.slot, request.token),
        )
        audit(conn, request.farmer_id, "farmer", "RESCHEDULE_BOOKING", "booking", request.token, b["slot"], request.slot, b["centre_code"])
        conn.commit()
        result = dict(conn.execute("SELECT * FROM bookings WHERE token=?", (request.token,)).fetchone())
        return {"success": True, "message": "Booking rescheduled successfully", "booking": result}
    finally:
        conn.close()


# ============================================================
# PAYMENT & VEHICLES (FARMER)
# ============================================================


@router.get("/payment/{token}")
def payment_status(
    token: str,
    farmer_id: Optional[str] = None,
    claims: dict = Depends(require_role("farmer", "staff", "admin")),
):
    conn = db()
    try:
        b = conn.execute("SELECT * FROM bookings WHERE token=?", (token,)).fetchone()
        p = conn.execute("SELECT * FROM payments WHERE token=?", (token,)).fetchone()
        if not b:
            raise HTTPException(404, "Booking not found")
        if claims.get("role") == "farmer" and b["farmer_id"] != claims.get("sub"):
            raise HTTPException(403, "You are not authorized to view this payment")
        if farmer_id and b["farmer_id"] != farmer_id and claims.get("role") != "admin":
            raise HTTPException(403, "You are not authorized to view this payment")

        pay = (
            dict(p)
            if p
            else {
                "token": token,
                "procurement_id": token,
                "accepted_quantity": b["accepted_quantity"],
                "amount": 0,
                "status": "Pending",
            }
        )
        pay["crop"] = b["crop"]
        pay_status = pay.get("status", "Pending")
        proc_done = b["procurement_status"] == "Procurement Completed"
        timeline = [
            {"step": 1, "title": "Procurement Completed", "status": "completed" if proc_done else "pending"},
            {
                "step": 2,
                "title": "Payment Initiated",
                "status": "completed" if pay_status in ("Processing", "Credited") else "pending",
            },
            {
                "step": 3,
                "title": "Payment Processing",
                "status": "completed" if pay_status == "Credited" else ("current" if pay_status == "Processing" else "pending"),
            },
            {"step": 4, "title": "Payment Credited", "status": "completed" if pay_status == "Credited" else "pending"},
        ]
        return {"success": True, "payment": pay, "timeline": timeline}
    finally:
        conn.close()


@router.post("/vehicle/book")
def book_vehicle(request: VehicleBookingRequest, claims: dict = Depends(require_role("farmer"))):
    _ensure_farmer_scope(claims, request.farmer_id)
    conn = db()
    try:
        get_farmer(conn, request.farmer_id)
        if get_setting(conn, "procurement_active", "1") != "1":
            raise HTTPException(400, "Procurement is currently inactive. Vehicle booking is unavailable.")
        if request.farmer_latitude is None or request.farmer_longitude is None:
            raise HTTPException(400, "Live farmer latitude and longitude are required for vehicle booking.")

        centre_code = (request.centre_code or "").strip().upper()
        if centre_code:
            centre = get_centre(conn, centre_code)
            if centre["status"] not in ("Open", "Limited"):
                raise HTTPException(400, "Selected procurement centre is currently unavailable.")

        latest_booking = conn.execute(
            "SELECT * FROM bookings WHERE farmer_id=? AND status NOT IN ('Cancelled','No Show','Completed') ORDER BY created_at DESC LIMIT 1",
            (request.farmer_id,),
        ).fetchone()
        if not latest_booking:
            raise HTTPException(400, "Book a procurement slot before booking a vehicle.")
        if centre_code and latest_booking["centre_code"] != centre_code:
            raise HTTPException(400, "Vehicle centre must match your active procurement booking.")
        if request.quantity_q > float(latest_booking["quantity"]):
            raise HTTPException(
                400, f"Vehicle load cannot exceed booked crop quantity of {latest_booking['quantity']:g} Q."
            )

        vehicle = conn.execute(
            """SELECT * FROM vehicles
               WHERE available=1 AND active=1 AND max_load_q>=?
               ORDER BY max_load_q ASC, vehicle_id LIMIT 1""",
            (request.quantity_q,),
        ).fetchone()
        if not vehicle:
            raise HTTPException(
                400,
                f"No available vehicle can carry {request.quantity_q:g} Q. Please reduce quantity or wait for another vehicle.",
            )

        # Minimum trip fee ₹200 for <= 2 km; beyond 2 km use configured per-km rate (with ₹200 floor).
        fee = 200.0 if request.distance <= 2 else max(200.0, round(request.distance * float(vehicle["rate_per_km"]), 2))
        booking_id = "VB-" + uuid.uuid4().hex[:8].upper()
        now = now_iso()
        target_centre = centre_code or latest_booking["centre_code"]

        conn.execute(
            """INSERT INTO vehicle_bookings
               (vehicle_booking_id,farmer_id,booking_token,distance,vehicle_id,vehicle_number,vehicle_fee,quantity_q,centre_code,farmer_latitude,farmer_longitude,status,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                booking_id,
                request.farmer_id,
                latest_booking["token"],
                request.distance,
                vehicle["vehicle_id"],
                vehicle["vehicle_number"],
                fee,
                request.quantity_q,
                target_centre,
                request.farmer_latitude,
                request.farmer_longitude,
                "Allotted",
                now,
            ),
        )
        conn.execute("UPDATE vehicles SET available=0 WHERE vehicle_id=?", (vehicle["vehicle_id"],))
        audit(
            conn,
            request.farmer_id,
            "farmer",
            "vehicle_booked",
            "vehicle",
            vehicle["vehicle_id"],
            "",
            f"distance={request.distance},quantity={request.quantity_q},fee={fee}",
            target_centre,
        )
        conn.commit()
        result = dict(conn.execute("SELECT * FROM vehicle_bookings WHERE vehicle_booking_id=?", (booking_id,)).fetchone())
        result.update(
            {
                "max_load_q": vehicle["max_load_q"],
                "rate_per_km": vehicle["rate_per_km"],
                "loaded_quantity_q": request.quantity_q,
            }
        )
        return {"success": True, "message": "Vehicle booked successfully", "vehicle": result}
    finally:
        conn.close()


@router.get("/vehicle/farmer/{farmer_id}")
def farmer_vehicles(farmer_id: str, claims: dict = Depends(require_role("farmer", "admin"))):
    _ensure_farmer_scope(claims, farmer_id)
    conn = db()
    try:
        get_farmer(conn, farmer_id)
        data = rows(
            conn.execute(
                "SELECT * FROM vehicle_bookings WHERE farmer_id=? ORDER BY created_at DESC",
                (farmer_id,),
            )
        )
        return {"success": True, "vehicle_bookings": data}
    finally:
        conn.close()


@router.post("/vehicle/release/{vehicle_booking_id}")
def farmer_release_vehicle(vehicle_booking_id: str, claims: dict = Depends(require_role("farmer", "staff", "admin"))):
    conn = db()
    try:
        vb = conn.execute(
            "SELECT * FROM vehicle_bookings WHERE vehicle_booking_id=?", (vehicle_booking_id,)
        ).fetchone()
        if not vb:
            raise HTTPException(404, "Vehicle booking not found")
        if claims.get("role") == "farmer" and vb["farmer_id"] != claims.get("sub"):
            raise HTTPException(403, "Not authorized to release this vehicle")
        if vb["status"] != "Allotted":
            raise HTTPException(400, f"Vehicle booking is already '{vb['status']}'")
        now = now_iso()
        conn.execute(
            "UPDATE vehicle_bookings SET status='Released', released_at=? WHERE vehicle_booking_id=?",
            (now, vehicle_booking_id),
        )
        if vb["vehicle_id"]:
            conn.execute("UPDATE vehicles SET available=1 WHERE vehicle_id=?", (vb["vehicle_id"],))
        audit(conn, claims.get("sub"), claims.get("role"), "RELEASE_VEHICLE", "vehicle", vb["vehicle_id"], "Allotted", "Released", vb["centre_code"])
        conn.commit()
        return {"success": True, "message": "Vehicle released", "vehicle_booking_id": vehicle_booking_id}
    finally:
        conn.close()


@router.get("/vehicle/{vehicle_booking_id}")
def get_vehicle(vehicle_booking_id: str, claims: dict = Depends(require_role("farmer", "staff", "admin"))):
    conn = db()
    try:
        row = conn.execute(
            "SELECT * FROM vehicle_bookings WHERE vehicle_booking_id=?", (vehicle_booking_id,)
        ).fetchone()
        if not row:
            raise HTTPException(404, "Vehicle booking not found")
        if claims.get("role") == "farmer" and row["farmer_id"] != claims.get("sub"):
            raise HTTPException(403, "Not authorized")
        return {"success": True, "vehicle": dict(row)}
    finally:
        conn.close()


# ============================================================
# FARMER ACCOUNT DETAILS, PIN CHANGE & RE-KYC
# ============================================================

_IFSC_RE = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")


def _safe_farmer_dict(row) -> dict:
    d = dict(row)
    d.pop("pin", None)
    d.pop("aadhaar_ref", None)
    d["mobile_verified"] = bool(d.get("mobile_verified"))
    d["active"] = bool(d.get("active", 1))
    return d


@router.get("/farmer/profile/{farmer_id}")
def get_farmer_profile(farmer_id: str, claims: dict = Depends(require_role("farmer", "staff", "admin"))):
    _ensure_farmer_scope(claims, farmer_id)
    conn = db()
    try:
        farmer = get_farmer(conn, farmer_id)
        return {"success": True, "farmer": _safe_farmer_dict(farmer)}
    finally:
        conn.close()


@router.put("/farmer/profile/{farmer_id}")
def update_farmer_profile(
    farmer_id: str,
    request: FarmerProfileUpdateRequest,
    claims: dict = Depends(require_role("farmer")),
):
    _ensure_farmer_scope(claims, farmer_id)
    name = " ".join((request.name or "").strip().split())
    mobile = (request.mobile or "").strip()
    if len(name) < 2:
        raise HTTPException(400, "Please enter a valid full name (min 2 characters)")
    if not mobile.isdigit() or len(mobile) != 10:
        raise HTTPException(400, "Please enter a valid 10-digit mobile number")

    bank_account_name = " ".join((request.bank_account_name or "").strip().split())
    bank_account_number = "".join((request.bank_account_number or "").strip().split())
    bank_ifsc = (request.bank_ifsc or "").strip().upper()
    bank_name = " ".join((request.bank_name or "").strip().split())
    upi_id = (request.upi_id or "").strip()

    if bank_account_number and (not bank_account_number.isdigit() or not (6 <= len(bank_account_number) <= 20)):
        raise HTTPException(400, "Bank account number must be 6 to 20 digits")
    if bank_ifsc and not _IFSC_RE.match(bank_ifsc):
        raise HTTPException(400, "Invalid IFSC code (expected format like SBIN0001234)")
    if upi_id and "@" not in upi_id:
        raise HTTPException(400, "Invalid UPI ID (must contain @)")

    conn = db()
    try:
        old = get_farmer(conn, farmer_id)
        dup = conn.execute(
            "SELECT farmer_id FROM farmers WHERE mobile=? AND farmer_id!=?",
            (mobile, farmer_id),
        ).fetchone()
        if dup:
            raise HTTPException(409, "Another farmer account is already registered with this mobile number")

        mobile_verified = old["mobile_verified"]
        if mobile != old["mobile"]:
            mobile_verified = 1

        conn.execute(
            """UPDATE farmers
               SET name=?, mobile=?, mobile_verified=?,
                   state=?, district=?, taluka=?, village=?,
                   bank_account_name=?, bank_account_number=?, bank_ifsc=?, bank_name=?, upi_id=?
               WHERE farmer_id=?""",
            (
                name,
                mobile,
                mobile_verified,
                (request.state or "").strip(),
                (request.district or "").strip(),
                (request.taluka or "").strip(),
                (request.village or "").strip(),
                bank_account_name,
                bank_account_number,
                bank_ifsc,
                bank_name,
                upi_id,
                farmer_id,
            ),
        )
        audit(
            conn,
            farmer_id,
            "farmer",
            "UPDATE_PROFILE",
            "farmer",
            farmer_id,
            old["mobile"],
            f"{name} ({mobile}) IFSC={bank_ifsc or '-'}",
        )
        conn.commit()
        updated = get_farmer(conn, farmer_id)
        return {
            "success": True,
            "message": "Account & bank details updated",
            "farmer": _safe_farmer_dict(updated),
        }
    finally:
        conn.close()


@router.post("/farmer/change-pin")
def farmer_change_pin(
    request: FarmerChangePinRequest,
    claims: dict = Depends(require_role("farmer")),
):
    farmer_id = claims.get("sub")
    old_pin = (request.old_pin or "").strip()
    new_pin = (request.new_pin or "").strip()
    confirm_pin = (request.confirm_pin or "").strip()
    if not new_pin.isdigit() or len(new_pin) != 4:
        raise HTTPException(400, "New PIN must be exactly 4 digits")
    if new_pin != confirm_pin:
        raise HTTPException(400, "New PIN and Confirm PIN do not match")
    if old_pin == new_pin:
        raise HTTPException(400, "New PIN must be different from current PIN")

    conn = db()
    try:
        farmer = get_farmer(conn, farmer_id)
        if not verify_pin(old_pin, farmer["pin"]):
            raise HTTPException(401, "Current PIN is incorrect")
        conn.execute(
            "UPDATE farmers SET pin=? WHERE farmer_id=?",
            (hash_pin(new_pin), farmer_id),
        )
        audit(conn, farmer_id, "farmer", "CHANGE_PIN", "farmer", farmer_id, "***", "PIN updated")
        conn.commit()
        return {"success": True, "message": "PIN changed successfully"}
    finally:
        conn.close()


@router.post("/farmer/rekyc/send-otp")
def farmer_rekyc_send_otp(
    request: FarmerRekycStartRequest,
    claims: dict = Depends(require_role("farmer")),
):
    farmer_id = claims.get("sub")
    if EKYC_MODE != "demo":
        raise HTTPException(503, f"eKYC mode '{EKYC_MODE}' is not configured")
    if not request.consent:
        raise HTTPException(400, "Please provide consent for Aadhaar Re-KYC verification")
    digits = normalise_aadhaar(request.aadhaar_number)
    mobile = (request.mobile or "").strip()
    if not mobile.isdigit() or len(mobile) != 10:
        raise HTTPException(400, "Please enter a valid 10-digit mobile number")

    ref = aadhaar_ref(digits)
    masked = mask_aadhaar(digits)
    otp = f"{secrets.randbelow(900000) + 100000}"
    transaction_id = "RKYC-" + uuid.uuid4().hex[:12].upper()
    now = datetime.now(IST)
    expires = (now + timedelta(minutes=10)).isoformat()

    conn = db()
    try:
        get_farmer(conn, farmer_id)
        other = conn.execute(
            "SELECT farmer_id FROM farmers WHERE aadhaar_ref=? AND farmer_id!=?",
            (ref, farmer_id),
        ).fetchone()
        if other:
            raise HTTPException(409, "This Aadhaar number is already linked to another farmer account")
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
        "message": "Demo Re-KYC OTP generated.",
        "mobile": mobile,
        "masked_aadhaar": masked,
    }
    if APP_ENV in ("dev", "demo", "local"):
        resp["demo_otp"] = otp
    return resp


@router.post("/farmer/rekyc/verify")
def farmer_rekyc_verify(
    request: FarmerRekycVerifyRequest,
    claims: dict = Depends(require_role("farmer")),
):
    farmer_id = claims.get("sub")
    txn_id = (request.transaction_id or "").strip()
    conn = db()
    try:
        farmer = get_farmer(conn, farmer_id)
        txn = conn.execute("SELECT * FROM ekyc_transactions WHERE transaction_id=?", (txn_id,)).fetchone()
        if not txn or datetime.now(IST) > datetime.fromisoformat(txn["expires_at"]):
            raise HTTPException(401, "Re-KYC transaction is invalid or expired")
        if not verify_otp_hash(request.otp.strip(), txn["otp_hash"]):
            raise HTTPException(401, "Invalid Re-KYC OTP")

        other = conn.execute(
            "SELECT farmer_id FROM farmers WHERE aadhaar_ref=? AND farmer_id!=?",
            (txn["aadhaar_ref"], farmer_id),
        ).fetchone()
        if other:
            raise HTTPException(409, "This Aadhaar number is already linked to another farmer account")

        verified_at = now_iso()
        conn.execute(
            """UPDATE farmers
               SET aadhaar_ref=?, aadhaar_masked=?, kyc_status='Verified', kyc_verified_at=?, mobile_verified=1
               WHERE farmer_id=?""",
            (txn["aadhaar_ref"], txn["aadhaar_masked"], verified_at, farmer_id),
        )
        conn.execute("DELETE FROM ekyc_transactions WHERE transaction_id=?", (txn_id,))
        audit(
            conn,
            farmer_id,
            "farmer",
            "REKYC_VERIFIED",
            "farmer",
            farmer_id,
            farmer.get("kyc_status", ""),
            f"Verified ({txn['aadhaar_masked']})",
        )
        conn.commit()
        updated = get_farmer(conn, farmer_id)
        return {
            "success": True,
            "message": "Farmer Re-KYC completed successfully!",
            "farmer": _safe_farmer_dict(updated),
        }
    finally:
        conn.close()


