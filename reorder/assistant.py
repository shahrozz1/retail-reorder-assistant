"""The assistant: Claude plus the two tools, in a loop.

One question can take several steps. Claude might look up a product with SQL, draft an order, check something else,
and then answer. The loop below keeps going while Claude asks for tools and stops when it gives its answer:

    send the conversation -> Claude replies
        asks for tools?  run them, add the results to the conversation, send again
        otherwise        that reply is the answer

The whole conversation (including tool calls and results) is kept in self.messages, so follow-up questions like
"now take the energy drinks out" work.
"""

from dataclasses import dataclass, field

import anthropic
import duckdb

from .planner import OrderPlan
from .store import as_of, connect
from .tools import TOOLS, ToolBox, ToolCall

MODEL = "claude-opus-5-5"
EFFORT = "medium"
MAX_STEPS = 12
# Dollars per million tokens for Claude Opus 5.5. Used only to show an estimate of what each answer cost.
PRICES = {"input": 4.00, "output": 20.00, "cache_write": 5.00, "cache_read": 0.20}

SYSTEM_PROMPT = """You help the manager of a small-town store decide what to order and understand their sales. The \
store sells drinks, snacks, candy, tobacco, groceries, dairy, frozen food, health and beauty, household and \
automotive items. Four vendors deliver: {vendors}.

Today is {today}. The database has every day of 2025 up to today.

Tables (DuckDB):
- products(sku_id, product_name, category, vendor, unit_cost, regular_price, shelf_facings, case_pack, \
lead_time_days, is_active, discontinued_date). regular_price is the Jan 1 price; later changes are in price_changes.
- daily_sales(sale_date, sku_id, units_sold, net_sales). Only days with a sale have a row, so fill missing days \
with 0 when you average per day.
- daily_inventory(snapshot_date, sku_id, units_received, on_hand_units). on_hand_units is the count at closing.
- reorder_settings(sku_id, effective_date, reorder_point, max_stock, order_multiple). The row with the latest \
effective_date on or before today is the rule in effect.
- price_changes(sku_id, effective_date, old_price, new_price, reason)
Cost of goods sold = units_sold * unit_cost. Categories: {categories}.

How to work:
- Every number you give must come from a tool result. Use run_sql for questions about the data and draft_order \
for anything about what or how much to order.
- Order quantities come only from draft_order. If the manager wants something different (another budget, a \
holiday bump, leave something out), call draft_order again with those settings instead of editing the numbers.
- The app shows the manager the full order table, so don't list every line. Give the total, how many products, \
the few most urgent ones and why, anything left out for budget, and any assumption you made.
- You draft orders; the manager reviews and places them. Say so if they ask you to send or place an order.
- If the data can't answer a question (for example, orders already placed but not yet delivered), say what's \
missing instead of guessing.
- Write plainly and briefly, for a store manager reading on their phone."""


@dataclass
class Usage:
    input: int = 0
    output: int = 0
    cache_write: int = 0
    cache_read: int = 0

    def add(self, usage) -> None:
        self.input += usage.input_tokens or 0
        self.output += usage.output_tokens or 0
        self.cache_write += getattr(usage, "cache_creation_input_tokens", 0) or 0
        self.cache_read += getattr(usage, "cache_read_input_tokens", 0) or 0

    @property
    def cost(self) -> float:
        return sum(getattr(self, kind) * price for kind, price in PRICES.items()) / 1_000_000


@dataclass
class Reply:
    text: str
    tool_calls: list[ToolCall]
    draft: OrderPlan | None
    usage: Usage
    stop_reason: str
    fell_back_to: str | None = None  # set if a safety check sent the request to another model


@dataclass
class Assistant:
    client: anthropic.Anthropic = field(default_factory=anthropic.Anthropic)
    con: duckdb.DuckDBPyConnection = field(default_factory=connect)
    model: str = MODEL
    effort: str = EFFORT
    messages: list = field(default_factory=list)

    def __post_init__(self):
        self.toolbox = ToolBox(self.con)
        self.system = build_system_prompt(self.con)
        self.total_usage = Usage()

    def ask(self, question: str) -> Reply:
        start = len(self.messages)
        try:
            return self._ask(question)
        except Exception:
            del self.messages[start:]  # a failed request (network, credentials) leaves the conversation as it was
            raise

    def _ask(self, question: str) -> Reply:
        self.messages.append({"role": "user", "content": question})
        first_call = len(self.toolbox.trace)
        usage = Usage()
        fell_back_to = None

        for _ in range(MAX_STEPS):
            response = self.client.beta.messages.create(
                model=self.model,
                max_tokens=16000,
                system=self.system,
                tools=TOOLS,
                messages=self.messages,
                output_config={"effort": self.effort},
                cache_control={"type": "ephemeral"},  # reuse the unchanged start of the conversation at 1/20 the price
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",  # if a safety check declines, the API retries on a model chosen for that case
            )
            usage.add(response.usage)
            self.total_usage.add(response.usage)
            if any(block.type == "fallback" for block in response.content):
                fell_back_to = response.model
            # Keep the whole reply, thinking and tool calls included: the next request must send them back unchanged.
            self.messages.append({"role": "assistant", "content": response.content})

            tool_calls = [block for block in response.content if block.type == "tool_use"]
            if response.stop_reason == "pause_turn":
                continue
            if response.stop_reason != "tool_use" or not tool_calls:
                break
            self._run_tools(tool_calls)
        else:
            return self._reply("I stopped after too many steps without finishing. Try asking a narrower question.",
                               first_call, usage, "max_steps", fell_back_to)

        if response.stop_reason == "refusal":
            text = "I can't help with that request."
        elif response.stop_reason == "max_tokens":
            text = _text(response) + "\n\n(My answer was cut off because it ran too long.)"
        else:
            text = _text(response)
        if tool_calls:  # the reply ended mid-request (cut off); answer the calls so the conversation stays valid
            self._run_tools(tool_calls, skip=True)
        return self._reply(text, first_call, usage, response.stop_reason, fell_back_to)

    def _run_tools(self, tool_calls, skip: bool = False) -> None:
        results = []
        for call in tool_calls:
            if skip:
                output, is_error = "Not run: the reply was cut off.", True
            else:
                output, is_error = self.toolbox.run(call.name, call.input)
            results.append({"type": "tool_result", "tool_use_id": call.id, "content": output, "is_error": is_error})
        # All results go back together in one message.
        self.messages.append({"role": "user", "content": results})

    def _reply(self, text, first_call, usage, stop_reason, fell_back_to) -> Reply:
        return Reply(text=text, tool_calls=self.toolbox.trace[first_call:], draft=self.toolbox.draft, usage=usage,
                     stop_reason=stop_reason, fell_back_to=fell_back_to)


def build_system_prompt(con: duckdb.DuckDBPyConnection) -> str:
    vendors = [row[0] for row in con.execute("SELECT DISTINCT vendor FROM products ORDER BY 1").fetchall()]
    categories = [row[0] for row in con.execute("SELECT DISTINCT category FROM products ORDER BY 1").fetchall()]
    return SYSTEM_PROMPT.format(
        vendors="; ".join(vendors),
        today=as_of(con).strftime("%A, %B %-d, %Y"),
        categories=", ".join(categories),
    )


def _text(response) -> str:
    return "\n".join(block.text for block in response.content if block.type == "text").strip()
