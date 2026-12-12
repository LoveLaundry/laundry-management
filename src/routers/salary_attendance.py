"""salary attendance.py.

Split from `salary.py`; shares router(s) from
`salary_common`.
"""
from ..auth_helper import require_capability
from ..database.main_db import attendance_collection, employees_collection
from ..error_responses import BadRequestError
from ..models import AttendanceBulkDay
from ..money import money
from ..router_utils import log_audit, serialize
from ..services import idempotency
from ..tenancy import assert_same_laundry, resolve_laundry_id, scoped_query
from bson import ObjectId
from datetime import date as date_cls, datetime, timezone
from fastapi import Depends, Query, Request
from typing import Optional
from .salary_common import _get_attendance, _get_company_settings, _get_holiday_dates, _num, _parse_oid, router
import logging
logger = logging.getLogger(__name__)


# â”€â”€ Attendance bulk set â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
@router.post("/attendance/bulk")
async def bulk_set_attendance(
    employee_id: str = Query(...),
    dates: list = Query(...),
    status: str = Query("PRESENT"),
    overtime_hours: float = Query(0),
    current_user: dict = Depends(require_capability("salary:write")),
):
    _parse_oid(employee_id, "employee")
    laundry_id = resolve_laundry_id(current_user)
    emp = await employees_collection().find_one({"_id": ObjectId(employee_id)}, {"attendance_required": 1, "laundry_id": 1})
    assert_same_laundry(emp, laundry_id, "Employee")
    if emp.get("attendance_required") is False:
        raise BadRequestError("Attendance is not required for this employee (fixed salary arrangement)")
    count = 0
    for d in dates:
        doc = {
            "employee_id": employee_id,
            "date": d,
            "status": status,
            "overtime_hours": overtime_hours,
            "check_in_time": None,
            "check_out_time": None,
            "notes": None,
            "laundry_id": laundry_id,
            "created_at": datetime.now(timezone.utc),
        }
        await attendance_collection().update_one(
            scoped_query({"employee_id": employee_id, "date": d}, laundry_id),
            {"$set": doc},
            upsert=True,
        )
        count += 1
    await log_audit(current_user, "bulk-set", "attendance", employee_id, details={"dates": dates, "status": status, "count": count})
    return {"success": True, "count": count}


# â”€â”€ Attendance bulk set for a single day (all employees in one table) â”€â”€â”€â”€â”€â”€
@router.post("/attendance/bulk-day")
async def bulk_day_attendance(
    payload: AttendanceBulkDay,
    current_user: dict = Depends(require_capability("salary:write")),
    request: Request = None,
):
    user_id = str(current_user.get("user_id", ""))
    if await idempotency.was_processed(request, user_id):
        return {"success": True, "count": 0, "duplicate": True}
    laundry_id = resolve_laundry_id(current_user)
    now = datetime.now(timezone.utc)
    date_str = payload.date.isoformat() if hasattr(payload.date, "isoformat") else payload.date
    count = 0
    for rec in payload.records:
        if not rec.employee_id:
            continue
        _parse_oid(rec.employee_id, "employee")
        emp = await employees_collection().find_one({"_id": ObjectId(rec.employee_id)}, {"attendance_required": 1, "laundry_id": 1})
        assert_same_laundry(emp, laundry_id, "Employee")
        if emp.get("attendance_required") is False:
            raise BadRequestError("Attendance is not required for one or more selected employees (fixed salary arrangement)")
        status = (rec.status or "PRESENT").upper()
        doc = {
            "employee_id": rec.employee_id,
            "date": date_str,
            "status": status,
            "overtime_hours": money(_num(rec.overtime_hours)),
            "check_in_time": None,
            "check_out_time": None,
            "notes": None,
            "laundry_id": laundry_id,
            "updated_at": now,
        }
        await attendance_collection().update_one(
            scoped_query({"employee_id": rec.employee_id, "date": date_str}, laundry_id),
            {
                "$set": doc,
                "$setOnInsert": {
                    "employee_id": rec.employee_id,
                    "date": date_str,
                    "created_at": now,
                },
            },
            upsert=True,
        )
        count += 1
    await log_audit(current_user, "bulk-set", "attendance", None, details={"date": date_str, "count": count})
    await idempotency.mark_processed(request, user_id, "attendance_bulk_day", date_str)
    return {"success": True, "count": count}


