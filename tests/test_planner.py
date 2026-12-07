import math
import statistics
from datetime import timedelta

import pytest

from reorder.planner import SERVICE_FACTOR, URGENCY_LABELS, PlanError, plan_order
from reorder.store import as_of, connect


@pytest.fixture(scope="module")
def con():
    return connect()


@pytest.fixture(scope="module")
def full(con):
    return plan_order(con)


def test_quantities_are_whole_cases(full):
    assert full.lines
    for line in full.lines:
        assert line.quantity > 0
        assert line.quantity % line.order_multiple == 0
        assert line.line_cost == pytest.approx(line.quantity * line.unit_cost, abs=0.01)


@pytest.mark.parametrize("budget", [25, 300, 800, 2500, 6000])
def test_budget_is_never_exceeded(con, budget):
    plan = plan_order(con, budget=budget)
    assert plan.total <= budget
    assert plan.lines


def test_most_urgent_products_are_funded_first(con):
    plan = plan_order(con, budget=1500)
    tiers = {label: i for i, label in URGENCY_LABELS.items()}
    funded = [tiers[line.urgency] for line in plan.lines]
    assert funded == sorted(funded)
    assert plan.left_out
    # A product is only left out when not even one case of it fit in what was left of the budget.
    for line in plan.left_out:
        assert line.unit_cost * line.order_multiple > plan.budget - plan.total


def test_one_product_by_hand(con, full):
    """Recompute one line straight from the raw rows, without the planner's SQL."""
    line = max(full.lines, key=lambda l: l.line_cost)
    today = as_of(con)
    window = [today - timedelta(days=i) for i in range(28)]
    sold = dict(con.execute(
        "SELECT sale_date, units_sold FROM daily_sales WHERE sku_id = ? AND sale_date > ?",
        [line.sku_id, today - timedelta(days=28)]).fetchall())
    daily = [sold.get(day, 0) for day in window]
    lead, on_hand = con.execute(
        "SELECT p.lead_time_days, i.on_hand_units FROM products p JOIN daily_inventory i USING (sku_id) "
        "WHERE sku_id = ? AND i.snapshot_date = ?", [line.sku_id, today]).fetchone()

    need = statistics.mean(daily) * (lead + 7) + SERVICE_FACTOR * statistics.stdev(daily) * math.sqrt(lead) - on_hand
    assert line.quantity == math.ceil(need / line.order_multiple) * line.order_multiple
    assert line.on_hand == on_hand


def test_vendor_filter(con):
    plan = plan_order(con, vendor="bottler")
    assert plan.vendor == "Soft drink bottler (DSD)"
    assert {line.vendor for line in plan.lines} == {plan.vendor}


@pytest.mark.parametrize("vendor", ["distributor", "nobody"])
def test_unclear_vendor_is_an_error(con, vendor):
    with pytest.raises(PlanError, match="The vendors are"):
        plan_order(con, vendor=vendor)


def test_exclude_a_category(con, full):
    assert any(line.category == "Tobacco" for line in full.lines)
    plan = plan_order(con, exclude=["Tobacco"])
    assert not any(line.category == "Tobacco" for line in plan.lines)


def test_demand_changes_move_quantities(con, full):
    def drinks(plan):
        return sum(line.quantity for line in plan.lines if line.category == "Water & Sports Drinks")

    assert drinks(plan_order(con, demand_changes=[{"target": "Water & Sports Drinks", "percent": 50}])) > drinks(full)
    assert drinks(plan_order(con, demand_changes=[{"target": "Water & Sports Drinks", "percent": -60}])) < drinks(full)


def test_unmatched_targets_are_reported(con):
    plan = plan_order(con, exclude=["Unicorn chow"], demand_changes=[{"target": "Moon pies xl", "percent": 10}])
    assert any("Unicorn chow" in note for note in plan.notes)
    assert any("Moon pies xl" in note for note in plan.notes)


@pytest.mark.parametrize("kwargs", [
    {"days_to_cover": 0}, {"days_to_cover": 90}, {"budget": 0}, {"budget": -5},
    {"demand_changes": [{"target": "Tobacco", "percent": 500}]},
])
def test_bad_settings_are_errors(con, kwargs):
    with pytest.raises(PlanError):
        plan_order(con, **kwargs)


def test_csv_export(full):
    rows = full.to_csv().strip().splitlines()
    assert rows[0].startswith("Vendor,SKU,Product,Quantity")
    assert len(rows) == len(full.lines) + 2
    assert rows[-1].startswith(f"Total,,,,,{full.total:.2f}")
