"""Centre Staff API routes: dashboard, workflow, slots, vehicles, SMS, disruptions."""

from __future__ import annotations

from typing import Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException

from auth import require_role
from core import (
    BookingStatusRequest,
    CapacityUpdateRequest,
    CentreUpdateRequest,
    CropStatusRequest,
    DisruptionRequest,
    QualityRequest,
    SlotCreateRequest,
    SlotUpdateRequest,
    StaffDelayRequest,
    StaffNoShowRequest,
    StaffSMSRequest,
    StaffVehicleCreateRequest,
    WeighingRequest,
    audit,
    canonical_date,
    centre_capacity,
    db,
    estimated_wait,
    get_centre,
    get_staff,
    now_iso,
    procured_quantity,
    release_booking_vehicles,
    rows,
    scheduled_quantity,
    send_sms_via_twilio,
    send_whatsapp_via_meta,
    today_str,
)

router = APIRouter()


def _resolve_staff(conn, claims: dict, requested_staff_id: Optional[str] = None) -> dict:
    sid = claims.get("sub")
    if requested_staff_id and requested_staff_id != sid and claims.get("role") != "admin":
        raise HTTPException(403, "Staff identity mismatch")
    return get_staff(conn, requested_staff_id or sid)


@router.get("/staff/dashboard/{staff_id}")
def staff_dashboard(
    staff_id: str,
    date: Optional[str] = None,
    claims: dict = Depends(require_role("staff", "admin")),
):
    conn = db()
    try:
        staff = _resolve_staff(conn, claims, staff_id)
        code = staff["centre"]
        today = today_str()

        if date:
            booking_date = canonical_date(date)
        else:
            next_booking = conn.execute(
                """SELECT booking_date FROM bookings
                   WHERE centre_code=? AND booking_date>=?
                   AND status NOT IN ('Cancelled','No Show')
                   ORDER BY booking_date, queue_position LIMIT 1""",
                (code, today),
            ).fetchone()
            booking_date = canonical_date(next_booking["booking_date"]) if next_booking else today

        centre = get_centre(conn, code)
        cap, open_ = centre_capacity(conn, code, booking_date)
        scheduled = scheduled_quantity(conn, code, booking_date)
        procured = procured_quantity(conn, code, booking_date)
        bookings = rows(
            conn.execute(
                """SELECT b.*, f.name farmer_name, f.mobile
                   FROM bookings b JOIN farmers f ON f.farmer_id=b.farmer_id
                   WHERE b.centre_code=? AND b.booking_date=?
                   ORDER BY b.queue_position""",
                (code, booking_date),
            )
        )
        upcoming_bookings = rows(
            conn.execute(
                """SELECT b.*, f.name farmer_name, f.mobile
                   FROM bookings b JOIN farmers f ON f.farmer_id=b.farmer_id
                   WHERE b.centre_code=? AND b.booking_date>=?
                   AND b.status NOT IN ('Cancelled','No Show')
                   ORDER BY b.booking_date, b.queue_position LIMIT 50""",
                (code, today),
            )
        )

        counts = {
            "scheduled_farmers": len(bookings),
            "arrived": sum(
                b["procurement_status"] in ("Farmer Arrived", "Verification", "Weighing", "Quality Check")
                for b in bookings
            ),
            "waiting": sum(
                b["procurement_status"] in ("Slot Booked", "Farmer Arrived", "Verification") for b in bookings
            ),
            "completed": sum(b["procurement_status"] == "Procurement Completed" for b in bookings),
            "no_shows": sum(b["status"] == "No Show" for b in bookings),
            "delayed": int(
                conn.execute(
                    "SELECT COUNT(*) c FROM delays d JOIN bookings b ON b.token=d.token WHERE b.centre_code=? AND b.booking_date=? AND d.status='Reported'",
                    (code, booking_date),
                ).fetchone()["c"]
            ),
        }
        disruption = conn.execute(
            "SELECT * FROM disruptions WHERE centre_code=? AND active=1 ORDER BY id DESC LIMIT 1", (code,)
        ).fetchone()
        all_slots = rows(
            conn.execute(
                "SELECT slot_id, slot_label, start_time, end_time, active FROM slots WHERE centre_code=? ORDER BY start_time",
                (code,),
            )
        )
        wait_minutes = estimated_wait(conn, code, booking_date)

        return {
            "success": True,
            "staff": {"staff_id": staff["staff_id"], "name": staff["name"], "centre": staff["centre"]},
            "date": booking_date,
            "centre": {
                "centre": code,
                "name": centre["name"],
                "status": centre["status"] if open_ else "Closed",
                "capacity": cap,
                "scheduled": scheduled,
                "procured": procured,
                "remaining": max(cap - scheduled, 0),
                "queue": counts["waiting"],
                "processing_capacity": centre["processing_capacity"],
                "estimated_wait": wait_minutes,
            },
            "today_overview": {
                "capacity": cap,
                "scheduled": scheduled,
                "procured": procured,
                "remaining": max(cap - scheduled, 0),
                **counts,
            },
            "bookings": bookings,
            "upcoming_bookings": upcoming_bookings,
            "slots": all_slots,
            "disruption": dict(disruption) if disruption else None,
            "sync_at": now_iso(),
        }
    finally:
        conn.close()


