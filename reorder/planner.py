"""Works out what to order. Plain math, no AI: the assistant calls this and explains the result.

For every product the store still carries:
  daily demand   = average units sold per day over the last 28 days (days with no sales count as 0)
  needed         = daily demand x (delivery lead time + days the order should cover)
  safety stock   = 1.65 x day-to-day swing in sales x square root of lead time  (about a 95% chance of not running out)
  order          = needed + safety stock - stock on hand, rounded UP to the vendor's case size

If there's a budget and the order costs more, products are funded in this order:
  1. ones that will run out before the truck can get here
  2. ones that will run out during the days the order covers
  3. everything else (just topping up safety stock)
and within each group, the products that brought in the most money in the last 90 days go first.

What it doesn't know: orders already placed that haven't arrived yet, and promotions or holidays unless you add them
as demand changes.
"""

import csv
import io
import math
from dataclasses import asdict, dataclass, field

import duckdb

from .store import as_of

SERVICE_FACTOR = 1.65  # z-score for about a 95% service level
DEMAND_WINDOW_DAYS = 28
URGENCY_LABELS = {
    0: "runs out before the delivery arrives",
    1: "runs out during the days this order covers",
    2: "safety stock top-up",
}

PRODUCT_STATS_SQL = f"""
WITH today AS (SELECT max(snapshot_date) AS d FROM daily_inventory),
days AS (
    SELECT CAST(unnest(range(d - INTERVAL {DEMAND_WINDOW_DAYS - 1} DAY, d + INTERVAL 1 DAY, INTERVAL 1 DAY)) AS DATE) AS day
    FROM today
),
carried AS (SELECT * FROM products WHERE is_active),
daily AS (  -- one row per product per day, 0 on days it didn't sell
    SELECT c.sku_id, coalesce(s.units_sold, 0) AS units
    FROM carried c CROSS JOIN days
    LEFT JOIN daily_sales s ON s.sku_id = c.sku_id AND s.sale_date = days.day
),
demand AS (SELECT sku_id, avg(units) AS avg_daily, coalesce(stddev_samp(units), 0) AS sd_daily FROM daily GROUP BY sku_id),
stock AS (SELECT i.sku_id, i.on_hand_units FROM daily_inventory i, today WHERE i.snapshot_date = today.d),
rules AS (  -- the order multiple in effect today (case pack, or 1 for items bought as single units)
    SELECT r.sku_id, arg_max(r.order_multiple, r.effective_date) AS order_multiple
    FROM reorder_settings r, today WHERE r.effective_date <= today.d GROUP BY r.sku_id
),
revenue AS (
    SELECT s.sku_id, sum(s.net_sales) AS revenue_90d
    FROM daily_sales s, today WHERE s.sale_date > today.d - INTERVAL 90 DAY GROUP BY s.sku_id
)
SELECT c.sku_id, c.product_name, c.category, c.vendor, CAST(c.unit_cost AS DOUBLE) AS unit_cost, c.lead_time_days,
       coalesce(rules.order_multiple, c.case_pack) AS order_multiple, stock.on_hand_units,
       demand.avg_daily, demand.sd_daily, CAST(coalesce(revenue.revenue_90d, 0) AS DOUBLE) AS revenue_90d
FROM carried c
JOIN demand USING (sku_id)
JOIN stock USING (sku_id)
LEFT JOIN rules USING (sku_id)
LEFT JOIN revenue USING (sku_id)
ORDER BY c.sku_id
"""


class PlanError(ValueError):
    """The request can't be planned as asked (unknown vendor, bad budget...). The message says how to fix it."""


@dataclass
class OrderLine:
    sku_id: str
    product_name: str
    category: str
    vendor: str
    quantity: int
    order_multiple: int
    unit_cost: float
    line_cost: float
    on_hand: int
    daily_demand: float
    lead_time_days: int
    days_of_stock: float | None
    urgency: str
    reason: str


