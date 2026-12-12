"""Shared money module contract (Phase 3.13) — mirrors bill-service tests."""
from decimal import Decimal

from src.money import bill_totals, dec, item_line_total, money, q2, sum_amounts


def test_q2_rounds_half_up():
    assert q2("2.675") == Decimal("2.68")
    assert q2("0.125") == Decimal("0.13")


def test_no_float_drift():
    assert sum_amounts([0.1, 0.2]) == 0.3
    assert money(0.1 + 0.2) == 0.3


def test_item_line_total_discount_clamps():
    assert item_line_total({"unit_price": 100, "quantity": 2}) == 200.0
    assert item_line_total(
        {"unit_price": 10, "quantity": 1, "discount": 150, "discount_type": "PERCENT"}
    ) == 0.0


def test_bill_totals_single_source():
    totals = bill_totals(
        [{"unit_price": 100.0, "quantity": 2, "line_total": 200.0}],
        discounts=10, transport_fee=5.5, taxes=2.25,
    )
    assert totals == {
        "total_quantity": 2,
        "total_amount": 200.0,
        "grand_total": 197.75,
    }