@router.get("/staff/queue/{staff_id}")
def staff_queue(
    staff_id: str,
    date: Optional[str] = None,
    claims: dict = Depends(require_role("staff", "admin")),
):
    booking_date = canonical_date(date) if date else today_str()
    conn = db()
    try:
        staff = _resolve_staff(conn, claims, staff_id)
        result = rows(
            conn.execute(
                """SELECT b.token,b.farmer_id,f.name farmer,b.crop,b.slot,b.quantity,
                          b.queue_position,b.status,b.procurement_status
                   FROM bookings b JOIN farmers f ON f.farmer_id=b.farmer_id
                   WHERE b.centre_code=? AND b.booking_date=?
                   ORDER BY b.queue_position""",
                (staff["centre"], booking_date),
            )
        )
        return {"success": True, "queue": result}
    finally:
        conn.close()


@router.post("/staff/booking-status")
def staff_booking_status(request: BookingStatusRequest, claims: dict = Depends(require_role("staff"))):
    conn = db()
    try:
        staff = _resolve_staff(conn, claims, request.staff_id)
        b = conn.execute(
            "SELECT * FROM bookings WHERE token=? AND centre_code=?",
            (request.token, staff["centre"]),
        ).fetchone()
        if not b:
            raise HTTPException(404, "Booking not found for this centre")

        action = request.action.strip().lower()
        mapping = {
            "arrived": ("Arrived", "Farmer Arrived"),
            "mark arrived": ("Arrived", "Farmer Arrived"),
            "verify": ("Verified", "Verification"),
            "start processing": ("Processing", "Weighing"),
            "complete": ("Completed", "Procurement Completed"),
        }
        if action not in mapping:
            raise HTTPException(400, "Invalid action")
        new_status, procurement = mapping[action]
        allowed_previous = {
            "arrived": {"Slot Booked"},
            "mark arrived": {"Slot Booked"},
            "verify": {"Farmer Arrived"},
            "start processing": {"Verification"},
            "complete": {"Quality Check"},
        }
        if b["procurement_status"] not in allowed_previous[action]:
            raise HTTPException(400, f"Action '{action}' is not available while booking is '{b['procurement_status']}'.")
        now = now_iso()
        conn.execute(
            """UPDATE bookings SET status=?,procurement_status=?,
               arrived_at=CASE WHEN ?='Farmer Arrived' THEN ? ELSE arrived_at END,
               completed_at=CASE WHEN ?='Procurement Completed' THEN ? ELSE completed_at END
               WHERE token=?""",
            (new_status, procurement, procurement, now, procurement, now, request.token),
        )
        audit(conn, staff["staff_id"], "staff", "UPDATE_BOOKING_STATUS", "booking", request.token, b["procurement_status"], procurement, staff["centre"])
        conn.commit()
        updated = dict(conn.execute("SELECT * FROM bookings WHERE token=?", (request.token,)).fetchone())
        return {"success": True, "booking": updated}
    finally:
        conn.close()


