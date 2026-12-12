"""salary packages.py.

Split from `salary.py`; shares router(s) from
`salary_common`.
"""
from ..auth_helper import require_capability
from ..database.main_db import salary_packages_collection
from ..error_responses import ConflictError, NotFoundError
from ..models import SalaryPackageUpdate, SalaryPackageUpsert
from ..money import money
from ..router_utils import log_audit, serialize
from ..tenancy import assert_same_laundry, owned_filter, resolve_laundry_id, scoped_query
from datetime import datetime, timezone
from fastapi import Depends, Query
from typing import Optional
from .salary_common import _num, _package_locked, _parse_oid, _validate_month, router


@router.get("/salary/packages")
async def list_salary_packages(
    employee_id: Optional[str] = Query(None),
    month: Optional[str] = Query(None),
    current_user: dict = Depends(require_capability("salary:read")),
):
    query: dict = {}
    if employee_id:
        _parse_oid(employee_id, "employee")
        query["employee_id"] = employee_id
    if month:
        query["month"] = _validate_month(month)
    query = scoped_query(query, resolve_laundry_id(current_user))
    cursor = salary_packages_collection().find(query).sort("month", -1)
    return [serialize(doc, ["notes"]) async for doc in cursor]


@router.post("/salary/packages")
async def upsert_salary_package(
    payload: SalaryPackageUpsert,
    current_user: dict = Depends(require_capability("salary:write")),
):
    _parse_oid(payload.employee_id, "employee")
    month = _validate_month(payload.month)
    laundry_id = resolve_laundry_id(current_user)
    if await _package_locked(payload.employee_id, month, laundry_id):
        raise ConflictError("Salary for this month is already finalized for this employee")

    doc = {
        "employee_id": payload.employee_id,
        "month": month,
        "salary_type": (payload.salary_type or "MONTHLY").upper(),
        "attendance_required": payload.attendance_required,
        "basic_salary": money(_num(payload.basic_salary)),
        "daily_rate": money(_num(payload.daily_rate)),
        "weekly_rate": money(_num(payload.weekly_rate)),
        "contract_amount": money(_num(payload.contract_amount)),
        "overtime_rate": money(_num(payload.overtime_rate)),
        "allowance": money(_num(payload.allowance)),
        "allowance_type": (payload.allowance_type or "FIXED").upper(),
        "epf_rate": money(_num(payload.epf_rate)),
        "etf_rate": money(_num(payload.etf_rate)),
        "epf_base": (payload.epf_base or "ADJUSTED").upper(),
        "salary_components": [c.model_dump() for c in payload.salary_components] if payload.salary_components else [],
        "notes": (payload.notes or "").strip() or None,
        "laundry_id": laundry_id,
        "created_by": str(current_user.get("user_id", "")),
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }

    filterq = scoped_query({"employee_id": payload.employee_id, "month": month}, laundry_id)
    existing = await salary_packages_collection().find_one(filterq)
    if existing:
        doc["created_at"] = existing.get("created_at", doc["created_at"])
        await salary_packages_collection().update_one(filterq, {"$set": doc})
        result_id = existing["_id"]
    else:
        result = await salary_packages_collection().insert_one(doc)
        result_id = result.inserted_id

    await log_audit(current_user,
        "upsert", "salary_package", str(result_id),
        details={"employee_id": payload.employee_id, "month": month},
    )
    saved = await salary_packages_collection().find_one(owned_filter(result_id, laundry_id))
    return serialize(saved, ["notes"])


@router.put("/salary/packages/{package_id}")
async def update_salary_package(
    package_id: str,
    payload: SalaryPackageUpdate,
    current_user: dict = Depends(require_capability("salary:write")),
):
    oid = _parse_oid(package_id, "package")
    laundry_id = resolve_laundry_id(current_user)
    existing = await salary_packages_collection().find_one({"_id": oid})
    assert_same_laundry(existing, laundry_id, "Salary package")
    if not existing:
        raise NotFoundError("Salary package", package_id)
    if await _package_locked(str(existing.get("employee_id", "")), str(existing.get("month", "")), laundry_id):
        raise ConflictError("Salary for this month is already finalized for this employee")

    updates = payload.model_dump(exclude_none=True)
    numeric = ["basic_salary", "daily_rate", "weekly_rate", "contract_amount", "overtime_rate", "allowance", "epf_rate", "etf_rate"]
    for k in numeric:
        if k in updates:
            updates[k] = money(float(updates[k]))
    for k in ("salary_type", "allowance_type", "epf_base"):
        if updates.get(k):
            updates[k] = updates[k].upper()
    if updates.get("salary_components") is not None:
        updates["salary_components"] = [c.model_dump() for c in updates["salary_components"]]
    updates["updated_at"] = datetime.now(timezone.utc)

    await salary_packages_collection().update_one(owned_filter(oid, laundry_id), {"$set": updates})
    await log_audit(current_user, "update", "salary_package", package_id, details={})
    updated = await salary_packages_collection().find_one(owned_filter(oid, laundry_id))
    return serialize(updated, ["notes"])


@router.delete("/salary/packages/{package_id}")
async def delete_salary_package(
    package_id: str,
    current_user: dict = Depends(require_capability("salary:write")),
):
    oid = _parse_oid(package_id, "package")
    laundry_id = resolve_laundry_id(current_user)
    existing = await salary_packages_collection().find_one({"_id": oid})
    assert_same_laundry(existing, laundry_id, "Salary package")
    if not existing:
        raise NotFoundError("Salary package", package_id)
    if await _package_locked(str(existing.get("employee_id", "")), str(existing.get("month", "")), laundry_id):
        raise ConflictError("Salary for this month is already finalized for this employee")
    await salary_packages_collection().delete_one(owned_filter(oid, laundry_id))
    await log_audit(current_user, "delete", "salary_package", package_id, details={})
    return {"success": True}

