"""The two tools the assistant can use, and the code that runs them.

Claude never touches the database directly. It asks for a tool by name with JSON input; ToolBox.run() checks the
request, runs it, and sends back JSON. Every call is logged in ToolBox.trace so the app can show its work and the
evals can grade it.
"""

import json
from dataclasses import dataclass, field

import duckdb

from .planner import OrderPlan, PlanError, plan_order
from .store import QueryError, run_select

TOOLS = [
    {
        "name": "run_sql",
        "description": (
            "Run one read-only DuckDB SELECT query against the store's database and get back up to 50 rows. "
            "Call this whenever the user asks about sales, stock, prices, vendors or products, and to look up exact "
            "product names or SKU ids before drafting an order for specific items. Never guess a number you could "
            "look up. Only SELECT works: the database can't be changed."
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "A single DuckDB SELECT statement."},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "draft_order",
        "description": (
            "Calculate a purchase order from recent sales, stock on hand, delivery lead times and case sizes. Call "
            "this whenever the user wants to know what to order, how much to order, or what fits a budget. The "
            "quantities come from this tool's math, so use them as given; never change them yourself. To reflect a "
            "holiday, promotion or weather, pass demand_changes; to skip items, pass exclude. Each call replaces the "
            "previous draft the user sees."
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "vendor": {
                    "type": "string",
                    "description": "Only order from this vendor. Part of the name works, e.g. 'bottler' or 'snack'. "
                                   "Leave out to order from every vendor.",
                },
                "budget": {
                    "type": "number",
                    "description": "Most the order may cost, in dollars. Leave out for no limit.",
                },
                "days_to_cover": {
                    "type": "integer",
                    "description": "How many days of sales the order should cover after it arrives (1 to 60). "
                                   "Use 7 for 'next week'.",
                },
                "demand_changes": {
                    "type": "array",
                    "description": "Expected changes in sales, e.g. +25% for drinks on a hot holiday weekend.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "target": {
                                "type": "string",
                                "description": "A category, SKU id, or part of a product or vendor name.",
                            },
                            "percent": {
                                "type": "integer",
                                "description": "Change in expected sales, from -90 to 300.",
                            },
                        },
                        "required": ["target", "percent"],
                        "additionalProperties": False,
                    },
                },
                "exclude": {
                    "type": "array",
                    "description": "Things not to order: categories, SKU ids, or parts of product or vendor names.",
                    "items": {"type": "string"},
                },
            },
            "required": ["days_to_cover"],
            "additionalProperties": False,
        },
    },
]


@dataclass
class ToolCall:
    name: str
    input: dict
    output: str
    is_error: bool


@dataclass
class ToolBox:
    con: duckdb.DuckDBPyConnection
    draft: OrderPlan | None = None
    trace: list[ToolCall] = field(default_factory=list)

    def run(self, name: str, tool_input: dict) -> tuple[str, bool]:
        """Runs one tool call. Returns (JSON text for Claude, whether it failed)."""
        try:
            if name == "run_sql":
                result = run_select(self.con, tool_input["query"])
            elif name == "draft_order":
                self.draft = plan_order(
                    self.con,
                    vendor=tool_input.get("vendor"),
                    budget=tool_input.get("budget"),
                    days_to_cover=tool_input["days_to_cover"],
                    demand_changes=tool_input.get("demand_changes", []),
                    exclude=tool_input.get("exclude", []),
                )
                result = self.draft.to_dict()
            else:
                raise QueryError(f"There is no tool called {name}.")
            output, is_error = json.dumps(result), False
        except (QueryError, PlanError) as e:
            output, is_error = f"Error: {e}", True
        except Exception as e:  # a bug in a tool shouldn't crash the chat; Claude sees it and can tell the user
            output, is_error = f"Error: the {name} tool failed ({type(e).__name__}: {e}).", True

        self.trace.append(ToolCall(name, tool_input, output, is_error))
        return output, is_error