@router.post("/staff/weighing")
def staff_weighing(request: WeighingRequest, claims: dict = Depends(require_role("staff"))):
    conn = db()
    try:
        staff = _resolve_staff(conn, claims, request.staff_id)
        b = conn.execute("SELECT * FROM bookings WHERE token=?", (request.token,)).fetchone()
        if not b:
            raise HTTPException(404, "Booking not found")
        if b["centre_code"] != staff["centre"]:
            raise HTTPException(403, "Unauthorized booking")
        if b["procurement_status"] not in ("Verification", "Weighing"):
            raise HTTPException(400, "Verify the farmer before weighing.")
        if request.weighed_quantity > b["declared_quantity"]:
            raise HTTPException(400, "Weighed quantity cannot exceed declared quantity.")
        conn.execute(
            "UPDATE bookings SET weighed_quantity=?,weighing_started_at=?,procurement_status='Weighing' WHERE token=?",
            (request.weighed_quantity, now_iso(), request.token),
        )
        audit(conn, staff["staff_id"], "staff", "WEIGHING", "booking", request.token, b["weighed_quantity"], request.weighed_quantity, b["centre_code"])
        conn.commit()
        result = dict(conn.execute("SELECT * FROM bookings WHERE token=?", (request.token,)).fetchone())
        return {"success": True, "booking": result}
    finally:
        conn.close()


@router.post("/staff/quality")
def staff_quality(request: QualityRequest, claims: dict = Depends(require_role("staff"))):
    conn = db()
    try:
        staff = _resolve_staff(conn, claims, request.staff_id)
        b = conn.execute("SELECT * FROM bookings WHERE token=?", (request.token,)).fetchone()
        if not b:
            raise HTTPException(404, "Booking not found")
        if b["centre_code"] != staff["centre"]:
            raise HTTPException(403, "Unauthorized booking")
        if b["procurement_status"] != "Weighing":
            raise HTTPException(400, "Complete weighing before quality verification.")
        status = request.quality_status.strip().title()
        if status not in ("Accepted", "Partial", "Rejected"):
            raise HTTPException(400, "Quality status must be Accepted, Partial or Rejected")

        weighed = float(b["weighed_quantity"] or b["declared_quantity"])
        if status == "Rejected":
            accepted = 0.0
        elif status == "Partial":
            if request.accepted_quantity is None or request.accepted_quantity <= 0 or request.accepted_quantity >= weighed:
                raise HTTPException(
                    400,
                    f"For Partial quality, enter accepted quantity strictly between 0 and {weighed:g} Q.",
                )
            accepted = float(request.accepted_quantity)
        else:
            accepted = float(request.accepted_quantity) if request.accepted_quantity is not None else weighed
            if accepted <= 0 or accepted > weighed:
                raise HTTPException(400, "Accepted quantity must be between 0 and weighed quantity.")

        procurement = "Rejected" if status == "Rejected" else "Quality Check"
        conn.execute(
            """UPDATE bookings SET quality_status=?,quality_grade=?,moisture=?,accepted_quantity=?,
               quality_reason=?,procurement_status=? WHERE token=?""",
            (status, request.grade, request.moisture, accepted, request.reason, procurement, request.token),
        )
        if status == "Rejected":
            release_booking_vehicles(conn, request.token, "Released")
        audit(conn, staff["staff_id"], "staff", "QUALITY_CHECK", "booking", request.token, b["quality_status"], status, b["centre_code"])
        conn.commit()
        result = dict(conn.execute("SELECT * FROM bookings WHERE token=?", (request.token,)).fetchone())
        return {"success": True, "booking": result}
    finally:
        conn.close()


