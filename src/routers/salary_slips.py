"""salary slips.py.

Split from `salary.py`; shares router(s) from
`salary_common`.
"""
from ..app_time import UTC, naive_stamp, today_str
from ..auth_helper import require_capability
from ..crypto_helper import decrypt_dict
from ..database.main_db import employees_collection, salary_advances_collection, salary_slips_collection
from ..error_responses import BadRequestError, ConflictError, NotFoundError
from ..models import SalarySlipCreate, SalarySlipUpdate
from ..money import money
from ..router_utils import log_audit, serialize
from ..tenancy import assert_same_laundry, owned_filter, resolve_laundry_id, scoped_query
from bson import ObjectId
from datetime import datetime, timezone
from fastapi import Depends, Query
from typing import Optional
from .salary_common import EMPLOYEE_SENSITIVE, SALARY_SENSITIVE, _find_overlapping_slip, _num, _parse_oid, _validate_advance_details, router


@router.post("/salary/slip")
async def create_salary_slip(
    payload: SalarySlipCreate,
    current_user: dict = Depends(require_capability("salary:write")),
):
    emp_oid = _parse_oid(payload.employee_id, "employee")
    laundry_id = resolve_laundry_id(current_user)
    emp = await employees_collection().find_one({"_id": emp_oid})
    assert_same_laundry(emp, laundry_id, "Employee")
    if not emp:
        raise NotFoundError("Employee", payload.employee_id)

    if payload.period_end < payload.period_start:
        raise BadRequestError("Period end cannot be before period start")

    period_start_str = payload.period_start.isoformat() if hasattr(payload.period_start, "isoformat") else str(payload.period_start)
    period_end_str = payload.period_end.isoformat() if hasattr(payload.period_end, "isoformat") else str(payload.period_end)

    existing = await _find_overlapping_slip(payload.employee_id, period_start_str, period_end_str, laundry_id)
    if existing:
        raise ConflictError(
            f"Dates {period_start_str} to {period_end_str} are already covered by a previous salary slip "
            f"(ID: {str(existing['_id'])}, {existing.get('period_start')} to {existing.get('period_end')}, "
            f"status: {existing.get('status')}). A new slip may only cover dates not included in any previous slip."
        )

    advance_details, advance_deductions = await _validate_advance_details(
        payload.advance_details or [], period_start_str, laundry_id,
    )
    if advance_details:
        payload = payload.model_copy(update={"advance_deductions": advance_deductions})

    emp_decrypted = decrypt_dict(emp, EMPLOYEE_SENSITIVE)
    emp_name = emp_decrypted.get("name", "Unknown")
    salary_type = emp.get("salary_type", "MONTHLY")

    slip_count_for_emp = await salary_slips_collection().count_documents(
        scoped_query({"employee_id": payload.employee_id}, laundry_id)
    )
    emp_code = emp.get("employee_code") or f"EMP{slip_count_for_emp + 1:03d}"
    slip_number = f"{emp_code}-{period_start_str[:7].replace('-', '')}-{slip_count_for_emp + 1:04d}"

    if _num(payload.base_salary_for_period) > 0:
        base_for_period = money(_num(payload.base_salary_for_period))
    else:
        base_for_period = money(
            _num(payload.adjusted_base_salary) * _num(payload.worked_days) / max(_num(payload.calendar_days), 1))

    total_earnings = money(
        base_for_period
        + _num(payload.overtime_pay)
        + _num(payload.extra_work_total)
        + _num(payload.allowances)
        + _num(payload.bonus)
        + _num(payload.other_payments))

    total_deductions = money(
        _num(payload.epf_employee)
        + _num(payload.advance_deductions)
        + _num(payload.loan_deduction)
        + _num(payload.other_deductions))

    net_salary = money(total_earnings - total_deductions)

    doc = {
        "employee_id": payload.employee_id,
        "employee_name": emp_name,
        "salary_type": salary_type,
        "period_type": payload.period_type,
        "period_start": period_start_str,
        "period_end": period_end_str,
        "basic_salary": money(_num(payload.basic_salary)),
        "adjusted_base_salary": money(_num(payload.adjusted_base_salary)),
        "base_salary_for_period": base_for_period,
        "calendar_days": payload.calendar_days,
        "working_days": payload.working_days,
        "worked_days": money(_num(payload.worked_days)),
        "absent_days": money(_num(payload.absent_days)),
        "leave_days": money(_num(payload.leave_days)),
        "holiday_count": payload.holiday_count,
        "weekend_count": payload.weekend_count,
        "overtime_hours": money(_num(payload.overtime_hours)),
        "overtime_rate": money(_num(payload.overtime_rate)),
        "overtime_pay": money(_num(payload.overtime_pay)),
        "allowances": money(_num(payload.allowances)),
        "allowance_details": payload.allowance_details or [],
        "bonus": money(_num(payload.bonus)),
        "other_payments": money(_num(payload.other_payments)),
        "components": payload.components or [],
        "attendance_required": bool(payload.attendance_required),
        "calculation_method": payload.calculation_method or "MONTHLY_ATTENDANCE",
        "extra_work_total": money(_num(payload.extra_work_total)),
        "extra_work_details": payload.extra_work_details or [],
        "epf_employee": money(_num(payload.epf_employee)),
        "epf_employer": money(_num(payload.epf_employer)),
        "etf_employer": money(_num(payload.etf_employer)),
        "epf_base": (payload.epf_base or "ADJUSTED").upper(),
        "total_earnings": total_earnings,
        "advance_deductions": money(_num(payload.advance_deductions)),
        "advance_details": advance_details,
        "loan_deduction": money(_num(payload.loan_deduction)),
        "other_deductions": money(_num(payload.other_deductions)),
        "total_deductions": total_deductions,
        "gross_salary": total_earnings,
        "net_salary": net_salary,
        "amount_paid": money(_num(payload.amount_paid)),
        "paid": bool(payload.amount_paid and payload.amount_paid > 0),
        "paid_date": payload.paid_date.isoformat() if payload.paid_date else None,
        "status": payload.status,
        "slip_number": slip_number,
        "notes": (payload.notes or "").strip() or None,
        "laundry_id": laundry_id,
        "created_by": str(current_user.get("user_id", "")),
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }

    result = await salary_slips_collection().insert_one(doc)

    for adv_detail in advance_details:
        adv_id = adv_detail.get("advance_id")
        if adv_id and ObjectId.is_valid(adv_id):
            deducted_amt = _num(adv_detail.get("amount_deducted"))
            await salary_advances_collection().update_one(
                owned_filter(ObjectId(adv_id), laundry_id),
                {
                    "$inc": {"total_deducted": deducted_amt, "outstanding": -deducted_amt},
                    "$push": {
                        "deductions": {
                            "salary_slip_id": str(result.inserted_id),
                            "amount": deducted_amt,
                            "date": period_start_str,
                        }
                    },
                    "$set": {"updated_at": datetime.now(timezone.utc)},
                },
            )
            adv = await salary_advances_collection().find_one(owned_filter(ObjectId(adv_id), laundry_id))
            if adv and _num(adv.get("outstanding")) <= 0:
                await salary_advances_collection().update_one(
                    owned_filter(ObjectId(adv_id), laundry_id),
                    {"$set": {"status": "FULLY_DEDUCTED", "outstanding": 0, "updated_at": datetime.now(timezone.utc)}},
                )

    await log_audit(current_user,
        "create", "salary_slip", str(result.inserted_id),
        details={"employee_id": payload.employee_id, "period": period_start_str, "net": net_salary, "slip_number": slip_number},
    )

    doc["_id"] = result.inserted_id
    return serialize(doc, SALARY_SENSITIVE)


