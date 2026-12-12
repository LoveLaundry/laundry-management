"""Shared helpers, constants and router(s) for `salary`.

Split from `salary.py`; feature modules import from here and
`salary.py` re-exports attributes via ``__getattr__``.
"""
import asyncio
import calendar
from ..database.main_db import attendance_collection, company_settings_collection, extra_work_records_collection, holidays_collection, salary_advances_collection, salary_packages_collection, salary_slips_collection
from ..error_responses import BadRequestError, ConflictError, NotFoundError
from ..money import money
from ..tenancy import scoped_query
from bson import ObjectId
from datetime import date as date_cls
from fastapi import APIRouter
from typing import Optional
import logging
logger = logging.getLogger(__name__)


router = APIRouter(tags=["Salary Management"])


SENSITIVE_FIELDS = ["name", "phone", "nic", "notes"]

SENSITIVE_FIELDS = ["name", "phone", "nic", "notes"]
SALARY_SENSITIVE = ["notes"]

SALARY_SENSITIVE = ["notes"]
EMPLOYEE_SENSITIVE = ["name", "phone", "nic", "notes"]


def _parse_oid(value: str, label: str = "id") -> ObjectId:
    if not ObjectId.is_valid(value):
        raise NotFoundError(label, value)
    return ObjectId(value)