@router.post("/staff/complete/{token}")
def staff_complete(
    token: str,
    staff_id: Optional[str] = None,
    claims: dict = Depends(require_role("staff")),
):
    conn = db()
    try:
        staff = _resolve_staff(conn, claims, staff_id)
        b = conn.execute("SELECT * FROM bookings WHERE token=?", (token,)).fetchone()
        if not b or b["centre_code"] != staff["centre"]:
            raise HTTPException(403, "Booking is not assigned to this staff member")
        if b["quality_status"] not in ("Accepted", "Partial"):
            raise HTTPException(400, "Complete quality verification before completing procurement.")
        accepted = float(b["accepted_quantity"] or 0)
        if accepted <= 0:
            raise HTTPException(400, "Accepted quantity must be greater than zero before completion.")

        now = now_iso()
        conn.execute(
            "UPDATE bookings SET procurement_status='Procurement Completed',status='Completed',completed_at=? WHERE token=?",
            (now, token),
        )
        rate_row = conn.execute("SELECT rate_per_q FROM crop_rates WHERE lower(crop)=lower(?)", (b["crop"],)).fetchone()
        rate = float(rate_row["rate_per_q"]) if rate_row else 0.0
        amount = round(accepted * rate, 2)
        conn.execute(
            "UPDATE payments SET accepted_quantity=?,rate_per_q=?,amount=?,status='Processing',updated_at=? WHERE token=?",
            (accepted, rate, amount, now, token),
        )
        release_booking_vehicles(conn, token, "Completed")
        audit(conn, staff["staff_id"], "staff", "COMPLETE_PROCUREMENT", "booking", token, b["procurement_status"], "Procurement Completed", b["centre_code"])
        conn.commit()
        result = dict(conn.execute("SELECT * FROM bookings WHERE token=?", (token,)).fetchone())
        payment = dict(conn.execute("SELECT * FROM payments WHERE token=?", (token,)).fetchone())
        return {"success": True, "booking": result, "payment": payment}
    finally:
        conn.close()


# ============================================================
# CAPACITY, SLOTS, DISRUPTIONS & UPDATES
# ============================================================


@router.post("/staff/capacity")
def staff_capacity(request: CapacityUpdateRequest, claims: dict = Depends(require_role("staff"))):
    conn = db()
    try:
        staff = _resolve_staff(conn, claims, request.staff_id)
        if staff["centre"] != request.centre_code:
            raise HTTPException(403, "Staff is not assigned to this centre")
        c = get_centre(conn, request.centre_code)
        old = {"daily_capacity": c["daily_capacity"], "processing_capacity": c["processing_capacity"]}
        proc = request.processing_capacity if request.processing_capacity is not None else c["processing_capacity"]
        conn.execute(
            "UPDATE centres SET daily_capacity=?,processing_capacity=? WHERE centre_code=?",
            (request.capacity, proc, request.centre_code),
        )
        audit(conn, staff["staff_id"], "staff", "UPDATE_CAPACITY", "centre", request.centre_code, old, {"daily_capacity": request.capacity, "processing_capacity": proc}, request.centre_code)
        conn.commit()
        return {"success": True, "centre": request.centre_code, "daily_capacity": request.capacity, "processing_capacity": proc}
    finally:
        conn.close()


@router.get("/staff/slots/{staff_id}")
def staff_get_slots(staff_id: str, claims: dict = Depends(require_role("staff", "admin"))):
    conn = db()
    try:
        staff = _resolve_staff(conn, claims, staff_id)
        slots = rows(
            conn.execute(
                "SELECT slot_id, centre_code, slot_label, start_time, end_time, active FROM slots WHERE centre_code=? ORDER BY start_time",
                (staff["centre"],),
            )
        )
        return {"success": True, "slots": slots}
    finally:
        conn.close()


