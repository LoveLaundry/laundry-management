from datetime import datetime, timezone
from typing import Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, Query

from ..money import money
from ..auth_helper import require_capability
from ..tenancy import assert_same_laundry, laundry_match, owned_filter, resolve_laundry_id, scoped_query, match_stage
from ..database.main_db import salary_advances_collection, employees_collection
from ..models import AdvanceCreate, AdvanceUpdate, AdvanceDeduct
from ..router_utils import serialize, log_audit
from ..error_responses import NotFoundError, BadRequestError, ConflictError

router = APIRouter(tags=["Salary Advances"])

SENSITIVE_FIELDS = []


def _parse_oid(value: str, label: str = "id") -> ObjectId:
    if not ObjectId.is_valid(value):
        raise NotFoundError(label, value)
    return ObjectId(value)


# â”€â”€ List advances â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
@router.get("/advances")
async def list_advances(
    employee_id: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    current_user: dict = Depends(require_capability("salary:read")),
):
    query: dict = {}
    if employee_id:
        query["employee_id"] = employee_id
    if status:
        query["status"] = status
    if start_date or end_date:
        date_q: dict = {}
        if start_date:
            date_q["$gte"] = start_date
        if end_date:
            date_q["$lte"] = end_date
        query["date"] = date_q
    query = scoped_query(query, resolve_laundry_id(current_user))
    total = await salary_advances_collection().count_documents(query)
    cursor = salary_advances_collection().find(query).sort("date", -1).skip(offset).limit(limit)
    items = [serialize(doc, SENSITIVE_FIELDS) async for doc in cursor]
    return {"items": items, "total": total, "limit": limit, "offset": offset}


# â”€â”€ Get single advance â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
@router.get("/advances/{advance_id}")
async def get_advance(
    advance_id: str,
    current_user: dict = Depends(require_capability("salary:read")),
):
    oid = _parse_oid(advance_id, "advance")
    doc = await salary_advances_collection().find_one({"_id": oid})
    assert_same_laundry(doc, resolve_laundry_id(current_user), "Advance")
    if not doc:
        raise NotFoundError("Advance", advance_id)
    return serialize(doc, SENSITIVE_FIELDS)


# â”€â”€ Create advance â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
@router.post("/advances")
async def create_advance(
    payload: AdvanceCreate,
    current_user: dict = Depends(require_capability("salary:write")),
):
    emp_oid = _parse_oid(payload.employee_id, "employee")
    laundry_id = resolve_laundry_id(current_user)
    emp = await employees_collection().find_one({"_id": emp_oid})
    assert_same_laundry(emp, laundry_id, "Employee")
    if not emp:
        raise NotFoundError("Employee", payload.employee_id)

    if payload.amount <= 0:
        raise BadRequestError("Advance amount must be greater than zero")

    doc = {
        "employee_id": payload.employee_id,
        "amount": money(payload.amount),
        "date": payload.date.isoformat(),
        "reason": (payload.reason or "").strip() or None,
        "reference": (payload.reference or "").strip() or None,
        "total_deducted": 0.0,
        "outstanding": money(payload.amount),
        "status": "OUTSTANDING",
        "deductions": [],
        "laundry_id": laundry_id,
        "created_by": str(current_user.get("user_id", "")),
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }
    result = await salary_advances_collection().insert_one(doc)
    await log_audit(current_user,
        "create", "advance", str(result.inserted_id),
        details={"employee_id": payload.employee_id, "amount": payload.amount},
    )
    doc["_id"] = result.inserted_id
    return serialize(doc, SENSITIVE_FIELDS)


# â”€â”€ Update advance â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
@router.put("/advances/{advance_id}")
async def update_advance(
    advance_id: str,
    payload: AdvanceUpdate,
    current_user: dict = Depends(require_capability("salary:write")),
):
    oid = _parse_oid(advance_id, "advance")
    laundry_id = resolve_laundry_id(current_user)
    existing = await salary_advances_collection().find_one({"_id": oid})
    assert_same_laundry(existing, laundry_id, "Advance")
    if not existing:
        raise NotFoundError("Advance", advance_id)

    updates = payload.model_dump(exclude_none=True)
    if "date" in updates and updates["date"] is not None:
        updates["date"] = updates["date"].isoformat() if hasattr(updates["date"], "isoformat") else updates["date"]
    if "amount" in updates:
        updates["amount"] = money(float(updates["amount"]))
        original = existing.get("amount", 0)
        deducted = existing.get("total_deducted", 0)
        updates["outstanding"] = money(updates["amount"] - deducted)
    updates["updated_at"] = datetime.now(timezone.utc)

    if len(updates) > 1:
        await salary_advances_collection().update_one(owned_filter(oid, laundry_id), {"$set": updates})
    await log_audit(current_user,
        "update", "advance", advance_id, details={},
    )
    updated = await salary_advances_collection().find_one(owned_filter(oid, laundry_id))
    return serialize(updated, SENSITIVE_FIELDS)


# â”€â”€ Cancel advance â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
@router.delete("/advances/{advance_id}")
async def cancel_advance(
    advance_id: str,
    current_user: dict = Depends(require_capability("salary:write")),
):
    oid = _parse_oid(advance_id, "advance")
    laundry_id = resolve_laundry_id(current_user)
    existing = await salary_advances_collection().find_one({"_id": oid})
    assert_same_laundry(existing, laundry_id, "Advance")
    if not existing:
        raise NotFoundError("Advance", advance_id)
    if existing.get("status") == "CANCELLED":
        raise ConflictError("Advance is already cancelled")

    await salary_advances_collection().update_one(
        owned_filter(oid, laundry_id),
        {"$set": {"status": "CANCELLED", "updated_at": datetime.now(timezone.utc)}},
    )
    await log_audit(current_user,
        "cancel", "advance", advance_id, details={},
    )
    return {"success": True}


# â”€â”€ Get outstanding advances for an employee â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
@router.get("/employees/{employee_id}/advances")
async def list_employee_advances(
    employee_id: str,
    status: Optional[str] = Query("OUTSTANDING"),
    current_user: dict = Depends(require_capability("salary:read")),
):
    _parse_oid(employee_id, "employee")
    query: dict = {"employee_id": employee_id}
    if status:
        query["status"] = status
    query = scoped_query(query, resolve_laundry_id(current_user))
    cursor = salary_advances_collection().find(query).sort("date", -1)
    return [serialize(doc, SENSITIVE_FIELDS) async for doc in cursor]


# â”€â”€ Get total outstanding for an employee â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
@router.get("/employees/{employee_id}/advances/summary")
async def employee_advances_summary(
    employee_id: str,
    current_user: dict = Depends(require_capability("salary:read")),
):
    _parse_oid(employee_id, "employee")
    pipeline = [
        match_stage(resolve_laundry_id(current_user)),
        {"$match": {"employee_id": employee_id, "status": "OUTSTANDING"}},
        {"$group": {"_id": None, "total_outstanding": {"$sum": "$outstanding"}, "count": {"$sum": 1}}},
    ]
    result = await salary_advances_collection().aggregate(pipeline).to_list(1)
    if result:
        return {"total_outstanding": result[0].get("total_outstanding", 0), "count": result[0].get("count", 0)}
    return {"total_outstanding": 0, "count": 0}
