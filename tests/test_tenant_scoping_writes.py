"""Cross-tenant write protection for get/update/delete-by-id handlers.

Regression tests for the audit finding that several handlers resolved
``laundry_id`` but then queried/wrote by ``{"_id": oid}`` alone, letting a
session in laundry A deactivate or delete laundry B's records. Every case
below must answer 404 (the no-oracle contract) and leave the foreign
document untouched.
"""
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock

os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault("MASTER_KEY", "test-master-key-1234567890")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pytest
from fastapi import HTTPException
from mongomock_motor import AsyncMongoMockClient

from src.routers import employees as emp_router
from src.routers import holidays as hol_router
from src.routers import extra_work as ew_router
from src.routers import advances as adv_router
from src.routers import salary as sal_router
from src.routers import salary_attendance, salary_calc, salary_common, salary_packages, salary_slips

SALARY_MODULES = (salary_common, salary_calc, salary_slips, salary_attendance, salary_packages)

LAUNDRY_A = "acme"
LAUNDRY_B = "other"


def tenant_user(laundry_id=LAUNDRY_A):
    return {
        "auth_id": "tester",
        "user_id": "tester",
        "user_name": "Tester",
        "role": "ADMIN",
        "laundry_id": laundry_id,
        "laundries": [{"id": laundry_id, "role": "ADMIN", "status": "ACTIVE"}],
    }


@pytest.fixture
def db(monkeypatch):
    client = AsyncMongoMockClient()

    def bind(module, *names):
        for name in names:
            monkeypatch.setattr(module, name, (lambda coll=name: client["main"][coll]))

    bind(emp_router, "employees_collection", "salaries_collection", "attendance_collection")
    bind(hol_router, "holidays_collection")
    bind(ew_router, "extra_work_categories_collection", "extra_work_records_collection", "employees_collection")
    bind(adv_router, "salary_advances_collection", "employees_collection")
    for mod in SALARY_MODULES:
        for name in ("employees_collection", "attendance_collection", "salary_slips_collection",
                     "salary_advances_collection", "salary_packages_collection", "holidays_collection",
                     "extra_work_records_collection", "extra_work_categories_collection",
                     "company_settings_collection", "salaries_collection"):
            monkeypatch.setattr(mod, name, (lambda coll=name: client["main"][coll]), raising=False)
    for mod in (emp_router, hol_router, ew_router, adv_router, *SALARY_MODULES):
        monkeypatch.setattr(mod, "log_audit", AsyncMock(), raising=False)
    return client["main"]


async def _insert(collection, laundry_id, **extra):
    doc = {"laundry_id": laundry_id, "name": "rec", **extra}
    res = await collection().insert_one(doc)
    return res.inserted_id


# ── employees ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_delete_employee_cannot_touch_foreign_tenant(db):
    foreign_id = await _insert(emp_router.employees_collection, LAUNDRY_B, is_active=True)
    with pytest.raises(HTTPException) as err:
        await emp_router.delete_employee(str(foreign_id), tenant_user(LAUNDRY_A))
    assert err.value.status_code == 404
    survivor = await emp_router.employees_collection().find_one({"_id": foreign_id})
    assert survivor["is_active"] is True


@pytest.mark.asyncio
async def test_update_employee_cannot_touch_foreign_tenant(db):
    foreign_id = await _insert(emp_router.employees_collection, LAUNDRY_B, is_active=True)
    from src.models import EmployeeUpdate
    with pytest.raises(HTTPException) as err:
        await emp_router.update_employee(str(foreign_id), EmployeeUpdate(notes="tampered"), tenant_user(LAUNDRY_A))
    assert err.value.status_code == 404
    survivor = await emp_router.employees_collection().find_one({"_id": foreign_id})
    assert "tampered" not in str(survivor.get("notes") or "")


@pytest.mark.asyncio
async def test_delete_attendance_cannot_touch_foreign_tenant(db):
    foreign_id = await _insert(
        emp_router.attendance_collection, LAUNDRY_B,
        employee_id="e-b", date="2026-10-01", status="PRESENT",
    )
    with pytest.raises(HTTPException) as err:
        await emp_router.delete_attendance(str(foreign_id), tenant_user(LAUNDRY_A))
    assert err.value.status_code == 404
    assert await emp_router.attendance_collection().find_one({"_id": foreign_id})


@pytest.mark.asyncio
async def test_activate_employee_cannot_touch_foreign_tenant(db):
    foreign_id = await _insert(emp_router.employees_collection, LAUNDRY_B, is_active=False)
    with pytest.raises(HTTPException) as err:
        await emp_router.activate_employee(str(foreign_id), tenant_user(LAUNDRY_A))
    assert err.value.status_code == 404
    survivor = await emp_router.employees_collection().find_one({"_id": foreign_id})
    assert survivor["is_active"] is False