@router.post("/staff/slots")
def staff_create_slot(request: SlotCreateRequest, claims: dict = Depends(require_role("staff"))):
    conn = db()
    try:
        staff = _resolve_staff(conn, claims)
        label = request.slot_label.strip()
        if not label:
            raise HTTPException(400, "Slot label is required")
        try:
            cur = conn.execute(
                "INSERT INTO slots(centre_code, slot_label, start_time, end_time, active) VALUES(?,?,?,?,1)",
                (staff["centre"], label, request.start_time.strip(), request.end_time.strip()),
            )
            audit(conn, staff["staff_id"], "staff", "CREATE_SLOT", "slot", cur.lastrowid, "", label, staff["centre"])
            conn.commit()
            return {"success": True, "slot_id": cur.lastrowid, "slot_label": label}
        except Exception as exc:
            raise HTTPException(400, "Slot already exists for this centre") from exc
    finally:
        conn.close()


@router.delete("/staff/slots/{slot_id}")
def staff_delete_slot(slot_id: int, claims: dict = Depends(require_role("staff"))):
    conn = db()
    try:
        staff = _resolve_staff(conn, claims)
        row = conn.execute("SELECT * FROM slots WHERE slot_id=? AND centre_code=?", (slot_id, staff["centre"])).fetchone()
        if not row:
            raise HTTPException(404, "Slot not found")
        conn.execute("DELETE FROM slots WHERE slot_id=?", (slot_id,))
        audit(conn, staff["staff_id"], "staff", "DELETE_SLOT", "slot", slot_id, row["slot_label"], "deleted", staff["centre"])
        conn.commit()
        return {"success": True, "slot_id": slot_id}
    finally:
        conn.close()


@router.post("/staff/slot")
def staff_slot(request: SlotUpdateRequest, claims: dict = Depends(require_role("staff"))):
    conn = db()
    try:
        staff = _resolve_staff(conn, claims, request.staff_id)
        if staff["centre"] != request.centre_code:
            raise HTTPException(403, "Unauthorized centre")
        cur = conn.execute(
            "UPDATE slots SET active=? WHERE centre_code=? AND slot_label=?",
            (1 if request.active else 0, request.centre_code, request.slot),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "Slot not found")
        audit(conn, staff["staff_id"], "staff", "UPDATE_SLOT", "slot", request.slot, "", request.active, request.centre_code)
        conn.commit()
        return {"success": True, "slot": request.slot, "active": request.active}
    finally:
        conn.close()


@router.post("/staff/disruption")
def staff_disruption(request: DisruptionRequest, claims: dict = Depends(require_role("staff"))):
    conn = db()
    try:
        staff = _resolve_staff(conn, claims, request.staff_id)
        if staff["centre"] != request.centre_code:
            raise HTTPException(403, "Unauthorized centre")
        now = now_iso()
        conn.execute("UPDATE disruptions SET active=0,resolved_at=? WHERE centre_code=? AND active=1", (now, request.centre_code))
        conn.execute(
            "INSERT INTO disruptions(centre_code,reason,message,active,created_at) VALUES(?,?,?,?,?)",
            (request.centre_code, request.reason, request.message, 1, now),
        )
        conn.execute("UPDATE centres SET status='Temporarily Unavailable' WHERE centre_code=?", (request.centre_code,))
        audit(conn, staff["staff_id"], "staff", "CENTRE_DISRUPTION", "centre", request.centre_code, "Open", request.reason, request.centre_code)
        conn.commit()
        return {"success": True, "message": "Centre disruption recorded", "centre": request.centre_code}
    finally:
        conn.close()


@router.post("/staff/disruption/resolve/{centre_code}")
def resolve_disruption(
    centre_code: str,
    staff_id: Optional[str] = None,
    claims: dict = Depends(require_role("staff")),
):
    conn = db()
    try:
        staff = _resolve_staff(conn, claims, staff_id)
        if staff["centre"] != centre_code:
            raise HTTPException(403, "Unauthorized")
        now = now_iso()
        conn.execute("UPDATE disruptions SET active=0,resolved_at=? WHERE centre_code=? AND active=1", (now, centre_code))
        conn.execute("UPDATE centres SET status='Open' WHERE centre_code=?", (centre_code,))
        audit(conn, staff["staff_id"], "staff", "RESOLVE_DISRUPTION", "centre", centre_code, "Unavailable", "Open", centre_code)
        conn.commit()
        return {"success": True, "message": "Centre restored"}
    finally:
        conn.close()


