from datetime import datetime, timezone
from typing import Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query, Request

from ..money import money
from ..auth_helper import require_capability
from ..tenancy import assert_same_laundry, laundry_match, owned_filter, resolve_laundry_id, scoped_query, match_stage
from ..database.main_db import (
    expenses_collection,
    expense_categories_collection,
    expense_templates_collection,
    employees_collection,
)
from ..models import (
    ExpenseCreate,
    ExpenseUpdate,
    ExpenseCategoryCreate,
    ExpenseCategoryUpdate,
    ExpenseTemplateCreate,
)
from ..crypto_helper import encrypt_dict, decrypt_dict, encrypt_fields_for_update
from ..router_utils import serialize, log_audit
from ..error_responses import BadRequestError
from ..services import idempotency

router = APIRouter(tags=["Expenses"])

SENSITIVE_FIELDS = ["description", "reference", "notes"]
CAT_SENSITIVE = ["name", "description"]
TEMPLATE_SENSITIVE = ["name", "description"]


def _num(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


async def _resolve_category_name(category_id: Optional[str], fallback: Optional[str], laundry_id: str) -> Optional[str]:
    if category_id and ObjectId.is_valid(category_id):
        doc = await expense_categories_collection().find_one(
            scoped_query({"_id": ObjectId(category_id)}, laundry_id)
        )
        if doc:
            return decrypt_dict(doc, CAT_SENSITIVE).get("name") or (fallback or "").strip()
    return (fallback or "").strip() or None


# ---------------- Expense Categories ----------------
@router.get("/expenses/categories")
async def list_expense_categories(
    current_user: dict = Depends(require_capability("expense:read")),
):
    query = scoped_query({}, resolve_laundry_id(current_user))
    cursor = expense_categories_collection().find(query).sort("created_at", -1)
    return [serialize(doc, CAT_SENSITIVE) async for doc in cursor]


@router.post("/expenses/categories")
async def create_expense_category(
    payload: ExpenseCategoryCreate,
    current_user: dict = Depends(require_capability("expense:write")),
):
    if not payload.name.strip():
        raise BadRequestError("Category name is required")
    doc = {
        "name": payload.name.strip(),
        "description": (payload.description or "").strip() or None,
        "is_active": payload.is_active,
        "laundry_id": resolve_laundry_id(current_user),
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }
    encrypted = encrypt_dict(doc, CAT_SENSITIVE)
    result = await expense_categories_collection().insert_one(encrypted)
    await log_audit(current_user, "create", "expense_category", str(result.inserted_id), details={"name": payload.name})
    encrypted["_id"] = result.inserted_id
    return serialize(encrypted, CAT_SENSITIVE)


@router.delete("/expenses/categories/{category_id}")
async def delete_expense_category(
    category_id: str,
    current_user: dict = Depends(require_capability("expense:write")),
):
    oid = ObjectId(category_id) if ObjectId.is_valid(category_id) else None
    if not oid:
        raise HTTPException(status_code=404, detail="Category not found")
    laundry_id = resolve_laundry_id(current_user)
    existing = await expense_categories_collection().find_one({"_id": oid})
    assert_same_laundry(existing, laundry_id, "Category")
    if not existing:
        raise HTTPException(status_code=404, detail="Category not found")
    await expense_categories_collection().update_one(owned_filter(oid, laundry_id), {"$set": {"is_active": False, "updated_at": datetime.now(timezone.utc)}})
    await log_audit(current_user, "delete", "expense_category", category_id, details={})
    return {"success": True}


# ---------------- Expenses ----------------
@router.get("/expenses/summary")
async def expenses_summary(
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    current_user: dict = Depends(require_capability("expense:read")),
):
    """Total expensed grouped by category."""
    query: dict = {}
    if start_date:
        query["date"] = {"$gte": start_date}
    if end_date:
        query["date"] = {**query.get("date", {}), "$lte": end_date}
    laundry_id = resolve_laundry_id(current_user)
    query = scoped_query(query, laundry_id)

    totals: dict = {}
    async for doc in expenses_collection().find(query):
        cid = doc.get("category_id") or "uncategorized"
        entry = totals.setdefault(cid, {"total": 0.0, "count": 0})
        entry["total"] += _num(doc.get("amount"))
        entry["count"] += 1

    result = []
    for cid, entry in totals.items():
        name = "Uncategorized"
        if cid != "uncategorized" and ObjectId.is_valid(cid):
            cat_doc = await expense_categories_collection().find_one(
                scoped_query({"_id": ObjectId(cid)}, laundry_id)
            )
            if cat_doc:
                name = decrypt_dict(cat_doc, CAT_SENSITIVE).get("name") or name
        result.append({"category": name, "total": money(entry["total"]), "count": entry["count"]})
    result.sort(key=lambda x: x["total"], reverse=True)
    return result


@router.get("/expenses")
async def list_expenses(
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    category_id: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    current_user: dict = Depends(require_capability("expense:read")),
):
    query: dict = {}
    if start_date:
        query["date"] = {"$gte": start_date}
    if end_date:
        query["date"] = {**query.get("date", {}), "$lte": end_date}
    if category_id and ObjectId.is_valid(category_id):
        query["category_id"] = category_id
    query = scoped_query(query, resolve_laundry_id(current_user))

    total = await expenses_collection().count_documents(query)
    cursor = expenses_collection().find(query).sort("date", -1).skip(offset).limit(limit)
    items = [serialize(doc, SENSITIVE_FIELDS) async for doc in cursor]
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@router.post("/expenses")
async def create_expense(
    payload: ExpenseCreate,
    current_user: dict = Depends(require_capability("expense:write")),
    request: Request = None,
):
    user_id = str(current_user.get("user_id", ""))

    # Idempotent create: retried posts do not duplicate the expense.
    if await idempotency.was_processed(request, user_id):
        return {"success": True, "duplicate": True}

    if payload.amount <= 0:
        raise BadRequestError("Amount must be greater than zero")
    laundry_id = resolve_laundry_id(current_user)
    # Tenant isolation: a "taken by" employee must belong to THIS laundry.
    taken_by_employee_id = (payload.taken_by_employee_id or "").strip() or None
    taken_by_employee_name = (payload.taken_by_employee_name or "").strip() or None
    if taken_by_employee_id:
        if not ObjectId.is_valid(taken_by_employee_id):
            raise BadRequestError("Invalid employee")
        emp = await employees_collection().find_one({"_id": ObjectId(taken_by_employee_id)})
        if not emp:
            raise BadRequestError("Employee not found in this laundry")
        # Tenant isolation (fail-closed 404, same rule as employees endpoints)
        assert_same_laundry(emp, laundry_id, "Employee")
        # trust server-side name, not client-supplied label; employee names are encrypted at rest
        try:
            emp_name = (decrypt_dict(emp, ["name"]).get("name") or emp.get("full_name") or "").strip()
        except (ValueError, KeyError):
            emp_name = (emp.get("full_name") or "").strip()
        taken_by_employee_name = emp_name or taken_by_employee_name
    category_name = await _resolve_category_name(payload.category_id, payload.category_name, laundry_id)
    client_name = (payload.client_name or "").strip() or None
    # A shop allocation without a shop is meaningless; fall back to SHARED
    # instead of storing a half-labelled expense that reports cannot attribute.
    allocation = "SHOP" if client_name and payload.allocation == "SHOP" else "SHARED"
    doc = {
        "date": payload.date.isoformat(),
        "category_id": payload.category_id,
        "category_name": category_name,
        "amount": money(payload.amount),
        "description": (payload.description or "").strip() or None,
        "reference": (payload.reference or "").strip() or None,
        "payment_method": payload.payment_method,
        "is_recurring": payload.is_recurring,
        "notes": (payload.notes or "").strip() or None,
        "client_name": client_name,
        "allocation": allocation,
        "laundry_id": laundry_id,
        # Fuel expenses (additive, optional); laundry scoping unchanged.
        "expense_kind": payload.expense_kind,
        "taken_by_employee_id": taken_by_employee_id,
        "taken_by_employee_name": taken_by_employee_name,
        "fuel_type": (payload.fuel_type or "").strip() or None,
        "fuel_quantity": money(float(payload.fuel_quantity)) if payload.fuel_quantity is not None else None,
        "fuel_unit_price": money(float(payload.fuel_unit_price)) if payload.fuel_unit_price is not None else None,
        "vehicle": (payload.vehicle or "").strip() or None,
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }
    encrypted = encrypt_dict(doc, SENSITIVE_FIELDS)
    result = await expenses_collection().insert_one(encrypted)
    await log_audit(current_user, "create", "expense", str(result.inserted_id), details={"amount": payload.amount, "category": category_name, "allocation": allocation, "client": client_name})
    await idempotency.mark_processed(request, user_id, "expense", str(result.inserted_id))
    encrypted["_id"] = result.inserted_id
    return serialize(encrypted, SENSITIVE_FIELDS)


# ---------------- Expense Templates (fast daily entry) ----------------
@router.get("/expenses/templates")
async def list_expense_templates(
    current_user: dict = Depends(require_capability("expense:read")),
):
    """Frequently-used expense presets for one-tap entry."""
    cursor = (
        expense_templates_collection()
        .find(scoped_query({"is_active": {"$ne": False}}, resolve_laundry_id(current_user)))
        .sort([("usage_count", -1), ("name_search", 1)])
    )
    return [serialize(doc, TEMPLATE_SENSITIVE) async for doc in cursor]


@router.post("/expenses/templates")
async def create_expense_template(
    payload: ExpenseTemplateCreate,
    current_user: dict = Depends(require_capability("expense:write")),
):
    if not payload.name.strip():
        raise BadRequestError("Template name is required")
    laundry_id = resolve_laundry_id(current_user)
    # Tenant isolation: a "taken by" employee must belong to THIS laundry.
    taken_by_employee_id = (payload.taken_by_employee_id or "").strip() or None
    taken_by_employee_name = (payload.taken_by_employee_name or "").strip() or None
    if taken_by_employee_id:
        if not ObjectId.is_valid(taken_by_employee_id):
            raise BadRequestError("Invalid employee")
        emp = await employees_collection().find_one({"_id": ObjectId(taken_by_employee_id)})
        if not emp:
            raise BadRequestError("Employee not found in this laundry")
        # Tenant isolation (fail-closed 404, same rule as employees endpoints)
        assert_same_laundry(emp, laundry_id, "Employee")
        # trust server-side name, not client-supplied label; employee names are encrypted at rest
        try:
            emp_name = (decrypt_dict(emp, ["name"]).get("name") or emp.get("full_name") or "").strip()
        except (ValueError, KeyError):
            emp_name = (emp.get("full_name") or "").strip()
        taken_by_employee_name = emp_name or taken_by_employee_name
    category_name = await _resolve_category_name(payload.category_id, payload.category_name, laundry_id)
    now = datetime.now(timezone.utc)
    doc = {
        "name": payload.name.strip(),
        "name_search": payload.name.strip().lower(),
        "category_id": payload.category_id,
        "category_name": category_name,
        "description": (payload.description or "").strip() or None,
        "default_amount": money(float(payload.default_amount or 0)),
        "payment_method": payload.payment_method,
        "usage_count": 0,
        "is_active": True,
        "laundry_id": laundry_id,
        "created_at": now,
        "updated_at": now,
    }
    encrypted = encrypt_dict(doc, TEMPLATE_SENSITIVE)
    result = await expense_templates_collection().insert_one(encrypted)
    await log_audit(current_user, "create", "expense_template", str(result.inserted_id), details={"name": payload.name})
    encrypted["_id"] = result.inserted_id
    return serialize(encrypted, TEMPLATE_SENSITIVE)


@router.delete("/expenses/templates/{template_id}")
async def delete_expense_template(
    template_id: str,
    current_user: dict = Depends(require_capability("expense:write")),
):
    oid = ObjectId(template_id) if ObjectId.is_valid(template_id) else None
    if not oid:
        raise HTTPException(status_code=404, detail="Template not found")
    laundry_id = resolve_laundry_id(current_user)
    existing = await expense_templates_collection().find_one({"_id": oid})
    assert_same_laundry(existing, laundry_id, "Template")
    if not existing:
        raise HTTPException(status_code=404, detail="Template not found")
    await expense_templates_collection().update_one(
        owned_filter(oid, laundry_id), {"$set": {"is_active": False, "updated_at": datetime.now(timezone.utc)}}
    )
    await log_audit(current_user, "delete", "expense_template", template_id, details={})
    return {"success": True}


@router.put("/expenses/{expense_id}")
async def update_expense(
    expense_id: str,
    payload: ExpenseUpdate,
    current_user: dict = Depends(require_capability("expense:write")),
):
    oid = ObjectId(expense_id) if ObjectId.is_valid(expense_id) else None
    if not oid:
        raise HTTPException(status_code=404, detail="Expense not found")
    laundry_id = resolve_laundry_id(current_user)
    existing = await expenses_collection().find_one({"_id": oid})
    assert_same_laundry(existing, laundry_id, "Expense")
    if not existing:
        raise HTTPException(status_code=404, detail="Expense not found")

    data = payload.model_dump(exclude_none=True)
    updates = {}
    for key, val in data.items():
        if key == "date" and val is not None:
            updates["date"] = val.isoformat() if hasattr(val, "isoformat") else val
        elif key == "category_name":
            continue
        elif key == "amount" and val is not None:
            updates["amount"] = money(float(val))
        else:
            updates[key] = val
    if payload.category_name and payload.category_id:
        updates["category_name"] = await _resolve_category_name(payload.category_id, payload.category_name, laundry_id)
    if "client_name" in updates or "allocation" in updates:
        client = updates.get("client_name", existing.get("client_name"))
        client = str(client or "").strip() or None
        requested_allocation = updates.get("allocation", existing.get("allocation"))
        updates["client_name"] = client
        updates["allocation"] = "SHOP" if client and requested_allocation == "SHOP" else "SHARED"
    if any(k in SENSITIVE_FIELDS for k in updates):
        updates = encrypt_fields_for_update(existing, updates, SENSITIVE_FIELDS)
    updates["updated_at"] = datetime.now(timezone.utc)

    if len(updates) > 1:
        await expenses_collection().update_one(owned_filter(oid, laundry_id), {"$set": updates})
    updated = await expenses_collection().find_one(owned_filter(oid, laundry_id))
    await log_audit(current_user, "update", "expense", expense_id, details={})
    return serialize(updated, SENSITIVE_FIELDS)


@router.delete("/expenses/{expense_id}")
async def delete_expense(
    expense_id: str,
    current_user: dict = Depends(require_capability("expense:write")),
):
    oid = ObjectId(expense_id) if ObjectId.is_valid(expense_id) else None
    if not oid:
        raise HTTPException(status_code=404, detail="Expense not found")
    laundry_id = resolve_laundry_id(current_user)
    existing = await expenses_collection().find_one({"_id": oid})
    assert_same_laundry(existing, laundry_id, "Expense")
    if not existing:
        raise HTTPException(status_code=404, detail="Expense not found")
    await expenses_collection().delete_one(owned_filter(oid, laundry_id))
    await log_audit(current_user, "delete", "expense", expense_id, details={})
    return {"success": True}