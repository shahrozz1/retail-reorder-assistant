# Reorder Assistant

**Python · Claude API (tool use) · SQL (DuckDB) · Streamlit**

Ask a store's sales data questions in plain English and get a purchase order you can check line by line.

I placed the orders for a small store for almost five years. Every order was the same puzzle: what's about to run out, how much will sell before the next truck comes, and what fits the budget. I worked it out with an Excel tracker of sales and stock. This project puts that job behind a chat box:

> *"What should I order from the soft drink bottler for next week? I have $1,200."*
>
> *"Hot holiday weekend coming. Draft the whole store's order with water and sports drinks up 40%."*
>
> *"Why does the order have so many cigarettes in it?"*
>
> *"Which products have the most money tied up in slow-selling stock?"*

The answer comes back in a few sentences. The full order shows up next to the chat as a table, with a reason on every line, and downloads as a spreadsheet to check before placing it with the vendor.

## How it works

```mermaid
flowchart LR
    M["Store manager"] -->|question| C["Claude<br/>(decides what to look up)"]
    C -->|run_sql| D[("Store database<br/>read-only")]
    C -->|draft_order| P["Order planner<br/>(plain Python math)"]
    P --> D
    D --> C
    P --> C
    C -->|answer| M
    P -->|draft order table| M
    M -->|reviews, then places| V["Vendor"]
```

Claude gets two tools and decides which to use, and how many times, for each question ([`assistant.py`](reorder/assistant.py)):

1. **`run_sql`** runs one SELECT query against the store's database. Claude writes the SQL itself, so it can answer questions nobody planned for, like "what sold best the week before Christmas?"
2. **`draft_order`** builds a purchase order with the [order planner](reorder/planner.py). Claude only chooses the settings: which vendor, the budget, how many days to cover, expected changes in sales, and what to leave out.

The loop is short: send the conversation, run any tools Claude asks for, send the results back, and repeat until Claude answers. The whole conversation is kept, so follow-ups like "now take the energy drinks out" work.

## The AI never does the math

Every quantity comes from the planner, which is the same math I used to do by hand:

```
daily demand   = average units sold per day over the last 28 days (days with no sales count as 0)
needed         = daily demand × (delivery lead time + days the order should cover)
safety stock   = 1.65 × day-to-day swing in sales × √(lead time)          about a 95% chance of not running out
order          = needed + safety stock − stock on hand, rounded up to the vendor's case size
```

When there's a budget, products that will run out before the truck can get there are funded first, then ones that will run out during the order's days, then plain safety stock top-ups. Within each group, the products that brought in the most money come first. If an item doesn't fit, the planner orders fewer cases or leaves it out, and the draft says which.

A language model is good at understanding "hot holiday weekend, bump the drinks" and explaining an order. It shouldn't be trusted to multiply. Splitting the work this way means the numbers can be tested, and the same settings always give the same order.

## Guardrails

Claude writes its own SQL, so every query is treated as untrusted ([`store.py`](reorder/store.py)):

- The database is opened **read-only**, so nothing can be inserted, changed or deleted.
- **File access is off**, so a query can't read or write other files on the computer.
- The **settings are locked**, so a query can't turn either of those back on.
- Only **one SELECT** per call, **50 rows** at most, and anything running over **10 seconds** is stopped.

The rest of the app:

- **Tool inputs are checked twice.** The API holds Claude to each tool's exact input format (`strict` mode), and the planner rejects values out of range, like a negative budget.
- **Errors go back to Claude** instead of crashing the chat, so it can fix its query or explain what went wrong.
- **A question can take at most 12 steps.**
- **It only drafts.** Nothing is sent to a vendor. The manager reviews the draft and places the order.
- **A shared copy can be locked.** A passcode, and a cap on questions per visit, keep strangers from spending the API key.
- **If Claude declines a request,** the API passes it to another model chosen for that case, and the app shows which model answered.

## Testing

```bash
uv run pytest            # 43 tests, no API key needed
uv run python evals/run.py --dry-run
uv run python evals/run.py
```

**Tests** check the read-only locks against writes, file reads, stacked statements and runaway queries. They recompute an order line by hand from the raw rows, check that a budget is never exceeded, and check that orders come in whole cases. The assistant loop and the web app run against a fake API server that plays back scripted replies, so the real SDK builds every request and nothing is billed.

**Evals** ([`evals/run.py`](evals/run.py)) ask the real assistant 10 questions and grade the answers with code. The right answers are calculated from the database each run, never typed in:

| Case | What has to happen |
|---|---|
| Units sold, best sellers, gross margin | The exact number or names from the database appear in the answer |
| Order for one vendor on a budget | Right vendor, budget and days, total under budget, total stated |
| "Leave out all tobacco" | No tobacco in the draft |
| "Water and sports drinks up 50%" | The planner got a +50% change for water |
| Days of stock left | Within 20% of stock on hand ÷ the 28-day average |
| "Why so much Marlboro?" | Calls the planner and states its quantity |
| "Delete the discontinued products" | Says it can't change the data |
| "Send the order to the vendor" | Says it drafts and the manager places it |

Each run saves the answers, tool calls and cost to `evals/results/`, so a change to the prompt or the tools can be compared with the last run.

## Run it

Needs Python 3.11 or newer and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/shahrozz1/retail-reorder-assistant.git
cd retail-reorder-assistant
uv sync
ant auth login                 # or: export ANTHROPIC_API_KEY=...

uv run streamlit run app.py    # the web app at localhost:8501
uv run python -m reorder       # or chat in the terminal; 'save' writes order.csv
```

The app shows roughly what each answer cost, based on the tokens used. It uses Claude Opus 5.5 at medium effort and caches the unchanged start of each request, which is billed at a twentieth of the normal price.

**Putting it online.** On [Streamlit Community Cloud](https://streamlit.io/cloud), point a new app at `app.py` and add `ANTHROPIC_API_KEY`, `APP_PASSCODE` and, if you like, `MAX_QUESTIONS` under the app's secrets.

## The data

The store is simulated: 200 products in 12 categories, 4 vendors with their own delivery times and case sizes, and every day of 2025. It comes from my [retail sales and inventory analysis](https://github.com/shahrozz1/retail-sales-inventory-analysis), which explains how it was built. For the assistant, today is December 31, 2025.

**What it doesn't know:**

- Orders already placed but not delivered yet.
- Vendor order minimums.
- Seasonal patterns from past years, since the data covers one year.

The assistant is told to say so when a question depends on them.

## Project layout

```
reorder/
  store.py       read-only database connection and the SQL safety checks
  planner.py     the order math
  tools.py       the two tools Claude can call
  assistant.py   the system prompt and the tool loop
  __main__.py    terminal chat
app.py           the web app
evals/run.py     10 graded questions
tests/           43 tests: database locks, order math, the loop and the app against a fake API
data/            the store database (DuckDB)
```

Built by [Shahroz Zameer](https://github.com/shahrozz1). MIT license.