# â”€â”€ List salary slips â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
@router.get("/salary/slips")
async def list_salary_slips(
    employee_id: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    year: Optional[int] = Query(None),
    month: Optional[int] = Query(None),
    deleted: bool = Query(False),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    current_user: dict = Depends(require_capability("salary:read")),
):
    query: dict = {}
    if employee_id:
        query["employee_id"] = employee_id
    if status:
        query["status"] = status
    elif deleted:
        query["status"] = "DELETED"
    else:
        query["status"] = {"$ne": "DELETED"}
    if year:
        query["period_start"] = {"$regex": f"^{year:04d}-"}
    if month and year:
        query["period_start"] = {"$regex": f"^{year:04d}-{month:02d}-"}

    query = scoped_query(query, resolve_laundry_id(current_user))
    total = await salary_slips_collection().count_documents(query)
    cursor = salary_slips_collection().find(query).sort("created_at", -1).skip(offset).limit(limit)
    items = [serialize(doc, SALARY_SENSITIVE) async for doc in cursor]
    return {"items": items, "total": total, "limit": limit, "offset": offset}


# â”€â”€ Get single salary slip â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
@router.get("/salary/slips/{slip_id}")
async def get_salary_slip(
    slip_id: str,
    current_user: dict = Depends(require_capability("salary:read")),
):
    oid = _parse_oid(slip_id, "slip")
    doc = await salary_slips_collection().find_one({"_id": oid})
    assert_same_laundry(doc, resolve_laundry_id(current_user), "Salary slip")
    if not doc:
        raise NotFoundError("Salary slip", slip_id)
    return serialize(doc, SALARY_SENSITIVE)


