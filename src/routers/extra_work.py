from datetime import datetime, timezone
from typing import Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, Query

from ..money import money
from ..auth_helper import require_capability
from ..tenancy import assert_same_laundry, owned_filter, resolve_laundry_id, scoped_query
from ..database.main_db import (
    extra_work_categories_collection,
    extra_work_records_collection,
    employees_collection,
)
from ..models import ExtraWorkCategoryCreate, ExtraWorkCategoryUpdate, ExtraWorkRecordCreate, ExtraWorkRecordUpdate
from ..router_utils import serialize, log_audit
from ..error_responses import NotFoundError, BadRequestError

router = APIRouter(tags=["Extra Work"])


def _parse_oid(value: str, label: str = "id") -> ObjectId:
    if not ObjectId.is_valid(value):
        raise NotFoundError(label, value)
    return ObjectId(value)


# â”€â”€ Categories â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
@router.get("/extra-work/categories")
async def list_categories(
    is_active: Optional[bool] = Query(None),
    current_user: dict = Depends(require_capability("salary:read")),
):
    query: dict = {}
    if is_active is not None:
        query["is_active"] = is_active
    query = scoped_query(query, resolve_laundry_id(current_user))
    cursor = extra_work_categories_collection().find(query).sort("name", 1)
    return [serialize(doc, []) async for doc in cursor]


@router.get("/extra-work/categories/{category_id}")
async def get_category(
    category_id: str,
    current_user: dict = Depends(require_capability("salary:read")),
):
    oid = _parse_oid(category_id, "category")
    doc = await extra_work_categories_collection().find_one({"_id": oid})
    assert_same_laundry(doc, resolve_laundry_id(current_user), "Extra work category")
    return serialize(doc, [])


@router.post("/extra-work/categories")
async def create_category(
    payload: ExtraWorkCategoryCreate,
    current_user: dict = Depends(require_capability("salary:write")),
):
    doc = {
        "laundry_id": resolve_laundry_id(current_user),
        "name": payload.name.strip(),
        "description": (payload.description or "").strip() or None,
        "rate": money(payload.rate),
        "calculation_method": payload.calculation_method,
        "unit": payload.unit,
        "is_active": payload.is_active,
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }
    result = await extra_work_categories_collection().insert_one(doc)
    await log_audit(current_user,
        "create", "extra_work_category", str(result.inserted_id),
        details={"name": payload.name},
    )
    doc["_id"] = result.inserted_id
    return serialize(doc, [])


@router.put("/extra-work/categories/{category_id}")
async def update_category(
    category_id: str,
    payload: ExtraWorkCategoryUpdate,
    current_user: dict = Depends(require_capability("salary:write")),
):
    laundry_id = resolve_laundry_id(current_user)
    oid = _parse_oid(category_id, "category")
    existing = await extra_work_categories_collection().find_one({"_id": oid})
    assert_same_laundry(existing, laundry_id, "Extra work category")

    updates = payload.model_dump(exclude_none=True)
    if "rate" in updates:
        updates["rate"] = money(float(updates["rate"]))
    updates["updated_at"] = datetime.now(timezone.utc)

    if len(updates) > 1:
        await extra_work_categories_collection().update_one(owned_filter(oid, laundry_id), {"$set": updates})
    await log_audit(current_user,
        "update", "extra_work_category", category_id, details={},
    )
    updated = await extra_work_categories_collection().find_one(owned_filter(oid, laundry_id))
    return serialize(updated, [])


@router.delete("/extra-work/categories/{category_id}")
async def delete_category(
    category_id: str,
    current_user: dict = Depends(require_capability("salary:write")),
):
    laundry_id = resolve_laundry_id(current_user)
    oid = _parse_oid(category_id, "category")
    existing = await extra_work_categories_collection().find_one({"_id": oid})
    assert_same_laundry(existing, laundry_id, "Extra work category")
    await extra_work_categories_collection().update_one(
        owned_filter(oid, laundry_id), {"$set": {"is_active": False, "updated_at": datetime.now(timezone.utc)}}
    )
    await log_audit(current_user,
        "deactivate", "extra_work_category", category_id, details={},
    )
    return {"success": True}