def _num(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


# â”€â”€ Helpers â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
DEFAULT_SETTINGS = {
    "company_name": "Love Laundry",
    "working_days_per_week": 6,
    "working_days_pattern": [0, 1, 2, 3, 4, 5],
    "default_overtime_rate": 0,
    "salary_basis_days": 30,
}


async def _get_company_settings(laundry_id: str) -> dict:
    query = {"key": "main"}
    if laundry_id:
        query = scoped_query(query, laundry_id)
    doc = await company_settings_collection().find_one(query)
    return {**DEFAULT_SETTINGS, **(doc or {})}


async def _get_holiday_dates(start: str, end: str, laundry_id: str) -> set:
    """Return ISO date strings in [start, end], expanding recurring (yearly) holidays."""
    start_date = date_cls.fromisoformat(start)
    end_date = date_cls.fromisoformat(end)
    result: set = set()

    holiday_query = {
        "$or": [
            {"date": {"$lte": end}},
            {"is_recurring": True, "date": {"$gt": end}},
        ]
    }
    if laundry_id:
        holiday_query = scoped_query(holiday_query, laundry_id)
    cursor = holidays_collection().find(holiday_query).sort("date", 1)
    async for doc in cursor:
        h_date = doc.get("date")
        if not h_date:
            continue
        try:
            hd = date_cls.fromisoformat(h_date)
        except (ValueError, AttributeError):
            continue
        if start_date <= hd <= end_date:
            result.add(h_date)
        if doc.get("is_recurring"):
            year = start_date.year
            while year <= end_date.year:
                try:
                    candidate = hd.replace(year=year)
                    if start_date <= candidate <= end_date:
                        result.add(candidate.isoformat())
                except ValueError:
                    logger.debug("non-fatal error suppressed", exc_info=True)
                year += 1
    return result


async def _get_attendance(employee_id: str, start: str, end: str, laundry_id: str) -> list:
    query = {
        "employee_id": employee_id,
        "date": {"$gte": start, "$lte": end},
    }
    if laundry_id:
        query = scoped_query(query, laundry_id)
    cursor = attendance_collection().find(query).sort("date", 1)
    return [doc async for doc in cursor]


async def _get_extra_work(employee_id: str, start: str, end: str, laundry_id: str) -> list:
    query = {
        "employee_id": employee_id,
        "date": {"$gte": start, "$lte": end},
    }
    if laundry_id:
        query = scoped_query(query, laundry_id)
    cursor = extra_work_records_collection().find(query).sort("date", 1)
    return [doc async for doc in cursor]


async def _get_outstanding_advances(employee_id: str, laundry_id: str) -> list:
    query = {
        "employee_id": employee_id,
        "status": "OUTSTANDING",
    }
    if laundry_id:
        query = scoped_query(query, laundry_id)
    cursor = salary_advances_collection().find(query).sort("date", 1)
    return [doc async for doc in cursor]


async def _collect(cursor) -> list:
    return [doc async for doc in cursor]


async def _prefetch_payroll_data(
    employee_ids: list,
    start_date: str,
    end_date: str,
    laundry_id: str,
) -> dict:
    """Load every payroll input for a batch of employees in a handful of queries
    instead of ~6 sequential round-trips per employee (N+1)."""
    ids = list(employee_ids)
    if not ids:
        return {
            "settings": await _get_company_settings(laundry_id),
            "holiday_dates": set(),
            "packages": {},
            "attendance": {},
            "extra_work": {},
            "advances": {},
            "slips": {},
        }

    settings_fut = _get_company_settings(laundry_id)
    holidays_fut = _get_holiday_dates(start_date, end_date, laundry_id)

    def _scope(query: dict) -> dict:
        return scoped_query(query, laundry_id)

    packages_fut = _collect(salary_packages_collection().find(_scope({
        "employee_id": {"$in": ids},
        "month": start_date[:7],
    })))
    attendance_fut = _collect(attendance_collection().find(_scope({
        "employee_id": {"$in": ids},
        "date": {"$gte": start_date, "$lte": end_date},
    })))
    extra_work_fut = _collect(extra_work_records_collection().find(_scope({
        "employee_id": {"$in": ids},
        "date": {"$gte": start_date, "$lte": end_date},
    })))
    advances_fut = _collect(salary_advances_collection().find(_scope({
        "employee_id": {"$in": ids},
        "status": "OUTSTANDING",
    })).sort("date", 1))
    slips_fut = _collect(salary_slips_collection().find(_scope({
        "employee_id": {"$in": ids},
        "period_start": {"$lte": end_date},
        "period_end": {"$gte": start_date},
        "status": {"$nin": ["CANCELLED", "DELETED"]},
    })))

    settings, holiday_dates, packages, attendance, extra_work, advances, slips = await asyncio.gather(
        settings_fut, holidays_fut, packages_fut, attendance_fut,
        extra_work_fut, advances_fut, slips_fut,
    )

    by_package: dict = {}
    for doc in packages:
        by_package.setdefault(doc.get("employee_id"), doc)

    def _group(records: list) -> dict:
        grouped: dict = {}
        for rec in records:
            grouped.setdefault(rec.get("employee_id"), []).append(rec)
        for lst in grouped.values():
            lst.sort(key=lambda r: str(r.get("date") or ""))
        return {k: v for k, v in grouped.items() if k is not None}

    by_slip: dict = {}
    for doc in slips:
        by_slip.setdefault(doc.get("employee_id"), doc)

    return {
        "settings": settings,
        "holiday_dates": holiday_dates,
        "packages": by_package,
        "attendance": _group(attendance),
        "extra_work": _group(extra_work),
        "advances": _group(advances),
        "slips": by_slip,
    }


# â”€â”€ Generic Period Salary Calculation â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
async def _calculate_period_salary(
    emp: dict,
    emp_decrypted: dict,
    start_date: str,
    end_date: str,
    period_type: str = "MONTHLY",
    preloaded: Optional[dict] = None,
    full_attendance: bool = False,
    *,
    laundry_id: str,
) -> dict:
    """Calculate salary for an arbitrary date period (monthly / weekly / custom).

    When ``preloaded`` is provided (batch payroll), all reads come from the
    prefetched maps instead of issuing per-employee database queries.

    When ``full_attendance`` is True every working day counts as attended,
    regardless of what has been recorded so far â€” used to project what the
    month would pay out if all employees attend all remaining days.
    """
    employee_id = str(emp["_id"])

    if preloaded is not None:
        settings = preloaded["settings"]
        holiday_dates = preloaded["holiday_dates"]
        salary_pkg = preloaded["packages"].get(employee_id)
        attendance_records = preloaded["attendance"].get(employee_id, [])
        extra_work_records = preloaded["extra_work"].get(employee_id, [])
        outstanding_advances = preloaded["advances"].get(employee_id, [])
        existing_slip = preloaded["slips"].get(employee_id)
    else:
        settings = await _get_company_settings(laundry_id)

        pkg_query = {
            "employee_id": employee_id,
            "month": start_date[:7],
        }
        if laundry_id:
            pkg_query = scoped_query(pkg_query, laundry_id)
        salary_pkg = await salary_packages_collection().find_one(pkg_query)

        holiday_dates = await _get_holiday_dates(start_date, end_date, laundry_id)
        attendance_records = await _get_attendance(employee_id, start_date, end_date, laundry_id)
        extra_work_records = await _get_extra_work(employee_id, start_date, end_date, laundry_id)
        outstanding_advances = await _get_outstanding_advances(employee_id, laundry_id)

        slip_query = {
            "employee_id": employee_id,
            "period_start": {"$lte": end_date},
            "period_end": {"$gte": start_date},
            "status": {"$nin": ["CANCELLED", "DELETED"]},
        }
        if laundry_id:
            slip_query = scoped_query(slip_query, laundry_id)
        existing_slip = await salary_slips_collection().find_one(slip_query)

    def _arr(field, default):
        if salary_pkg is not None and field in salary_pkg and salary_pkg.get(field) is not None:
            return salary_pkg.get(field)
        return default

    salary_type = (_arr("salary_type", emp.get("salary_type", "MONTHLY")) or "MONTHLY").upper()
    attendance_required = bool(_arr("attendance_required", emp.get("attendance_required", True)))
    basic_salary = _num(_arr("basic_salary", emp.get("basic_salary")))
    daily_rate = _num(_arr("daily_rate", emp.get("daily_rate")))
    weekly_rate = _num(_arr("weekly_rate", emp.get("weekly_rate")))
    contract_amount = _num(_arr("contract_amount", emp.get("contract_amount")))
    employee_overtime_rate = _num(_arr("overtime_rate", emp.get("overtime_rate")))
    epf_rate = _num(_arr("epf_rate", emp.get("epf_rate")))
    etf_rate = _num(_arr("etf_rate", emp.get("etf_rate")))
    salary_components = _arr("salary_components", emp.get("salary_components")) or []

    working_days_pattern = settings.get("working_days_pattern", [0, 1, 2, 3, 4, 5])
    salary_basis_days = settings.get("salary_basis_days", 30)
    basis_days = max(_num(emp.get("salary_basis_days")), salary_basis_days, 1)

    if salary_type == "CONTRACT":
        calculation_method = "CONTRACT"
    elif salary_type == "DAILY":
        calculation_method = "DAILY_WORKED_DAYS"
    elif salary_type == "WEEKLY":
        calculation_method = "WEEKLY_FIXED" if not attendance_required else "WEEKLY_ATTENDANCE"
    else:
        calculation_method = "FIXED_MONTHLY" if not attendance_required else "MONTHLY_ATTENDANCE"

    sdt = date_cls.fromisoformat(start_date)
    edt = date_cls.fromisoformat(end_date)
    if edt < sdt:
        raise BadRequestError("Period end must be after period start")

    joined_date_str = emp.get("joined_date")
    leaving_date_str = emp.get("leaving_date")

    effective_start = sdt
    if joined_date_str:
        try:
            jd = date_cls.fromisoformat(joined_date_str)
            if jd > effective_start:
                effective_start = jd
        except (ValueError, AttributeError):
            logger.debug("non-fatal error suppressed", exc_info=True)

    effective_end = edt
    if leaving_date_str:
        try:
            ld = date_cls.fromisoformat(leaving_date_str)
            if ld < effective_end:
                effective_end = ld
        except (ValueError, AttributeError):
            logger.debug("non-fatal error suppressed", exc_info=True)

    if effective_end < effective_start:
        effective_end = effective_start

    total_working_days = 0
    worked_days = 0.0
    absent_days = 0.0
    leave_days = 0.0
    holiday_count = 0
    weekend_count = 0
    total_ot_hours = 0.0

    attendance_by_date = {}
    for rec in attendance_records:
        attendance_by_date[rec["date"]] = rec

    day = effective_start
    while day <= effective_end:
        date_str = day.isoformat()
        dow = day.weekday()

        if dow not in working_days_pattern:
            weekend_count += 1
            day = date_cls.fromordinal(day.toordinal() + 1)
            continue

        if date_str in holiday_dates:
            holiday_count += 1
            day = date_cls.fromordinal(day.toordinal() + 1)
            continue

        total_working_days += 1
        att = attendance_by_date.get(date_str)
        if full_attendance:
            worked_days += 1
            if att:
                total_ot_hours += _num(att.get("overtime_hours"))
            day = date_cls.fromordinal(day.toordinal() + 1)
            continue
        if att:
            status = (att.get("status") or "ABSENT").upper()
            if status in ("PRESENT",):
                worked_days += 1
            elif status in ("HALF_DAY",):
                worked_days += 0.5
                if attendance_required:
                    absent_days += 0.5
            elif status in ("ON_LEAVE", "PAID_LEAVE"):
                leave_days += 1
            elif status in ("UNPAID_LEAVE", "ABSENT"):
                if attendance_required:
                    absent_days += 1
            else:
                if attendance_required:
                    absent_days += 1
            total_ot_hours += _num(att.get("overtime_hours"))
        else:
            if attendance_required:
                absent_days += 1
        day = date_cls.fromordinal(day.toordinal() + 1)

    effective_working_days = worked_days + leave_days

    effective_num_days = (effective_end - effective_start).days + 1
    partial_employment = (effective_start != sdt) or (effective_end != edt)

    adjusted_base = 0.0
    base_salary_for_period = 0.0

    if salary_type == "MONTHLY":
        if attendance_required:
            adjusted_base = money(basic_salary * effective_num_days / basis_days) if basic_salary > 0 else 0
            base_salary_for_period = money(adjusted_base * effective_working_days / effective_num_days) if adjusted_base > 0 else 0
        else:
            # FIXED_MONTHLY: pay the full configured amount regardless of 28/30/31 day months.
            # Only prorate for partial employment (joined/left mid-period).
            adjusted_base = money(basic_salary)
            base_salary_for_period = money(adjusted_base * effective_num_days / basis_days) if partial_employment else adjusted_base
    elif salary_type == "DAILY":
        base_salary_for_period = money(daily_rate * worked_days)
        adjusted_base = basic_salary or money(daily_rate * settings.get("working_days_per_week", 6))
    elif salary_type == "WEEKLY":
        weekly_amt = weekly_rate or money(daily_rate * settings.get("working_days_per_week", 6))
        if attendance_required:
            working_days_per_week = max(settings.get("working_days_per_week", 6), 1)
            base_salary_for_period = money(weekly_amt * worked_days / working_days_per_week)
            adjusted_base = money(weekly_amt * effective_num_days / 7) if weekly_amt > 0 else 0
        else:
            adjusted_base = money(weekly_amt * effective_num_days / 7) if weekly_amt > 0 else 0
            base_salary_for_period = adjusted_base
    elif salary_type == "CONTRACT":
        adjusted_base = money(contract_amount or basic_salary)
        base_salary_for_period = money(adjusted_base * effective_num_days / basis_days) if partial_employment else adjusted_base

    overtime_pay = 0.0
    overtime_rate = employee_overtime_rate or settings.get("default_overtime_rate", 0)
    if overtime_rate > 0 and total_ot_hours > 0:
        overtime_pay = money(total_ot_hours * overtime_rate)

    allowance_fixed = _num(_arr("allowance", emp.get("allowance")))
    allowance_type = (_arr("allowance_type", emp.get("allowance_type")) or "FIXED").upper()
    if allowance_type in ("DAYS", "ADJUSTED"):
        allowance_type = "ADJUSTED"
    allowance_for_period = 0.0
    if allowance_fixed > 0:
        if not attendance_required:
            allowance_for_period = money(allowance_fixed)
        elif allowance_type == "ADJUSTED":
            if salary_type == "MONTHLY" and basic_salary > 0 and base_salary_for_period > 0:
                ratio = round(base_salary_for_period / basic_salary, 4)
            else:
                ratio = round(effective_working_days / max(effective_num_days, 1), 4)
            allowance_for_period = money(allowance_fixed * ratio)
        elif allowance_type == "ATTENDANCE":
            if salary_type == "MONTHLY" and basic_salary > 0:
                ratio = round((adjusted_base * worked_days / max(effective_num_days, 1)) / max(basic_salary, 1), 4)
            else:
                ratio = round(worked_days / max(effective_num_days, 1), 4)
            allowance_for_period = money(allowance_fixed * ratio)
        else:
            allowance_for_period = money(allowance_fixed)

    extra_work_total = 0.0
    extra_work_details = []
    for ew in extra_work_records:
        extra_work_total += _num(ew.get("amount"))
        extra_work_details.append({
            "category_id": ew.get("category_id"),
            "category_name": ew.get("category_name"),
            "date": ew.get("date"),
            "units": ew.get("units"),
            "rate": ew.get("rate"),
            "amount": ew.get("amount"),
        })

    bonus_total = 0.0
    other_payments_total = 0.0
    other_deductions_total = 0.0
    components_snapshot = []
    if salary_components:
        for comp in salary_components:
            ctype = (comp.get("type") or "OTHER_PAYMENT").upper()
            cname = (comp.get("name") or "").strip()
            camount = _num(comp.get("amount"))
            if camount <= 0:
                continue
            components_snapshot.append({"type": ctype, "name": cname, "amount": money(camount)})
            if ctype == "BONUS":
                bonus_total += camount
            elif ctype in ("DEDUCTION", "OTHER_DEDUCTION"):
                other_deductions_total += camount
            else:
                other_payments_total += camount

    epf_employee = 0.0
    epf_employer = 0.0
    etf_employer = 0.0
    epf_base = (_arr("epf_base", emp.get("epf_base")) or "ADJUSTED").upper()
    if epf_base == "FULL":
        epf_basis = money(basic_salary)
    elif epf_base == "ATTENDANCE":
        epf_basis = money(adjusted_base * worked_days / max(effective_num_days, 1)) if attendance_required else money(base_salary_for_period)
    else:
        epf_basis = money(base_salary_for_period)
    etf_basis = epf_basis
    if epf_rate > 0:
        epf_employee = money(epf_basis * epf_rate / 100)
        epf_employer = money(epf_basis * epf_rate / 100)
    if etf_rate > 0:
        etf_employer = money(etf_basis * etf_rate / 100)

    total_advance_deductions = 0.0
    advance_details = []
    for adv in outstanding_advances:
        amt = _num(adv.get("outstanding", 0))
        total_advance_deductions += amt
        advance_details.append({
            "advance_id": str(adv["_id"]),
            "date": adv.get("date"),
            "original_amount": adv.get("amount"),
            "amount_deducted": amt,
            "reason": adv.get("reason"),
        })

    gross_salary = money(base_salary_for_period + overtime_pay + extra_work_total + allowance_for_period + bonus_total + other_payments_total)
    total_deductions = money(epf_employee + total_advance_deductions + other_deductions_total)
    net_salary = money(gross_salary - total_deductions)

    return {
        "employee_id": employee_id,
        "employee_name": emp_decrypted.get("name"),
        "salary_type": salary_type,
        "pay_frequency": salary_type,
        "attendance_required": attendance_required,
        "calculation_method": calculation_method,
        "period_type": period_type,
        "period_start": start_date,
        "period_end": end_date,
        "calendar_days": effective_num_days,
        "effective_start": effective_start.isoformat(),
        "effective_end": effective_end.isoformat(),
        "total_working_days": total_working_days,
        "worked_days": worked_days,
        "absent_days": absent_days,
        "leave_days": leave_days,
        "holiday_count": holiday_count,
        "weekend_count": weekend_count,
        "overtime_hours": total_ot_hours,
        "overtime_rate": overtime_rate,
        "overtime_pay": overtime_pay,
        "basic_salary": basic_salary,
        "daily_rate": daily_rate,
        "weekly_rate": weekly_rate,
        "contract_amount": contract_amount,
        "adjusted_base_salary": adjusted_base,
        "base_salary_for_period": base_salary_for_period,
        "allowance": allowance_fixed,
        "allowance_type": allowance_type,
        "allowance_for_period": allowance_for_period,
        "bonus": money(bonus_total),
        "other_payments": money(other_payments_total),
        "components": components_snapshot,
        "extra_work_total": extra_work_total,
        "extra_work_details": extra_work_details,
        "epf_rate": epf_rate,
        "etf_rate": etf_rate,
        "epf_base": epf_base,
        "epf_basis": epf_basis,
        "epf_employee": epf_employee,
        "epf_employer": epf_employer,
        "etf_employer": etf_employer,
        "gross_salary": gross_salary,
        "advance_deductions": total_advance_deductions,
        "advance_details": advance_details,
        "other_deductions": money(other_deductions_total),
        "total_deductions": total_deductions,
        "net_salary": net_salary,
        "existing_slip_id": str(existing_slip["_id"]) if existing_slip else None,
        "existing_slip_status": existing_slip.get("status") if existing_slip else None,
        "existing_slip_period": (
            f"{existing_slip.get('period_start')} to {existing_slip.get('period_end')}"
            if existing_slip else None
        ),
    }


# â”€â”€ Generate / Save Salary Slip â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
async def _find_overlapping_slip(
    employee_id: str,
    start_str: str,
    end_str: str,
    laundry_id: Optional[str] = None,
) -> Optional[dict]:
    """Return the first non-cancelled/deleted slip whose date range overlaps
    [start_str, end_str] for the same employee. Prevents the same date from
    being paid more than once (e.g. weekly slip + custom range slip)."""
    query = {
        "employee_id": employee_id,
        "status": {"$nin": ["CANCELLED", "DELETED"]},
        "period_start": {"$lte": end_str},
        "period_end": {"$gte": start_str},
    }
    if laundry_id:
        query = scoped_query(query, laundry_id)
    return await salary_slips_collection().find_one(query)


async def _validate_advance_details(advance_details: list, period_start_str: str, laundry_id: str) -> tuple:
    """Validate slip advance deductions against the live advance balances."""
    if not advance_details:
        return [], 0.0

    seen = set()
    total = 0.0
    normalized = []
    for d in advance_details:
        adv_id = d.get("advance_id")
        if not adv_id or not ObjectId.is_valid(adv_id):
            continue
        if adv_id in seen:
            raise ConflictError(f"Advance {adv_id} is listed more than once on this slip")
        seen.add(adv_id)

    if not seen:
        return [], 0.0

    adv_query = {"_id": {"$in": [ObjectId(a) for a in seen]}}
    if laundry_id:
        adv_query = scoped_query(adv_query, laundry_id)
    adv_docs = await salary_advances_collection().find(adv_query).to_list(length=None)
    adv_map = {str(a["_id"]): a for a in adv_docs}

    for d in advance_details:
        adv_id = d.get("advance_id")
        if not adv_id or not ObjectId.is_valid(adv_id):
            continue
        adv = adv_map.get(adv_id)
        if not adv:
            raise NotFoundError("Advance", adv_id)
        amt = money(_num(d.get("amount_deducted")))
        outstanding = money(_num(adv.get("outstanding")))
        if amt < 0:
            raise BadRequestError(f"Advance {adv_id} deduction amount cannot be negative")
        if amt == 0:
            continue
        if amt > outstanding + 0.005:
            raise ConflictError(
                f"Deduction {amt:g} for advance {adv_id} exceeds its remaining balance {outstanding:g}"
            )
        total += amt
        normalized.append({
            "advance_id": adv_id,
            "date": d.get("date") or period_start_str,
            "original_amount": adv.get("amount"),
            "amount_deducted": amt,
            "reason": d.get("reason"),
            "requested_amount": d.get("requested_amount"),
            "status": adv.get("status", "OUTSTANDING"),
        })

    return normalized, money(total)


# â”€â”€ Salary package overrides (per-month arrangement) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
def _validate_month(value: str) -> str:
    parts = str(value or "").split("-")
    if len(parts) != 2 or len(parts[0]) != 4 or len(parts[1]) != 2:
        raise BadRequestError("Month must be in YYYY-MM format")
    y, m = parts
    if not (y.isdigit() and m.isdigit() and (1 <= int(m) <= 12)):
        raise BadRequestError("Month must be a valid YYYY-MM value")
    return f"{int(y):04d}-{int(m):02d}"


async def _package_locked(employee_id: str, month: str, laundry_id: str) -> bool:
    year, mon = int(month[:4]), int(month[5:7])
    num_days = calendar.monthrange(year, mon)[1]
    query = {
        "employee_id": employee_id,
        "period_start": f"{month}-01",
        "period_end": f"{month}-{num_days:02d}",
        "status": {"$in": ["FINALIZED", "PAID"]},
    }
    if laundry_id:
        query = scoped_query(query, laundry_id)
    existing = await salary_slips_collection().find_one(query)
    return existing is not None