# â”€â”€ Update salary slip â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
@router.put("/salary/slips/{slip_id}")
async def update_salary_slip(
    slip_id: str,
    payload: SalarySlipUpdate,
    current_user: dict = Depends(require_capability("salary:write")),
):
    oid = _parse_oid(slip_id, "slip")
    laundry_id = resolve_laundry_id(current_user)
    existing = await salary_slips_collection().find_one({"_id": oid})
    assert_same_laundry(existing, laundry_id, "Salary slip")
    if not existing:
        raise NotFoundError("Salary slip", slip_id)
    if existing.get("status") == "CANCELLED":
        raise BadRequestError("Cannot edit a cancelled salary slip")
    if existing.get("status") == "DELETED":
        raise BadRequestError("Cannot edit a deleted salary slip")

    updates = payload.model_dump(exclude_none=True)
    for k in ["basic_salary", "adjusted_base_salary", "base_salary_for_period", "worked_days", "absent_days", "leave_days",
              "overtime_hours", "overtime_rate", "overtime_pay", "allowances", "extra_work_total",
              "bonus", "other_payments",
              "epf_employee", "epf_employer", "etf_employer", "advance_deductions", "loan_deduction",
              "other_deductions", "amount_paid"]:
        if k in updates:
            updates[k] = money(float(updates[k]))

    if "paid_date" in updates and updates["paid_date"] is not None:
        updates["paid_date"] = updates["paid_date"].isoformat() if hasattr(updates["paid_date"], "isoformat") else updates["paid_date"]

    base = {**existing, **updates}
    base_for_period = _num(base.get("base_salary_for_period"))
    if base_for_period <= 0:
        base_for_period = money(
            _num(base.get("adjusted_base_salary")) * _num(base.get("worked_days")) / max(_num(base.get("calendar_days", 30)), 1))
    total_earnings = money(
        base_for_period
        + _num(base.get("overtime_pay"))
        + _num(base.get("extra_work_total"))
        + _num(base.get("allowances"))
        + _num(base.get("bonus"))
        + _num(base.get("other_payments")))
    total_deductions = money(
        _num(base.get("epf_employee"))
        + _num(base.get("advance_deductions"))
        + _num(base.get("loan_deduction"))
        + _num(base.get("other_deductions")))
    net_salary = money(total_earnings - total_deductions)

    updates["total_earnings"] = total_earnings
    updates["gross_salary"] = total_earnings
    updates["total_deductions"] = total_deductions
    updates["net_salary"] = net_salary
    updates["updated_at"] = datetime.now(timezone.utc)

    await salary_slips_collection().update_one(owned_filter(oid, laundry_id), {"$set": updates})
    await log_audit(current_user,
        "update", "salary_slip", slip_id, details={"net": net_salary},
    )
    updated = await salary_slips_collection().find_one(owned_filter(oid, laundry_id))
    return serialize(updated, SALARY_SENSITIVE)


# â”€â”€ Finalize salary slip â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
@router.post("/salary/slips/{slip_id}/finalize")
async def finalize_salary_slip(
    slip_id: str,
    current_user: dict = Depends(require_capability("salary:write")),
):
    oid = _parse_oid(slip_id, "slip")
    laundry_id = resolve_laundry_id(current_user)
    existing = await salary_slips_collection().find_one({"_id": oid})
    assert_same_laundry(existing, laundry_id, "Salary slip")
    if not existing:
        raise NotFoundError("Salary slip", slip_id)
    if existing.get("status") == "FINALIZED":
        raise BadRequestError("Salary slip is already finalized")
    if existing.get("status") == "CANCELLED":
        raise BadRequestError("Cannot finalize a cancelled salary slip")
    if existing.get("status") == "DELETED":
        raise BadRequestError("Cannot finalize a deleted salary slip")

    await salary_slips_collection().update_one(
        owned_filter(oid, laundry_id),
        {"$set": {"status": "FINALIZED", "updated_at": datetime.now(timezone.utc)}},
    )
    await log_audit(current_user,
        "finalize", "salary_slip", slip_id, details={},
    )
    return {"success": True, "status": "FINALIZED"}