# ── holidays ──────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_delete_holiday_cannot_touch_foreign_tenant(db):
    foreign_id = await _insert(hol_router.holidays_collection, LAUNDRY_B, date="2026-12-25")
    with pytest.raises(HTTPException) as err:
        await hol_router.delete_holiday(str(foreign_id), tenant_user(LAUNDRY_A))
    assert err.value.status_code == 404
    assert await hol_router.holidays_collection().find_one({"_id": foreign_id})


@pytest.mark.asyncio
async def test_update_holiday_cannot_touch_foreign_tenant(db):
    foreign_id = await _insert(hol_router.holidays_collection, LAUNDRY_B, date="2026-12-25")
    from src.models import HolidayUpdate
    with pytest.raises(HTTPException) as err:
        await hol_router.update_holiday(str(foreign_id), HolidayUpdate(name="Renamed"), tenant_user(LAUNDRY_A))
    assert err.value.status_code == 404


# ── extra work ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_delete_extra_work_record_cannot_touch_foreign_tenant(db):
    foreign_id = await _insert(
        ew_router.extra_work_records_collection, LAUNDRY_B,
        employee_id="e-b", category_id="c-b", date="2026-10-01", amount=50.0,
    )
    with pytest.raises(HTTPException) as err:
        await ew_router.delete_record(str(foreign_id), tenant_user(LAUNDRY_A))
    assert err.value.status_code == 404
    assert await ew_router.extra_work_records_collection().find_one({"_id": foreign_id})


@pytest.mark.asyncio
async def test_create_extra_work_record_rejects_foreign_employee(db):
    from src.models import ExtraWorkRecordCreate
    from datetime import date
    foreign_emp = await _insert(ew_router.employees_collection, LAUNDRY_B)
    foreign_cat = await _insert(ew_router.extra_work_categories_collection, LAUNDRY_B, is_active=True)
    payload = ExtraWorkRecordCreate(
        employee_id=str(foreign_emp), category_id=str(foreign_cat),
        date=date(2026, 10, 1), amount=10.0,
    )
    with pytest.raises(HTTPException) as err:
        await ew_router.create_record(payload, tenant_user(LAUNDRY_A))
    assert err.value.status_code == 404


# ── advances ──────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_create_advance_rejects_foreign_employee(db):
    from src.models import AdvanceCreate
    from datetime import date
    foreign_emp = await _insert(adv_router.employees_collection, LAUNDRY_B)
    payload = AdvanceCreate(employee_id=str(foreign_emp), amount=100.0, date=date(2026, 10, 1))
    with pytest.raises(HTTPException) as err:
        await adv_router.create_advance(payload, tenant_user(LAUNDRY_A))
    assert err.value.status_code == 404


# ── salary engine reads/writes ────────────────────────────────────────────

@pytest.mark.asyncio
async def test_salary_calculate_rejects_foreign_employee(db):
    foreign_emp = await _insert(sal_router.employees_collection, LAUNDRY_B)
    with pytest.raises(HTTPException) as err:
        await sal_router.calculate_salary(
            employee_id=str(foreign_emp), year=2026, month=10, current_user=tenant_user(LAUNDRY_A)
        )
    assert err.value.status_code == 404


@pytest.mark.asyncio
async def test_bulk_day_attendance_rejects_foreign_employee(db):
    from types import SimpleNamespace
    from src.models import AttendanceBulkDay, AttendanceBulkRecord
    from datetime import date
    foreign_emp = await _insert(sal_router.employees_collection, LAUNDRY_B)
    payload = AttendanceBulkDay(
        date=date(2026, 10, 1),
        records=[AttendanceBulkRecord(employee_id=str(foreign_emp), status="PRESENT")],
    )
    fake_request = SimpleNamespace(headers={})
    with pytest.raises(HTTPException) as err:
        await sal_router.bulk_day_attendance(payload, tenant_user(LAUNDRY_A), fake_request)
    assert err.value.status_code == 404
    assert await sal_router.attendance_collection().count_documents({}) == 0


@pytest.mark.asyncio
async def test_bulk_set_attendance_rejects_foreign_employee(db):
    foreign_emp = await _insert(sal_router.employees_collection, LAUNDRY_B)
    with pytest.raises(HTTPException) as err:
        await sal_router.bulk_set_attendance(
            employee_id=str(foreign_emp), dates=["2026-10-01"], status="PRESENT",
            overtime_hours=0, current_user=tenant_user(LAUNDRY_A),
        )
    assert err.value.status_code == 404


@pytest.mark.asyncio
async def test_attendance_summary_rejects_foreign_employee(db):
    foreign_emp = await _insert(sal_router.employees_collection, LAUNDRY_B)
    with pytest.raises(HTTPException) as err:
        await sal_router.attendance_summary(
            employee_id=str(foreign_emp), start_date="2026-10-01", end_date="2026-10-31",
            current_user=tenant_user(LAUNDRY_A),
        )
    assert err.value.status_code == 404
