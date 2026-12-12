"""salary calc.py.

Split from `salary.py`; shares router(s) from
`salary_common`.
"""
import asyncio
import calendar
from ..auth_helper import require_capability
from ..crypto_helper import decrypt_dict
from ..database.main_db import employees_collection
from ..error_responses import NotFoundError
from ..models import SalarySlipCreate
from ..money import money
from ..router_utils import log_audit
from ..tenancy import assert_same_laundry, resolve_laundry_id, scoped_query
from datetime import date as date_cls
from fastapi import Depends, Query
from .salary_common import EMPLOYEE_SENSITIVE, _calculate_period_salary, _num, _parse_oid, _prefetch_payroll_data, router
from .salary_slips import create_salary_slip


# â”€â”€ Salary Calculation Endpoint (monthly) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
@router.post("/salary/calculate")
@router.get("/salary/calculate")
async def calculate_salary(
    employee_id: str = Query(...),
    year: int = Query(...),
    month: int = Query(...),
    current_user: dict = Depends(require_capability("salary:read")),
):
    emp_oid = _parse_oid(employee_id, "employee")
    laundry_id = resolve_laundry_id(current_user)
    emp = await employees_collection().find_one({"_id": emp_oid})
    assert_same_laundry(emp, laundry_id, "Employee")
    if not emp:
        raise NotFoundError("Employee", employee_id)

    emp_decrypted = decrypt_dict(emp, EMPLOYEE_SENSITIVE)
    num_days = calendar.monthrange(year, month)[1]
    start_date = f"{year:04d}-{month:02d}-01"
    end_date = f"{year:04d}-{month:02d}-{num_days:02d}"
    return await _calculate_period_salary(emp, emp_decrypted, start_date, end_date, period_type="MONTHLY", laundry_id=laundry_id)


# â”€â”€ Period / Weekly Salary Calculation â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
@router.post("/salary/calculate-period")
@router.get("/salary/calculate-period")
async def calculate_period_salary(
    employee_id: str = Query(...),
    period_start: str = Query(...),
    period_end: str = Query(...),
    period_type: str = Query("MONTHLY"),
    current_user: dict = Depends(require_capability("salary:read")),
):
    emp_oid = _parse_oid(employee_id, "employee")
    laundry_id = resolve_laundry_id(current_user)
    emp = await employees_collection().find_one({"_id": emp_oid})
    assert_same_laundry(emp, laundry_id, "Employee")
    if not emp:
        raise NotFoundError("Employee", employee_id)

    emp_decrypted = decrypt_dict(emp, EMPLOYEE_SENSITIVE)
    return await _calculate_period_salary(emp, emp_decrypted, period_start, period_end, period_type=period_type, laundry_id=laundry_id)


# â”€â”€ Payroll preview (all active employees for a month) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
@router.get("/salary/payroll-preview")
async def payroll_preview(
    year: int = Query(...),
    month: int = Query(...),
    current_user: dict = Depends(require_capability("salary:read")),
):
    num_days = calendar.monthrange(year, month)[1]
    start_date = f"{year:04d}-{month:02d}-01"
    end_date = f"{year:04d}-{month:02d}-{num_days:02d}"
    laundry_id = resolve_laundry_id(current_user)

    emps = [emp async for emp in employees_collection().find(scoped_query({"is_active": True}, laundry_id))]

    results = []
    if emps:
        preloaded = await _prefetch_payroll_data(
            [str(e["_id"]) for e in emps], start_date, end_date, laundry_id,
        )
        sem = asyncio.Semaphore(8)

        async def _calc(emp: dict) -> dict:
            async with sem:
                emp_decrypted = decrypt_dict(emp, EMPLOYEE_SENSITIVE)
                calc = await _calculate_period_salary(
                    emp, emp_decrypted, start_date, end_date, "MONTHLY", preloaded=preloaded, laundry_id=laundry_id,
                )
                if not calc.get("attendance_required"):
                    calc["projected_worked_days"] = calc.get("worked_days")
                    calc["projected_gross_salary"] = _num(calc.get("gross_salary"))
                    calc["projected_net_salary"] = _num(calc.get("net_salary"))
                else:
                    projected = await _calculate_period_salary(
                        emp, emp_decrypted, start_date, end_date, "MONTHLY",
                        preloaded=preloaded, full_attendance=True, laundry_id=laundry_id,
                    )
                    calc["projected_worked_days"] = int(projected.get("worked_days") or 0)
                    calc["projected_gross_salary"] = money(_num(projected.get("gross_salary")))
                    calc["projected_net_salary"] = money(_num(projected.get("net_salary")))
                return calc

        outs = await asyncio.gather(*(_calc(e) for e in emps), return_exceptions=True)
        for out in outs:
            if isinstance(out, Exception):
                continue
            results.append(out)

    results.sort(key=lambda r: str(r.get("employee_name") or ""))
    total_net = money(sum(_num(r.get("net_salary")) for r in results))
    projected_total_net = money(sum(_num(r.get("projected_net_salary")) for r in results))
    return {
        "year": year,
        "month": month,
        "period_start": start_date,
        "period_end": end_date,
        "count": len(results),
        "total_gross": money(sum(_num(r.get("gross_salary")) for r in results)),
        "total_deductions": money(sum(_num(r.get("total_deductions")) for r in results)),
        "total_net": total_net,
        "projected_total_gross": money(sum(_num(r.get("projected_gross_salary")) for r in results)),
        "projected_total_deductions": money(sum(_num(r.get("total_deductions")) for r in results)),
        "projected_total_net": projected_total_net,
        "projected_total_net_variance": money(projected_total_net - total_net),
        "employees": results,
    }