@router.post("/staff/updates")
def publish_centre_update(request: CentreUpdateRequest, claims: dict = Depends(require_role("staff"))):
    conn = db()
    try:
        staff = _resolve_staff(conn, claims, request.staff_id)
        now = now_iso()
        cur = conn.execute(
            "INSERT INTO centre_updates(centre_code,title,message,active,created_at) VALUES(?,?,?,?,?)",
            (staff["centre"], request.title.strip(), request.message.strip(), 1, now),
        )
        audit(conn, staff["staff_id"], "staff", "PUBLISH_CENTRE_UPDATE", "centre_update", cur.lastrowid, "", request.message, staff["centre"])
        conn.commit()
        return {"success": True, "update_id": cur.lastrowid}
    finally:
        conn.close()


# ============================================================
# STAFF DELAYS, NO-SHOWS, SMS & VEHICLES
# ============================================================


@router.post("/staff/delay")
def staff_delay(request: StaffDelayRequest, claims: dict = Depends(require_role("staff"))):
    conn = db()
    try:
        staff = _resolve_staff(conn, claims, request.staff_id)
        b = conn.execute("SELECT * FROM bookings WHERE token=?", (request.token,)).fetchone()
        if not b or b["centre_code"] != staff["centre"]:
            raise HTTPException(403, "Unauthorized booking")
        action = request.action.strip().lower()
        if action == "retain":
            decision, status = "Retain slot", "Staff Confirmed"
        elif action == "reschedule":
            decision, status = "Find new slot", "Staff Reschedule Required"
        elif action == "release":
            decision, status = "Reschedule / release booking", "Staff Released"
        else:
            raise HTTPException(400, "Invalid delay action")

        now = now_iso()
        conn.execute(
            """INSERT INTO delays(token,delay,decision,status,updated_at) VALUES(?,?,?,?,?)
               ON CONFLICT(token) DO UPDATE SET decision=excluded.decision,status=excluded.status,updated_at=excluded.updated_at""",
            (request.token, "Staff Review", decision, status, now),
        )
        if action == "release":
            conn.execute("UPDATE bookings SET status='Cancelled',procurement_status='Cancelled' WHERE token=?", (request.token,))
            release_booking_vehicles(conn, request.token, "Released")
        audit(conn, staff["staff_id"], "staff", "MANAGE_DELAY", "booking", request.token, b["status"], decision, b["centre_code"])
        conn.commit()
        return {"success": True, "token": request.token, "decision": decision, "status": status}
    finally:
        conn.close()


def _validate_staff_notification_booking(conn, staff: dict, token: str, custom_message: Optional[str], channel: str):
    booking = conn.execute(
        "SELECT b.*, f.name farmer_name, f.mobile FROM bookings b JOIN farmers f ON f.farmer_id=b.farmer_id WHERE b.token=? AND b.centre_code=?",
        (token, staff["centre"]),
    ).fetchone()
    if not booking:
        raise HTTPException(404, "Booking not found for this staff centre")

    today_india = today_str()
    if booking["booking_date"] != today_india:
        raise HTTPException(400, f"{channel} can be sent only on the booking day ({booking['booking_date']}).")
    if booking["status"] in ("Cancelled", "No Show") or booking["procurement_status"] in ("Cancelled", "No Show"):
        raise HTTPException(400, f"{channel} cannot be sent for a cancelled or no-show booking.")

    default_message = (
        f"KisanQ: Hello {booking['farmer_name']}, your crop procurement booking "
        f"{booking['token']} ({booking['crop']}, {booking['quantity']} Q) is scheduled today at "
        f"{booking['centre_code']} during {booking['slot']}. Please reach the centre on time."
    )
    message = (custom_message or default_message).strip()
    if not message:
        raise HTTPException(400, f"{channel} message cannot be empty")
    if len(message) > 480:
        raise HTTPException(400, f"{channel} message is too long. Keep it within 480 characters.")
    return booking, message