# â”€â”€ Records â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
@router.get("/extra-work/records")
async def list_records(
    employee_id: Optional[str] = Query(None),
    category_id: Optional[str] = Query(None),
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    current_user: dict = Depends(require_capability("salary:read")),
):
    query: dict = {}
    if employee_id:
        query["employee_id"] = employee_id
    if category_id:
        query["category_id"] = category_id
    if start_date or end_date:
        date_q: dict = {}
        if start_date:
            date_q["$gte"] = start_date
        if end_date:
            date_q["$lte"] = end_date
        query["date"] = date_q
    query = scoped_query(query, resolve_laundry_id(current_user))
    total = await extra_work_records_collection().count_documents(query)
    cursor = extra_work_records_collection().find(query).sort("date", -1).skip(offset).limit(limit)
    items = [serialize(doc, []) async for doc in cursor]
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@router.post("/extra-work/records")
async def create_record(
    payload: ExtraWorkRecordCreate,
    current_user: dict = Depends(require_capability("salary:write")),
):
    laundry_id = resolve_laundry_id(current_user)
    emp_oid = _parse_oid(payload.employee_id, "employee")
    emp = await employees_collection().find_one({"_id": emp_oid})
    assert_same_laundry(emp, laundry_id, "Employee")

    cat_oid = _parse_oid(payload.category_id, "category")
    cat = await extra_work_categories_collection().find_one({"_id": cat_oid})
    assert_same_laundry(cat, laundry_id, "Extra work category")
    if not cat.get("is_active"):
        raise BadRequestError("Extra work category is inactive")

    amount = payload.amount
    if amount == 0 and payload.units > 0:
        amount = money(payload.units * cat.get("rate", 0))

    doc = {
        "laundry_id": laundry_id,
        "employee_id": payload.employee_id,
        "category_id": payload.category_id,
        "category_name": cat.get("name"),
        "date": payload.date.isoformat(),
        "units": money(payload.units),
        "rate": cat.get("rate", 0),
        "amount": money(amount),
        "notes": (payload.notes or "").strip() or None,
        "created_by": str(current_user.get("user_id", "")),
        "created_at": datetime.now(timezone.utc),
    }
    result = await extra_work_records_collection().insert_one(doc)
    await log_audit(current_user,
        "create", "extra_work_record", str(result.inserted_id),
        details={"employee_id": payload.employee_id, "category": cat.get("name"), "amount": amount},
    )
    doc["_id"] = result.inserted_id
    return serialize(doc, [])


@router.put("/extra-work/records/{record_id}")
async def update_record(
    record_id: str,
    payload: ExtraWorkRecordUpdate,
    current_user: dict = Depends(require_capability("salary:write")),
):
    laundry_id = resolve_laundry_id(current_user)
    oid = _parse_oid(record_id, "record")
    existing = await extra_work_records_collection().find_one({"_id": oid})
    assert_same_laundry(existing, laundry_id, "Extra work record")

    updates = payload.model_dump(exclude_none=True)
    if "date" in updates and updates["date"] is not None:
        updates["date"] = updates["date"].isoformat() if hasattr(updates["date"], "isoformat") else updates["date"]
    if "amount" in updates:
        updates["amount"] = money(float(updates["amount"]))
    if "units" in updates:
        updates["units"] = money(float(updates["units"]))

    if len(updates) > 0:
        await extra_work_records_collection().update_one(owned_filter(oid, laundry_id), {"$set": updates})
    await log_audit(current_user,
        "update", "extra_work_record", record_id, details={"fields": list(updates.keys())},
    )

    updated = await extra_work_records_collection().find_one(owned_filter(oid, laundry_id))
    return serialize(updated, [])


@router.delete("/extra-work/records/{record_id}")
async def delete_record(
    record_id: str,
    current_user: dict = Depends(require_capability("salary:write")),
):
    laundry_id = resolve_laundry_id(current_user)
    oid = _parse_oid(record_id, "record")
    existing = await extra_work_records_collection().find_one({"_id": oid})
    assert_same_laundry(existing, laundry_id, "Extra work record")
    if not existing:
        raise NotFoundError("Extra work record", record_id)
    await extra_work_records_collection().delete_one(owned_filter(oid, laundry_id))
    await log_audit(current_user,
        "delete", "extra_work_record", record_id, details={},
    )
    return {"success": True}