@dataclass
class OrderPlan:
    as_of: str
    vendor: str | None
    budget: float | None
    days_to_cover: int
    lines: list[OrderLine] = field(default_factory=list)
    left_out: list[OrderLine] = field(default_factory=list)  # needed, but didn't fit the budget
    cut_to_fit: list[str] = field(default_factory=list)  # sku_ids ordered in a smaller amount to fit the budget
    notes: list[str] = field(default_factory=list)

    @property
    def total(self) -> float:
        return round(sum(line.line_cost for line in self.lines), 2)

    def by_vendor(self) -> dict[str, float]:
        totals: dict[str, float] = {}
        for line in self.lines:
            totals[line.vendor] = round(totals.get(line.vendor, 0) + line.line_cost, 2)
        return totals

    def to_csv(self) -> str:
        """The order as a spreadsheet the manager can check, edit and send to the vendor."""
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["Vendor", "SKU", "Product", "Quantity", "Unit cost", "Line cost", "On hand",
                         "Sells per day", "Days of stock left", "Why"])
        for line in sorted(self.lines, key=lambda l: (l.vendor, l.product_name)):
            writer.writerow([line.vendor, line.sku_id, line.product_name, line.quantity, f"{line.unit_cost:.2f}",
                             f"{line.line_cost:.2f}", line.on_hand, line.daily_demand,
                             "" if line.days_of_stock is None else line.days_of_stock, line.reason])
        writer.writerow(["Total", "", "", "", "", f"{self.total:.2f}"])
        return out.getvalue()

    def to_dict(self) -> dict:
        """What Claude gets back: every number it may need, as a compact table to keep the request small."""
        urgency_code = {label: code for code, label in enumerate(URGENCY_LABELS.values())}
        return {
            "as_of": self.as_of,
            "vendor": self.vendor or "all vendors",
            "budget": self.budget,
            "days_to_cover": self.days_to_cover,
            "total_cost": self.total,
            "cost_by_vendor": self.by_vendor(),
            "line_count": len(self.lines),
            "urgency_codes": {code: label for label, code in urgency_code.items()},
            "columns": ["sku_id", "product", "category", "quantity", "line_cost", "on_hand", "sells_per_day",
                        "days_of_stock_left", "lead_time_days", "case_or_multiple", "urgency"],
            "lines": [[l.sku_id, l.product_name, l.category, l.quantity, l.line_cost, l.on_hand, l.daily_demand,
                       l.days_of_stock, l.lead_time_days, l.order_multiple, urgency_code[l.urgency]]
                      for l in self.lines],
            "left_out_for_budget": [[l.sku_id, l.product_name, l.quantity, l.line_cost, urgency_code[l.urgency]]
                                    for l in self.left_out],
            "cut_to_fit_budget": self.cut_to_fit,
            "safety_stock_rule": "1.65 x day-to-day swing in sales x square root of lead time (about 95% in stock)",
            "notes": self.notes,
        }


def _matches(target: str, row: dict) -> bool:
    t = target.strip().lower()
    return (
        t == row["sku_id"].lower()
        or t == row["category"].lower()
        or t in row["vendor"].lower()
        or t in row["product_name"].lower()
    )