@router.post("/staff/send-sms")
def staff_send_sms(request: StaffSMSRequest, claims: dict = Depends(require_role("staff"))):
    conn = db()
    try:
        staff = _resolve_staff(conn, claims, request.staff_id)
        booking, message = _validate_staff_notification_booking(conn, staff, request.token, request.message, "SMS")
        provider = send_sms_via_twilio(booking["mobile"], message)
        now = now_iso()
        sid = provider.get("sid") or ""
        conn.execute(
            "INSERT INTO sms_logs(token,staff_id,mobile,message,provider_sid,status,sent_at) VALUES(?,?,?,?,?,?,?)",
            (request.token, staff["staff_id"], booking["mobile"], message, sid, "Sent", now),
        )
        audit(conn, staff["staff_id"], "staff", "SEND_SMS", "booking", request.token, "", message, staff["centre"])
        conn.commit()
        return {
            "success": True,
            "message": "SMS sent successfully",
            "token": request.token,
            "mobile": booking["mobile"],
            "provider_message_id": sid,
            "sent_at": now,
        }
    finally:
        conn.close()


@router.post("/staff/send-whatsapp")
def staff_send_whatsapp(request: StaffSMSRequest, claims: dict = Depends(require_role("staff"))):
    """Send queue alert via Meta WhatsApp Cloud API (if configured) or return free wa.me click-to-chat link."""
    conn = db()
    try:
        staff = _resolve_staff(conn, claims, request.staff_id)
        booking, message = _validate_staff_notification_booking(conn, staff, request.token, request.message, "WhatsApp")
        wa_res = send_whatsapp_via_meta(booking["mobile"], message)
        now = now_iso()
        status_label = "WhatsApp Sent" if wa_res["sent"] else "WhatsApp Link Opened"
        conn.execute(
            "INSERT INTO sms_logs(token,staff_id,mobile,message,provider_sid,status,sent_at) VALUES(?,?,?,?,?,?,?)",
            (request.token, staff["staff_id"], booking["mobile"], message, wa_res.get("message_id", ""), status_label, now),
        )
        audit(conn, staff["staff_id"], "staff", "SEND_WHATSAPP", "booking", request.token, "", wa_res["mode"], staff["centre"])
        conn.commit()
        return {
            "success": True,
            "sent": wa_res["sent"],
            "mode": wa_res["mode"],
            "wa_link": wa_res["wa_link"],
            "token": request.token,
            "mobile": booking["mobile"],
            "message": (
                "WhatsApp sent via Meta Cloud API."
                if wa_res["sent"]
                else "Free WhatsApp link ready — opens directly in WhatsApp."
            ),
            "sent_at": now,
        }
    finally:
        conn.close()


@router.get("/staff/sms-logs/{staff_id}")
def staff_sms_logs(staff_id: str, claims: dict = Depends(require_role("staff", "admin"))):
    conn = db()
    try:
        staff = _resolve_staff(conn, claims, staff_id)
        logs = rows(
            conn.execute(
                """SELECT s.* FROM sms_logs s
                   JOIN bookings b ON b.token=s.token
                   WHERE b.centre_code=?
                   ORDER BY s.sent_at DESC LIMIT 50""",
                (staff["centre"],),
            )
        )
        return {"success": True, "logs": logs}
    finally:
        conn.close()


