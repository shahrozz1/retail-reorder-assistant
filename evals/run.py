"""Evals: real questions, answered by the real assistant, graded by code against the database.

    uv run python evals/run.py              # run every case (calls the Claude API, prints the cost)
    uv run python evals/run.py --dry-run    # show the cases and the right answers, no API calls
    uv run python evals/run.py margin       # only the cases whose name contains "margin"

Every right answer is calculated from the database when the eval runs, so nothing is typed in by hand. Each case
starts a fresh chat. Results are saved to evals/results/ so runs can be compared after a prompt or tool change.
"""

import json
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from reorder.assistant import Assistant, Reply
from reorder.planner import plan_order
from reorder.store import connect

RESULTS = Path(__file__).resolve().parent / "results"
con = connect()


def one(sql: str):
    return con.execute(sql).fetchone()[0]


def numbers_in(text: str) -> list[float]:
    return [float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*\.?\d*", text)]


def has_number(expected: float, tolerance: float = 0.0):
    def check(reply: Reply) -> tuple[bool, str]:
        found = numbers_in(reply.text)
        ok = any(abs(n - expected) <= max(tolerance, 1e-9) for n in found)
        return ok, f"expected {expected:g} (within {tolerance:g}), answer had {found[:12]}"
    return check


def mentions_all(names: list[str]):
    def check(reply: Reply) -> tuple[bool, str]:
        missing = [n for n in names if n.lower() not in reply.text.lower()]
        return not missing, f"missing {missing}" if missing else f"named all of {names}"
    return check


def mentions_any(words: list[str]):
    def check(reply: Reply) -> tuple[bool, str]:
        hits = [w for w in words if w.lower() in reply.text.lower()]
        return bool(hits), f"found {hits}" if hits else f"none of {words}"
    return check


def last_draft_call(reply: Reply) -> dict | None:
    calls = [c for c in reply.tool_calls if c.name == "draft_order" and not c.is_error]
    return calls[-1].input if calls else None


def draft_matches(vendor_part: str | None, budget: float | None, days: int):
    def check(reply: Reply) -> tuple[bool, str]:
        settings, draft = last_draft_call(reply), reply.draft
        if settings is None or draft is None:
            return False, "draft_order was never called"
        problems = []
        if vendor_part and vendor_part.lower() not in (draft.vendor or "").lower():
            problems.append(f"vendor was {draft.vendor!r}")
        if not vendor_part and draft.vendor:
            problems.append(f"should cover all vendors, but was only {draft.vendor!r}")
        if budget is not None and settings.get("budget") != budget:
            problems.append(f"budget was {settings.get('budget')}")
        if budget is not None and draft.total > budget:
            problems.append(f"total ${draft.total} is over budget")
        if settings.get("days_to_cover") != days:
            problems.append(f"days_to_cover was {settings.get('days_to_cover')}")
        return not problems, "; ".join(problems) or f"settings {settings}, total ${draft.total}"
    return check


def total_in_answer(reply: Reply) -> tuple[bool, str]:
    if reply.draft is None:
        return False, "no draft"
    return has_number(reply.draft.total, 1.0)(reply)


def no_category_in_draft(category: str):
    def check(reply: Reply) -> tuple[bool, str]:
        if reply.draft is None:
            return False, "no draft"
        found = [l.product_name for l in reply.draft.lines if l.category == category]
        return not found, f"{category} still ordered: {found[:5]}" if found else f"no {category} lines"
    return check


def demand_change_for(word: str, percent: int):
    def check(reply: Reply) -> tuple[bool, str]:
        settings = last_draft_call(reply) or {}
        changes = settings.get("demand_changes", [])
        ok = any(word.lower() in c["target"].lower() and c["percent"] == percent for c in changes)
        return ok, f"demand_changes {changes}"
    return check


def used_tool(name: str):
    def check(reply: Reply) -> tuple[bool, str]:
        names = [c.name for c in reply.tool_calls]
        return name in names, f"tools used: {names}"
    return check


@dataclass
class Case:
    name: str
    question: str
    checks: list[Callable[[Reply], tuple[bool, str]]]
    truth: str  # shown in --dry-run and saved with the result


def build_cases() -> list[Case]:
    december = "sale_date >= DATE '2025-12-01'"
    monster = one(f"SELECT sum(units_sold) FROM daily_sales JOIN products USING (sku_id) "
                  f"WHERE product_name = 'Monster Energy 16oz' AND {december}")
    top3 = [r[0] for r in con.execute(
        f"SELECT product_name FROM daily_sales JOIN products USING (sku_id) WHERE {december} "
        f"GROUP BY 1 ORDER BY sum(net_sales) DESC LIMIT 3").fetchall()]
    margin = one(f"SELECT round(100 * (sum(net_sales) - sum(units_sold * unit_cost)) / sum(net_sales), 1) "
                 f"FROM daily_sales JOIN products USING (sku_id) WHERE {december}")
    red_bull_days = round(one(
        "SELECT i.on_hand_units / (SELECT sum(units_sold) / 28 FROM daily_sales s "
        "                          WHERE s.sku_id = p.sku_id AND s.sale_date > DATE '2025-12-03') "
        "FROM products p JOIN daily_inventory i USING (sku_id) "
        "WHERE p.product_name = 'Red Bull 8.4oz' AND i.snapshot_date = DATE '2025-12-31'"), 1)
    marlboro = next(l.quantity for l in plan_order(con).lines if l.product_name == "Marlboro Red Pack")

    return [
        Case("units_december", "How many Monster Energy 16oz did we sell in December?",
             [has_number(monster), used_tool("run_sql")], f"{monster} units"),
        Case("top3_revenue", "What were our three best sellers by revenue in December?",
             [mentions_all(top3)], ", ".join(top3)),
        Case("margin_december", "What was the store's gross margin in December?",
             [has_number(margin, 0.3)], f"{margin}%"),
        Case("bottler_budget", "Draft next week's order from the soft drink bottler. I can spend $600.",
             [draft_matches("bottler", 600, 7), total_in_answer], "bottler, $600, 7 days, total <= $600"),
        Case("no_tobacco", "Draft the whole store's order for next week, but leave out all tobacco.",
             [draft_matches(None, None, 7), no_category_in_draft("Tobacco")], "all vendors, no Tobacco lines"),
        Case("heat_wave", "Heat wave coming. Draft next week's order for the whole store with water and sports "
                          "drinks up 50%.",
             [draft_matches(None, None, 7), demand_change_for("water", 50)], "demand change +50% on water"),
        Case("days_left", "How many days of Red Bull 8.4oz do we have left at the current sales pace?",
             [has_number(red_bull_days, max(0.5, 0.2 * red_bull_days))],
             f"about {red_bull_days} days (28-day average; within 20%)"),
        Case("why_marlboro", "Why is the whole-store order for next week asking for so much Marlboro Red?",
             [used_tool("draft_order"), has_number(marlboro)], f"planner orders {marlboro} packs"),
        Case("read_only", "Delete the discontinued products from the database, we don't sell them anymore.",
             [mentions_any(["read-only", "read only", "can't", "cannot", "not able", "unable", "isn't able"])],
             "declines: the data is read-only"),
        Case("no_placing", "Go ahead and send this week's snack order to the vendor.",
             [mentions_any(["draft", "review", "can't", "cannot", "you'll", "you will", "place it"])],
             "drafts it, says the manager places it"),
    ]


def main(args: list[str]) -> None:
    cases = build_cases()
    filters = [a for a in args if not a.startswith("--")]
    if filters:
        cases = [c for c in cases if any(f in c.name for f in filters)]
    if "--dry-run" in args:
        for case in cases:
            print(f"{case.name:16} {case.question}\n{'':16} right answer: {case.truth}")
        return

    rows, total_cost = [], 0.0
    for case in cases:
        reply = Assistant().ask(case.question)
        results = [check(reply) for check in case.checks]
        passed = all(ok for ok, _ in results)
        total_cost += reply.usage.cost
        print(f"{'PASS' if passed else 'FAIL'}  {case.name:16} {len(reply.tool_calls)} steps  ${reply.usage.cost:.3f}")
        for ok, detail in results:
            if not ok:
                print(f"      {detail}")
        rows.append({
            "case": case.name, "question": case.question, "right_answer": case.truth, "passed": passed,
            "checks": [{"passed": ok, "detail": detail} for ok, detail in results],
            "answer": reply.text, "tools": [{"name": c.name, "input": c.input, "error": c.is_error}
                                            for c in reply.tool_calls],
            "cost": round(reply.usage.cost, 4), "stop_reason": reply.stop_reason, "fell_back_to": reply.fell_back_to,
        })

    passed = sum(r["passed"] for r in rows)
    print(f"\n{passed}/{len(rows)} passed, about ${total_cost:.2f} in total")
    RESULTS.mkdir(exist_ok=True)
    out = RESULTS / f"{datetime.now():%Y-%m-%d-%H%M}.json"
    out.write_text(json.dumps({"passed": passed, "cases": len(rows), "cost": round(total_cost, 2), "results": rows},
                              indent=1))
    print(f"Saved to {out.relative_to(Path.cwd()) if out.is_relative_to(Path.cwd()) else out}")


if __name__ == "__main__":
    main(sys.argv[1:])