# â”€â”€ Run payroll (create DRAFT slips for all employees missing one) â”€â”€â”€â”€â”€â”€â”€â”€â”€
@router.post("/salary/payroll-run")
async def run_payroll(
    year: int = Query(...),
    month: int = Query(...),
    current_user: dict = Depends(require_capability("salary:write")),
):
    num_days = calendar.monthrange(year, month)[1]
    start_date = f"{year:04d}-{month:02d}-01"
    end_date = f"{year:04d}-{month:02d}-{num_days:02d}"
    laundry_id = resolve_laundry_id(current_user)

    emps = [emp async for emp in employees_collection().find(scoped_query({"is_active": True}, laundry_id))]

    skipped = []
    to_create = []
    preloaded = None
    if emps:
        preloaded = await _prefetch_payroll_data(
            [str(e["_id"]) for e in emps], start_date, end_date, laundry_id,
        )
        for emp in emps:
            employee_id = str(emp["_id"])
            existing = preloaded["slips"].get(employee_id)
            if existing:
                skipped.append({"employee_id": employee_id, "slip_id": str(existing["_id"])})
                continue
            to_create.append(emp)

    created = []
    failed = []

    if to_create:
        sem = asyncio.Semaphore(6)

        async def _create(emp: dict) -> tuple:
            employee_id = str(emp["_id"])
            try:
                async with sem:
                    emp_decrypted = decrypt_dict(emp, EMPLOYEE_SENSITIVE)
                    calc = await _calculate_period_salary(
                        emp, emp_decrypted, start_date, end_date, "MONTHLY", preloaded=preloaded, laundry_id=laundry_id,
                    )
                    payload = SalarySlipCreate(
                        employee_id=employee_id,
                        period_type="MONTHLY",
                        period_start=date_cls.fromisoformat(start_date),
                        period_end=date_cls.fromisoformat(end_date),
                        basic_salary=_num(calc.get("basic_salary")),
                        adjusted_base_salary=_num(calc.get("adjusted_base_salary")),
                        base_salary_for_period=_num(calc.get("base_salary_for_period")),
                        calendar_days=int(calc.get("calendar_days") or 30),
                        working_days=int(calc.get("total_working_days") or 0),
                        worked_days=_num(calc.get("worked_days")),
                        absent_days=_num(calc.get("absent_days")),
                        leave_days=_num(calc.get("leave_days")),
                        holiday_count=int(calc.get("holiday_count") or 0),
                        weekend_count=int(calc.get("weekend_count") or 0),
                        overtime_hours=_num(calc.get("overtime_hours")),
                        overtime_rate=_num(calc.get("overtime_rate")),
                        overtime_pay=_num(calc.get("overtime_pay")),
                        extra_work_total=_num(calc.get("extra_work_total")),
                        extra_work_details=calc.get("extra_work_details") or [],
                        allowances=_num(calc.get("allowance_for_period")),
                        bonus=_num(calc.get("bonus")),
                        other_payments=_num(calc.get("other_payments")),
                        other_deductions=_num(calc.get("other_deductions")),
                        components=calc.get("components") or [],
                        attendance_required=bool(calc.get("attendance_required", True)),
                        calculation_method=calc.get("calculation_method") or "MONTHLY_ATTENDANCE",
                        epf_employee=_num(calc.get("epf_employee")),
                        epf_employer=_num(calc.get("epf_employer")),
                        etf_employer=_num(calc.get("etf_employer")),
                        epf_base=calc.get("epf_base") or "ADJUSTED",
                        advance_deductions=_num(calc.get("advance_deductions")),
                        advance_details=calc.get("advance_details") or [],
                        status="DRAFT",
                    )
                    slip = await create_salary_slip(payload, current_user)
                    return ("ok", slip)
            except Exception as exc:
                return ("err", {"employee_id": employee_id, "error": str(exc)})

        outs = await asyncio.gather(*(_create(e) for e in to_create), return_exceptions=True)
        for out in outs:
            if isinstance(out, Exception):
                failed.append({"employee_id": "", "error": str(out)})
                continue
            kind, value = out
            if kind == "ok":
                created.append(value)
            else:
                failed.append(value)

    await log_audit(current_user,
        "run_payroll", "salary_slip", None,
        details={"year": year, "month": month, "created": len(created), "skipped": len(skipped), "failed": len(failed)},
    )
    return {"created": created, "count": len(created), "skipped": skipped, "failed": failed}