# â”€â”€ General attendance listing â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
@router.get("/attendance")
async def list_attendance_range(
    employee_id: Optional[str] = Query(None),
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    current_user: dict = Depends(require_capability("salary:read")),
):
    query: dict = {}
    if employee_id:
        query["employee_id"] = employee_id
    if start_date or end_date:
        dateq: dict = {}
        if start_date:
            dateq["$gte"] = start_date
        if end_date:
            dateq["$lte"] = end_date
        query["date"] = dateq
    query = scoped_query(query, resolve_laundry_id(current_user))
    cursor = attendance_collection().find(query).sort("date", 1)
    return [serialize(doc, ["notes"]) async for doc in cursor]


# â”€â”€ Attendance summary (mirrors the salary engine) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
@router.get("/attendance/summary")
async def attendance_summary(
    employee_id: str = Query(...),
    start_date: str = Query(...),
    end_date: str = Query(...),
    current_user: dict = Depends(require_capability("salary:read")),
):
    _parse_oid(employee_id, "employee")
    laundry_id = resolve_laundry_id(current_user)
    settings = await _get_company_settings(laundry_id)
    working_days_pattern = settings.get("working_days_pattern", [0, 1, 2, 3, 4, 5])
    holiday_dates = await _get_holiday_dates(start_date, end_date, laundry_id)

    emp = await employees_collection().find_one({"_id": _parse_oid(employee_id, "employee")})
    assert_same_laundry(emp, laundry_id, "Employee")
    start_dt = date_cls.fromisoformat(start_date)
    end_dt = date_cls.fromisoformat(end_date)
    if emp:
        if emp.get("joined_date"):
            try:
                jd = date_cls.fromisoformat(emp["joined_date"])
                if jd > start_dt:
                    start_dt = jd
            except (ValueError, AttributeError):
                logger.debug("non-fatal error suppressed", exc_info=True)
        if emp.get("leaving_date"):
            try:
                ld = date_cls.fromisoformat(emp["leaving_date"])
                if ld < end_dt:
                    end_dt = ld
            except (ValueError, AttributeError):
                logger.debug("non-fatal error suppressed", exc_info=True)

    records = await _get_attendance(employee_id, start_date, end_date, laundry_id)
    by_date = {rec["date"]: rec for rec in records}

    worked_days = 0.0
    half_days = 0.0
    paid_leave_days = 0.0
    unpaid_leave_days = 0.0
    absent_days = 0.0
    total_ot = 0.0
    holiday_count = 0
    weekend_count = 0
    working_day_count = 0
    daily = []

    day = start_dt
    while day <= end_dt:
        date_str = day.isoformat()
        dow = day.weekday()
        rec = by_date.get(date_str)

        if dow not in working_days_pattern:
            weekend_count += 1
            category = "WEEKEND"
        elif date_str in holiday_dates:
            holiday_count += 1
            category = "HOLIDAY"
        else:
            working_day_count += 1
            category = "WORKING"
            status = (rec or {}).get("status", "ABSENT")
            if status == "PRESENT":
                worked_days += 1
            elif status == "HALF_DAY":
                half_days += 0.5
                absent_days += 0.5
            elif status in ("ON_LEAVE", "PAID_LEAVE"):
                paid_leave_days += 1
            elif status == "UNPAID_LEAVE":
                unpaid_leave_days += 1
            else:
                absent_days += 1

        if rec:
            total_ot += _num(rec.get("overtime_hours"))
            daily.append({
                "date": date_str, "dow": dow, "category": category,
                "status": rec.get("status"),
                "overtime_hours": _num(rec.get("overtime_hours")),
                "check_in_time": rec.get("check_in_time"),
                "check_out_time": rec.get("check_out_time"),
            })
        else:
            daily.append({
                "date": date_str, "dow": dow, "category": category,
                "status": None, "overtime_hours": 0, "check_in_time": None, "check_out_time": None,
            })
        day = date_cls.fromordinal(day.toordinal() + 1)

    return {
        "employee_id": employee_id,
        "start_date": start_dt.isoformat(),
        "end_date": end_dt.isoformat(),
        "calendar_days": (end_dt - start_dt).days + 1,
        "working_day_count": working_day_count,
        "weekend_count": weekend_count,
        "holiday_count": holiday_count,
        "worked_days": worked_days,
        "half_days": half_days,
        "paid_leave_days": paid_leave_days,
        "unpaid_leave_days": unpaid_leave_days,
        "absent_days": absent_days,
        "overtime_hours": total_ot,
        "daily": daily,
    }

