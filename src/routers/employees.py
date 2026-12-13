from datetime import datetime, timezone
import logging
from typing import Optional

logger = logging.getLogger(__name__)

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query

from ..money import money
from ..auth_helper import require_capability
from ..tenancy import assert_same_laundry, owned_filter, resolve_laundry_id, scoped_query
from ..database.main_db import employees_collection, salaries_collection, attendance_collection
from ..models import EmployeeCreate, EmployeeUpdate, SalaryCreate, SalaryUpdate, AttendanceCreate, AttendanceUpdate
from ..crypto_helper import encrypt_dict, decrypt_dict, get_search_token, encrypt_fields_for_update
from ..router_utils import serialize, log_audit
from ..app_time import this_year
from ..error_responses import BadRequestError, ConflictError

router = APIRouter(tags=["Employees & Salaries"])

SENSITIVE_FIELDS = ["name", "phone", "nic", "notes"]
SALARY_SENSITIVE = ["notes"]


def _num(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


# ---------------- Employees ----------------
@router.get("/employees")
async def list_employees(
    search: Optional[str] = Query(None),
    current_user: dict = Depends(require_capability("employee:read")),
):
    query: dict = {}
    if search:
        query["name_search"] = get_search_token(search)
    query = scoped_query(query, resolve_laundry_id(current_user))
    cursor = employees_collection().find(query).sort("created_at", -1)
    return [serialize(doc, SENSITIVE_FIELDS) async for doc in cursor]


@router.get("/employees/{employee_id}")
async def get_employee(
    employee_id: str,
    current_user: dict = Depends(require_capability("employee:read")),
):
    oid = ObjectId(employee_id) if ObjectId.is_valid(employee_id) else None
    if not oid:
        raise HTTPException(status_code=404, detail="Employee not found")
    doc = await employees_collection().find_one({"_id": oid})
    assert_same_laundry(doc, resolve_laundry_id(current_user), "Employee")
    return serialize(doc, SENSITIVE_FIELDS)


@router.post("/employees")
async def create_employee(
    payload: EmployeeCreate,
    current_user: dict = Depends(require_capability("employee:write")),
):
    if not payload.name.strip():
        raise BadRequestError("Employee name is required")
    laundry_id = resolve_laundry_id(current_user)
    doc = {
        "laundry_id": laundry_id,
        "name": payload.name.strip(),
        "position": (payload.position or "").strip() or None,
        "department": payload.department,
        "phone": (payload.phone or "").strip() or None,
        "nic": (payload.nic or "").strip() or None,
        "salary_type": payload.salary_type,
        "basic_salary": money(payload.basic_salary),
        "daily_rate": money(payload.daily_rate),
        "weekly_rate": money(payload.weekly_rate),
        "contract_amount": money(payload.contract_amount),
        "overtime_rate": money(payload.overtime_rate),
        "allowance": money(payload.allowance),
        "allowance_type": (payload.allowance_type or "FIXED").upper(),
        "epf_rate": money(payload.epf_rate),
        "etf_rate": money(payload.etf_rate),
        "epf_base": (payload.epf_base or "ADJUSTED").upper(),
        "attendance_required": payload.attendance_required,
        "salary_components": [c.model_dump() for c in payload.salary_components],
        "joined_date": payload.joined_date.isoformat() if payload.joined_date else None,
        "leaving_date": payload.leaving_date.isoformat() if payload.leaving_date else None,
        "status": payload.status,
        "is_active": True,
        "notes": (payload.notes or "").strip() or None,
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }
    existing_doc = await employees_collection().find_one(
        scoped_query({"name_search": get_search_token(payload.name.strip())}, laundry_id)
    )
    if existing_doc:
        return {"detail": "Employee already exists"}

    max_emp_num = 0
    cursor = employees_collection().find(
        scoped_query({"employee_code": {"$regex": "^EMP\\d+$"}}, laundry_id), {"employee_code": 1}
    )
    async for c in cursor:
        try:
            n = int(c.get("employee_code", "EMP000")[3:])
            if n > max_emp_num:
                max_emp_num = n
        except (ValueError, IndexError):
            logger.debug("non-fatal error suppressed", exc_info=True)
    doc["employee_code"] = f"EMP{max_emp_num + 1:03d}"
    encrypted = encrypt_dict(doc, SENSITIVE_FIELDS)
    result = await employees_collection().insert_one(encrypted)
    await log_audit(current_user, "create", "employee", str(result.inserted_id), details={"name": payload.name})
    encrypted["_id"] = result.inserted_id
    return serialize(encrypted, SENSITIVE_FIELDS)


@router.put("/employees/{employee_id}")
async def update_employee(
    employee_id: str,
    payload: EmployeeUpdate,
    current_user: dict = Depends(require_capability("employee:write")),
):
    oid = ObjectId(employee_id) if ObjectId.is_valid(employee_id) else None
    if not oid:
        raise HTTPException(status_code=404, detail="Employee not found")
    laundry_id = resolve_laundry_id(current_user)
    existing = await employees_collection().find_one({"_id": oid})
    assert_same_laundry(existing, laundry_id, "Employee")
    data = payload.model_dump(exclude_none=True)
    updates = {}
    for key, val in data.items():
        if isinstance(val, str) and val == "":
            continue
        if key in ("joined_date", "leaving_date") and val is not None:
            updates[key] = val.isoformat() if hasattr(val, "isoformat") else val
        elif key in ("basic_salary", "daily_rate", "weekly_rate", "contract_amount", "overtime_rate", "epf_rate", "etf_rate", "allowance") and val is not None:
            updates[key] = money(float(val))
        elif key == "allowance_type":
            updates[key] = val.upper()
        elif key == "epf_base":
            updates[key] = val.upper()
        elif key == "salary_type":
            updates[key] = val
        elif key == "attendance_required":
            updates[key] = bool(val)
        elif key == "salary_components":
            updates[key] = [c.model_dump() for c in val] if isinstance(val, list) else val
        elif key in SENSITIVE_FIELDS:
            updates[key] = val
        else:
            updates[key] = val
    if any(k in SENSITIVE_FIELDS for k in updates):
        updates = encrypt_fields_for_update(existing, updates, SENSITIVE_FIELDS)
    updates["updated_at"] = datetime.now(timezone.utc)
    if len(updates) > 1:
        await employees_collection().update_one(owned_filter(oid, laundry_id), {"$set": updates})
    updated = await employees_collection().find_one(owned_filter(oid, laundry_id))
    await log_audit(current_user, "update", "employee", employee_id, details={})
    return serialize(updated, SENSITIVE_FIELDS)


@router.delete("/employees/{employee_id}")
async def delete_employee(
    employee_id: str,
    current_user: dict = Depends(require_capability("employee:write")),
):
    oid = ObjectId(employee_id) if ObjectId.is_valid(employee_id) else None
    if not oid:
        raise HTTPException(status_code=404, detail="Employee not found")
    laundry_id = resolve_laundry_id(current_user)
    existing = await employees_collection().find_one({"_id": oid})
    assert_same_laundry(existing, laundry_id, "Employee")
    if not existing:
        raise HTTPException(status_code=404, detail="Employee not found")
    await employees_collection().update_one(owned_filter(oid, laundry_id), {"$set": {"is_active": False, "status": "INACTIVE", "updated_at": datetime.now(timezone.utc)}})
    await log_audit(current_user, "delete", "employee", employee_id, details={})
    return {"success": True}


@router.post("/employees/{employee_id}/activate")
async def activate_employee(
    employee_id: str,
    current_user: dict = Depends(require_capability("employee:write")),
):
    oid = ObjectId(employee_id) if ObjectId.is_valid(employee_id) else None
    if not oid:
        raise HTTPException(status_code=404, detail="Employee not found")
    laundry_id = resolve_laundry_id(current_user)
    existing = await employees_collection().find_one({"_id": oid})
    assert_same_laundry(existing, laundry_id, "Employee")
    updates: dict = {"is_active": True, "status": "ACTIVE", "updated_at": datetime.now(timezone.utc)}
    if existing.get("leaving_date"):
        updates["leaving_date"] = None
    await employees_collection().update_one(owned_filter(oid, laundry_id), {"$set": updates})
    await log_audit(current_user, "activate", "employee", employee_id, details={})
    updated = await employees_collection().find_one(owned_filter(oid, laundry_id))
    return serialize(updated, SENSITIVE_FIELDS)


# ---------------- Salaries ----------------
def _payroll_month(month: str, year: Optional[int]) -> str:
    m = int(month)
    if m < 1 or m > 12:
        m = 1
    y = year or this_year()
    return f"{y:04d}-{m:02d}"


@router.get("/employees/{employee_id}/salaries")
async def list_salaries(
    employee_id: str,
    year: Optional[int] = Query(None),
    current_user: dict = Depends(require_capability("salary:read")),
):
    oid = ObjectId(employee_id) if ObjectId.is_valid(employee_id) else None
    if not oid:
        raise HTTPException(status_code=404, detail="Employee not found")
    query: dict = {"employee_id": employee_id}
    if year:
        query["month"] = {"$regex": f"^{year:04d}-"}
    query = scoped_query(query, resolve_laundry_id(current_user))
    cursor = salaries_collection().find(query).sort("month", -1)
    return [serialize(doc, SALARY_SENSITIVE) async for doc in cursor]


@router.post("/employees/{employee_id}/salaries")
async def create_salary(
    employee_id: str,
    payload: SalaryCreate,
    current_user: dict = Depends(require_capability("salary:write")),
):
    oid = ObjectId(employee_id) if ObjectId.is_valid(employee_id) else None
    if not oid:
        raise HTTPException(status_code=404, detail="Employee not found")
    laundry_id = resolve_laundry_id(current_user)
    emp = await employees_collection().find_one({"_id": oid})
    assert_same_laundry(emp, laundry_id, "Employee")

    month_str = _payroll_month(payload.month, payload.year)
    existing = await salaries_collection().find_one(
        scoped_query({"employee_id": employee_id, "month": month_str}, laundry_id)
    )
    if existing:
        raise ConflictError(f"Salary already recorded for {month_str}")

    overtime_pay = money(_num(payload.overtime_hours) * _num(payload.overtime_rate))
    gross = money(_num(payload.basic_salary) + _num(payload.allowances) + overtime_pay)
    total_deductions = money(
        _num(payload.epf_deduction) + _num(payload.etf_deduction) + _num(payload.loan_deduction) + _num(payload.advance_deduction))
    net = money(gross - total_deductions)
    amount_paid = payload.amount_paid if payload.amount_paid else net

    doc = {
        "laundry_id": laundry_id,
        "employee_id": employee_id,
        "employee_name": decrypt_dict(emp, SENSITIVE_FIELDS).get("name"),
        "month": month_str,
        "basic_salary": money(_num(payload.basic_salary)),
        "overtime_hours": money(_num(payload.overtime_hours)),
        "overtime_rate": money(_num(payload.overtime_rate)),
        "overtime_pay": overtime_pay,
        "allowances": money(_num(payload.allowances)),
        "gross_salary": gross,
        "epf_deduction": money(_num(payload.epf_deduction)),
        "etf_deduction": money(_num(payload.etf_deduction)),
        "loan_deduction": money(_num(payload.loan_deduction)),
        "advance_deduction": money(_num(payload.advance_deduction)),
        "total_deductions": total_deductions,
        "net_salary": net,
        "amount_paid": money(_num(amount_paid)),
        "paid": bool(payload.amount_paid and payload.amount_paid > 0),
        "paid_date": payload.paid_date.isoformat() if payload.paid_date else None,
        "notes": (payload.notes or "").strip() or None,
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }
    encrypted = encrypt_dict(doc, SALARY_SENSITIVE)
    result = await salaries_collection().insert_one(encrypted)
    await log_audit(current_user, "create", "salary", str(result.inserted_id), details={"employee": employee_id, "month": month_str, "net": net})
    encrypted["_id"] = result.inserted_id
    return serialize(encrypted, SALARY_SENSITIVE)


@router.put("/employees/{employee_id}/salaries/{salary_id}")
async def update_salary(
    employee_id: str,
    salary_id: str,
    payload: SalaryUpdate,
    current_user: dict = Depends(require_capability("salary:write")),
):
    soid = ObjectId(salary_id) if ObjectId.is_valid(salary_id) else None
    if not soid:
        raise HTTPException(status_code=404, detail="Salary not found")
    laundry_id = resolve_laundry_id(current_user)
    existing = await salaries_collection().find_one({"_id": soid})
    assert_same_laundry(existing, laundry_id, "Salary")

    updates = payload.model_dump(exclude_none=True)
    updates = {k: v for k, v in updates.items() if not isinstance(v, float) or v is not None}
    if "paid_date" in updates and updates["paid_date"] is not None:
        updates["paid_date"] = updates["paid_date"].isoformat() if hasattr(updates["paid_date"], "isoformat") else updates["paid_date"]
    # Recompute net if earnings touched
    if any(k in updates for k in ["basic_salary", "allowances", "overtime_hours", "overtime_rate", "epf_deduction", "etf_deduction", "loan_deduction", "advance_deduction", "amount_paid"]):
        base = existing
        overtime_pay = money(_num(updates.get("overtime_hours", base.get("overtime_hours"))) * _num(updates.get("overtime_rate", base.get("overtime_rate"))))
        gross = money(_num(updates.get("basic_salary", base.get("basic_salary"))) + _num(updates.get("allowances", base.get("allowances"))) + overtime_pay)
        total_deductions = money(
            _num(updates.get("epf_deduction", base.get("epf_deduction")))
            + _num(updates.get("etf_deduction", base.get("etf_deduction")))
            + _num(updates.get("loan_deduction", base.get("loan_deduction")))
            + _num(updates.get("advance_deduction", base.get("advance_deduction"))))
        net = money(gross - total_deductions)
        updates["overtime_pay"] = overtime_pay
        updates["gross_salary"] = gross
        updates["total_deductions"] = total_deductions
        if "net_salary" not in updates:
            updates["net_salary"] = net
        updates["num_placeholder"] = None
        updates.pop("num_placeholder")
    updates["updated_at"] = datetime.now(timezone.utc)

    if len(updates) > 1:
        await salaries_collection().update_one(owned_filter(soid, laundry_id), {"$set": updates})
    updated = await salaries_collection().find_one(owned_filter(soid, laundry_id))
    await log_audit(current_user, "update", "salary", salary_id, details={})
    return serialize(updated, SALARY_SENSITIVE)


# ---------------- Attendance ----------------
@router.get("/employees/{employee_id}/attendance")
async def list_attendance(
    employee_id: str,
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    current_user: dict = Depends(require_capability("salary:read")),
):
    oid = ObjectId(employee_id) if ObjectId.is_valid(employee_id) else None
    if not oid:
        raise HTTPException(status_code=404, detail="Employee not found")
    query: dict = {"employee_id": employee_id}
    if start_date:
        query["date"] = {"$gte": start_date}
    if end_date:
        query["date"] = {**query.get("date", {}), "$lte": end_date}
    query = scoped_query(query, resolve_laundry_id(current_user))
    cursor = attendance_collection().find(query).sort("date", -1)
    return [serialize(doc, ["notes"]) async for doc in cursor]


@router.post("/employees/{employee_id}/attendance")
async def create_attendance(
    employee_id: str,
    payload: AttendanceCreate,
    current_user: dict = Depends(require_capability("salary:write")),
):
    oid = ObjectId(employee_id) if ObjectId.is_valid(employee_id) else None
    if not oid:
        raise HTTPException(status_code=404, detail="Employee not found")
    laundry_id = resolve_laundry_id(current_user)
    emp = await employees_collection().find_one({"_id": oid}, {"attendance_required": 1, "laundry_id": 1})
    assert_same_laundry(emp, laundry_id, "Employee")
    if emp.get("attendance_required") is False:
        raise BadRequestError("Attendance is not required for this employee (fixed salary arrangement)")
    doc = {
        "laundry_id": laundry_id,
        "employee_id": employee_id,
        "date": payload.date.isoformat(),
        "status": payload.status,
        "overtime_hours": money(payload.overtime_hours),
        "check_in_time": payload.check_in_time,
        "check_out_time": payload.check_out_time,
        "notes": (payload.notes or "").strip() or None,
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }
    await attendance_collection().update_one(
        scoped_query({"employee_id": employee_id, "date": doc["date"]}, laundry_id),
        {"$set": {k: v for k, v in doc.items() if k not in ("employee_id", "date", "created_at")}, "$setOnInsert": {"employee_id": employee_id, "date": doc["date"], "created_at": doc["created_at"]}},
        upsert=True,
    )
    saved = await attendance_collection().find_one(scoped_query({"employee_id": employee_id, "date": doc["date"]}, laundry_id))
    await log_audit(current_user, "upsert", "attendance", str(saved.get("_id")), details={"employee_id": employee_id, "date": doc["date"], "status": doc["status"]})
    return serialize(saved, ["notes"])


@router.put("/attendance/{attendance_id}")
async def update_attendance(
    attendance_id: str,
    payload: AttendanceUpdate,
    current_user: dict = Depends(require_capability("salary:write")),
):
    aoid = ObjectId(attendance_id) if ObjectId.is_valid(attendance_id) else None
    if not aoid:
        raise HTTPException(status_code=404, detail="Attendance record not found")
    laundry_id = resolve_laundry_id(current_user)
    existing = await attendance_collection().find_one({"_id": aoid})
    assert_same_laundry(existing, laundry_id, "Attendance record")

    updates = payload.model_dump(exclude_none=True)
    if "overtime_hours" in updates:
        updates["overtime_hours"] = money(float(updates["overtime_hours"]))
    if len(updates) > 0:
        await attendance_collection().update_one(owned_filter(aoid, laundry_id), {"$set": updates})
    await log_audit(current_user, "update", "attendance", attendance_id, details={})
    updated = await attendance_collection().find_one(owned_filter(aoid, laundry_id))
    return serialize(updated, ["notes"])


@router.delete("/attendance/{attendance_id}")
async def delete_attendance(
    attendance_id: str,
    current_user: dict = Depends(require_capability("salary:write")),
):
    aoid = ObjectId(attendance_id) if ObjectId.is_valid(attendance_id) else None
    if not aoid:
        raise HTTPException(status_code=404, detail="Attendance record not found")
    laundry_id = resolve_laundry_id(current_user)
    existing = await attendance_collection().find_one({"_id": aoid})
    assert_same_laundry(existing, laundry_id, "Attendance record")
    if not existing:
        raise HTTPException(status_code=404, detail="Attendance record not found")
    await attendance_collection().delete_one(owned_filter(aoid, laundry_id))
    await log_audit(current_user, "delete", "attendance", attendance_id, details={})
    return {"success": True}