def plan_order(
    con: duckdb.DuckDBPyConnection,
    *,
    vendor: str | None = None,
    budget: float | None = None,
    days_to_cover: int = 7,
    demand_changes: list[dict] | tuple = (),
    exclude: list[str] | tuple = (),
) -> OrderPlan:
    """Builds the order. demand_changes is a list of {"target": ..., "percent": ...}; a target (and anything in
    exclude) can be a SKU id, a category, part of a vendor name, or part of a product name."""
    if not 1 <= days_to_cover <= 60:
        raise PlanError("days_to_cover must be between 1 and 60.")
    if budget is not None and budget <= 0:
        raise PlanError("budget must be more than $0.")
    for change in demand_changes:
        if not -90 <= change["percent"] <= 300:
            raise PlanError(f"A demand change of {change['percent']}% is out of range (-90% to +300%).")

    cursor = con.execute(PRODUCT_STATS_SQL)
    columns = [d[0] for d in cursor.description]
    products = [dict(zip(columns, row)) for row in cursor.fetchall()]

    plan = OrderPlan(as_of=as_of(con).isoformat(), vendor=None, budget=budget, days_to_cover=days_to_cover)

    if vendor:
        vendors = sorted({p["vendor"] for p in products})
        hits = [v for v in vendors if vendor.strip().lower() in v.lower()]
        if len(hits) != 1:
            problem = "matches more than one vendor" if hits else "doesn't match a vendor"
            raise PlanError(f"'{vendor}' {problem}. The vendors are: {', '.join(vendors)}.")
        plan.vendor = hits[0]
        products = [p for p in products if p["vendor"] == plan.vendor]

    for target in exclude:
        if not any(_matches(target, p) for p in products):
            plan.notes.append(f"Nothing in this order matched '{target}', so nothing was excluded for it.")
    products = [p for p in products if not any(_matches(t, p) for t in exclude)]

    for change in demand_changes:
        count = sum(_matches(change["target"], p) for p in products)
        if count == 0:
            plan.notes.append(f"Demand change '{change['target']}' matched no products, so it wasn't applied.")
        else:
            plan.notes.append(f"Demand change {change['percent']:+d}% applied to {count} products matching "
                              f"'{change['target']}'.")

    needed = []
    for p in products:
        factor = 1.0
        for change in demand_changes:
            if _matches(change["target"], p):
                factor *= 1 + change["percent"] / 100
        line = _order_line(p, days_to_cover, factor)
        if line is not None:
            needed.append((line, p["revenue_90d"]))

    tier = {label: i for i, label in URGENCY_LABELS.items()}
    needed.sort(key=lambda pair: (tier[pair[0].urgency], -pair[1]))

    remaining = budget
    for line, _ in needed:
        if remaining is None or line.line_cost <= remaining + 1e-9:
            plan.lines.append(line)
        else:
            cases = math.floor((remaining + 1e-9) / (line.unit_cost * line.order_multiple))
            if cases >= 1:
                smaller = _resize(line, cases * line.order_multiple)
                plan.lines.append(smaller)
                plan.cut_to_fit.append(line.sku_id)
            else:
                plan.left_out.append(line)
                continue
        if remaining is not None:
            remaining -= plan.lines[-1].line_cost

    if not plan.lines and not plan.left_out:
        plan.notes.append("Nothing needs ordering: every product has enough stock for the delivery time and the "
                          "days to cover.")
    return plan


def _order_line(p: dict, days_to_cover: int, factor: float) -> OrderLine | None:
    daily = p["avg_daily"] * factor
    swing = p["sd_daily"] * factor
    lead = p["lead_time_days"]
    on_hand = p["on_hand_units"]

    needed = daily * (lead + days_to_cover)
    safety = SERVICE_FACTOR * swing * math.sqrt(lead)
    short = needed + safety - on_hand
    if short <= 0:
        return None

    multiple = max(1, p["order_multiple"])
    quantity = math.ceil(short / multiple) * multiple
    days_left = on_hand / daily if daily > 0 else None
    if days_left is not None and days_left < lead:
        urgency = URGENCY_LABELS[0]
    elif days_left is not None and days_left < lead + days_to_cover:
        urgency = URGENCY_LABELS[1]
    else:
        urgency = URGENCY_LABELS[2]

    reason = (
        f"{on_hand} on hand"
        + (f", about {days_left:.1f} days left" if days_left is not None else "")
        + f" at {daily:.1f}/day. Needs {needed:.0f} for {lead} days of delivery time + {days_to_cover} days, "
        f"plus {safety:.0f} safety stock. Rounded up to a multiple of {multiple}."
    )
    return OrderLine(
        sku_id=p["sku_id"], product_name=p["product_name"], category=p["category"], vendor=p["vendor"],
        quantity=quantity, order_multiple=multiple, unit_cost=round(p["unit_cost"], 2),
        line_cost=round(quantity * p["unit_cost"], 2), on_hand=on_hand, daily_demand=round(daily, 2),
        lead_time_days=lead,
        days_of_stock=None if days_left is None else round(days_left, 1), urgency=urgency, reason=reason,
    )


def _resize(line: OrderLine, quantity: int) -> OrderLine:
    resized = OrderLine(**{**asdict(line), "quantity": quantity, "line_cost": round(quantity * line.unit_cost, 2)})
    resized.reason = f"{line.reason} Cut from {line.quantity} to {quantity} to fit the budget."
    return resized