# â”€â”€ Cancel salary slip â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
@router.post("/salary/slips/{slip_id}/cancel")
async def cancel_salary_slip(
    slip_id: str,
    current_user: dict = Depends(require_capability("salary:write")),
):
    oid = _parse_oid(slip_id, "slip")
    laundry_id = resolve_laundry_id(current_user)
    existing = await salary_slips_collection().find_one({"_id": oid})
    assert_same_laundry(existing, laundry_id, "Salary slip")
    if not existing:
        raise NotFoundError("Salary slip", slip_id)
    if existing.get("status") == "CANCELLED":
        raise BadRequestError("Salary slip is already cancelled")
    if existing.get("status") == "DELETED":
        raise BadRequestError("Cannot cancel a deleted salary slip")

    for adv_detail in (existing.get("advance_details") or []):
        adv_id = adv_detail.get("advance_id")
        if adv_id and ObjectId.is_valid(adv_id):
            deducted_amt = _num(adv_detail.get("amount_deducted"))
            await salary_advances_collection().update_one(
                owned_filter(ObjectId(adv_id), laundry_id),
                {
                    "$inc": {"total_deducted": -deducted_amt, "outstanding": deducted_amt},
                    "$pull": {"deductions": {"salary_slip_id": slip_id}},
                    "$set": {"status": "OUTSTANDING", "updated_at": datetime.now(timezone.utc)},
                },
            )

    await salary_slips_collection().update_one(
        owned_filter(oid, laundry_id),
        {"$set": {"status": "CANCELLED", "updated_at": datetime.now(timezone.utc)}},
    )
    await log_audit(current_user,
        "cancel", "salary_slip", slip_id, details={},
    )
    return {"success": True, "status": "CANCELLED"}


# â”€â”€ Delete salary slip (soft delete â€” only cancelled slips) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
@router.delete("/salary/slips/{slip_id}")
async def delete_salary_slip(
    slip_id: str,
    current_user: dict = Depends(require_capability("salary:write")),
):
    oid = _parse_oid(slip_id, "slip")
    laundry_id = resolve_laundry_id(current_user)
    existing = await salary_slips_collection().find_one({"_id": oid})
    assert_same_laundry(existing, laundry_id, "Salary slip")
    if not existing:
        raise NotFoundError("Salary slip", slip_id)
    if existing.get("status") == "DELETED":
        raise BadRequestError("Salary slip is already deleted")
    if existing.get("status") != "CANCELLED":
        raise BadRequestError("Only a cancelled salary slip can be deleted")

    await salary_slips_collection().update_one(
        owned_filter(oid, laundry_id),
        {"$set": {
            "status": "DELETED",
            "deleted_at": naive_stamp(datetime.now(UTC)),
            "updated_at": datetime.now(timezone.utc),
        }},
    )
    await log_audit(current_user,
        "delete", "salary_slip", slip_id, details={},
    )
    return {"success": True, "status": "DELETED"}


# â”€â”€ Mark salary slip as paid â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
@router.post("/salary/slips/{slip_id}/pay")
async def mark_salary_paid(
    slip_id: str,
    amount: float = Query(...),
    current_user: dict = Depends(require_capability("salary:write")),
):
    oid = _parse_oid(slip_id, "slip")
    laundry_id = resolve_laundry_id(current_user)
    existing = await salary_slips_collection().find_one({"_id": oid})
    assert_same_laundry(existing, laundry_id, "Salary slip")
    if not existing:
        raise NotFoundError("Salary slip", slip_id)
    if existing.get("status") == "CANCELLED":
        raise BadRequestError("Cannot pay a cancelled salary slip")
    if existing.get("status") == "DELETED":
        raise BadRequestError("Cannot pay a deleted salary slip")
    if amount <= 0:
        raise BadRequestError("Payment amount must be greater than zero")

    await salary_slips_collection().update_one(
        owned_filter(oid, laundry_id),
        {"$set": {
            "amount_paid": money(amount),
            "paid": True,
            "paid_date": today_str(),
            "updated_at": datetime.now(timezone.utc),
        }},
    )
    await log_audit(current_user,
        "pay", "salary_slip", slip_id, details={"amount": amount},
    )
    return {"success": True}


# â”€â”€ Salary history summary for an employee â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
@router.get("/employees/{employee_id}/salary-history")
async def employee_salary_history(
    employee_id: str,
    current_user: dict = Depends(require_capability("salary:read")),
):
    _parse_oid(employee_id, "employee")
    query = scoped_query(
        {"employee_id": employee_id, "status": {"$ne": "DELETED"}},
        resolve_laundry_id(current_user),
    )
    cursor = salary_slips_collection().find(query).sort("period_start", -1)
    return [serialize(doc, SALARY_SENSITIVE) async for doc in cursor]