@router.post("/staff/noshow")
def staff_noshow(request: StaffNoShowRequest, claims: dict = Depends(require_role("staff"))):
    conn = db()
    try:
        staff = _resolve_staff(conn, claims, request.staff_id)
        b = conn.execute("SELECT * FROM bookings WHERE token=?", (request.token,)).fetchone()
        if not b or b["centre_code"] != staff["centre"]:
            raise HTTPException(403, "Unauthorized booking")
        if b["status"] in ("Completed", "Cancelled", "No Show"):
            raise HTTPException(400, "Booking is already closed")
        conn.execute("UPDATE bookings SET status='No Show',procurement_status='No Show' WHERE token=?", (request.token,))
        release_booking_vehicles(conn, request.token, "Released")
        audit(conn, staff["staff_id"], "staff", "MARK_NO_SHOW", "booking", request.token, b["status"], "No Show", b["centre_code"])
        conn.commit()
        return {"success": True, "token": request.token, "status": "No Show", "released_capacity": b["quantity"]}
    finally:
        conn.close()


@router.get("/staff/vehicles")
def staff_vehicles(staff_id: Optional[str] = None, claims: dict = Depends(require_role("staff", "admin"))):
    conn = db()
    try:
        if claims.get("role") == "staff":
            _resolve_staff(conn, claims, staff_id)
        data = rows(conn.execute("SELECT * FROM vehicles ORDER BY vehicle_number"))
        return {"success": True, "vehicles": data}
    finally:
        conn.close()


@router.post("/staff/vehicles")
def staff_add_vehicle(request: StaffVehicleCreateRequest, claims: dict = Depends(require_role("staff"))):
    conn = db()
    try:
        staff = _resolve_staff(conn, claims, request.staff_id)
        vid = "VEH-" + uuid.uuid4().hex[:8].upper()
        try:
            conn.execute(
                "INSERT INTO vehicles(vehicle_id,vehicle_number,available,rate_per_km,created_at,max_load_q,active) VALUES(?,?,?,?,?,?,1)",
                (vid, request.vehicle_number.strip().upper(), 1 if request.available else 0, request.rate_per_km, now_iso(), request.max_load_q),
            )
            audit(conn, staff["staff_id"], "staff", "vehicle_added", "vehicle", vid, "", request.vehicle_number, staff["centre"])
            conn.commit()
        except Exception as exc:
            raise HTTPException(400, "Vehicle number already exists") from exc
        return {"success": True, "vehicle_id": vid}
    finally:
        conn.close()


@router.post("/staff/vehicles/{vehicle_id}/status")
def staff_vehicle_status(vehicle_id: str, request: CropStatusRequest, claims: dict = Depends(require_role("staff"))):
    conn = db()
    try:
        staff = _resolve_staff(conn, claims, request.admin_id)
        row = conn.execute("SELECT active FROM vehicles WHERE vehicle_id=?", (vehicle_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Vehicle not found")
        conn.execute(
            "UPDATE vehicles SET active=?,available=CASE WHEN ?=1 THEN available ELSE 0 END WHERE vehicle_id=?",
            (int(request.active), int(request.active), vehicle_id),
        )
        audit(conn, staff["staff_id"], "staff", "vehicle_status", "vehicle", vehicle_id, str(row["active"]), str(int(request.active)), staff["centre"])
        conn.commit()
        return {"success": True, "active": request.active}
    finally:
        conn.close()


@router.post("/staff/vehicles/{vehicle_id}/availability")
def staff_vehicle_availability(vehicle_id: str, request: CropStatusRequest, claims: dict = Depends(require_role("staff"))):
    conn = db()
    try:
        staff = _resolve_staff(conn, claims, request.admin_id)
        row = conn.execute("SELECT * FROM vehicles WHERE vehicle_id=?", (vehicle_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Vehicle not found")
        if not row["active"]:
            raise HTTPException(400, "Vehicle is inactive")
        conn.execute("UPDATE vehicles SET available=? WHERE vehicle_id=?", (int(request.active), vehicle_id))
        audit(conn, staff["staff_id"], "staff", "vehicle_availability", "vehicle", vehicle_id, row["available"], int(request.active), staff["centre"])
        conn.commit()
        return {"success": True, "available": bool(request.active)}
    finally:
        conn.close()

