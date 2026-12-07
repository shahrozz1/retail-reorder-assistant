"""The web app. Run it with:  uv run streamlit run app.py

Credentials: locally, `ant auth login` or ANTHROPIC_API_KEY. A deployed copy reads ANTHROPIC_API_KEY from Streamlit
secrets, and can set APP_PASSCODE so strangers can't spend the key, and MAX_QUESTIONS to cap each visit.
"""

import os

import anthropic
import streamlit as st

from reorder.assistant import Assistant


def setting(name: str, default=None):
    try:
        if name in st.secrets:
            return st.secrets[name]
    except Exception:  # no secrets file: running locally
        pass
    return os.environ.get(name, default)


if setting("ANTHROPIC_API_KEY"):
    os.environ["ANTHROPIC_API_KEY"] = setting("ANTHROPIC_API_KEY")
PASSCODE = setting("APP_PASSCODE")
MAX_QUESTIONS = int(setting("MAX_QUESTIONS", 15))
EXAMPLES = [
    "What should I order from the soft drink bottler for next week? I have $1,200.",
    "Hot holiday weekend coming. Draft the whole store's order with water and sports drinks up 40%.",
    "Which products have the most money tied up in slow-selling stock?",
    "Why does the order have so many cigarettes in it?",
]

st.set_page_config(page_title="Reorder Assistant", page_icon=":material/inventory_2:", layout="wide")

if PASSCODE and not st.session_state.get("unlocked"):
    st.title("Reorder Assistant")
    code = st.text_input("Passcode", type="password")
    if code == PASSCODE:
        st.session_state.unlocked = True
        st.rerun()
    elif code:
        st.error("That passcode isn't right.")
    st.stop()

if "assistant" not in st.session_state:
    st.session_state.assistant = Assistant()
    st.session_state.history = []  # (role, text, reply)
assistant: Assistant = st.session_state.assistant
history: list = st.session_state.history


def show_steps(reply) -> None:
    label = f"How I got this: {len(reply.tool_calls)} steps, about ${reply.usage.cost:.3f}"
    if reply.fell_back_to:
        label += f", answered by {reply.fell_back_to}"
    with st.expander(label):
        if not reply.tool_calls:
            st.caption("No data needed for this one.")
        for call in reply.tool_calls:
            if call.name == "run_sql":
                st.code(call.input["query"], language="sql")
            else:
                st.caption("Drafted an order with these settings:")
                st.json(call.input, expanded=False)
            if call.is_error:
                st.caption(f":red[{call.output}]")


def ask(question: str) -> None:
    try:
        reply = assistant.ask(question)
    except anthropic.AuthenticationError:
        st.error("Claude didn't accept the credentials. Run `ant auth login`, or set ANTHROPIC_API_KEY.")
        return
    except anthropic.RateLimitError:
        st.error("Too many requests right now. Wait a minute and try again.")
        return
    except anthropic.APIStatusError as e:
        st.error(f"The Claude API returned an error ({e.status_code}). Try again.")
        return
    except anthropic.APIConnectionError:
        st.error("Couldn't reach the Claude API. Check the internet connection.")
        return
    except TypeError as e:  # the SDK raises this when it finds no credentials at all
        if "authentication" not in str(e):
            raise
        st.error("No Claude credentials found. Run `ant auth login`, or set ANTHROPIC_API_KEY.")
        return
    history.append(("user", question, None))
    history.append(("assistant", reply.text, reply))


with st.sidebar:
    st.header("Reorder Assistant")
    st.write(
        "Ask about a store's sales in plain English, and get a purchase order you can check line by line. "
        "Claude looks up the data with SQL and calls a planning tool for every quantity, so the numbers come "
        "from the math, not from the model."
    )
    st.caption("The store and its 2025 data are simulated. Today, for the assistant, is Dec 31, 2025.")
    asked = sum(1 for role, _, _ in history if role == "user")
    st.caption(f"This visit: {asked} of {MAX_QUESTIONS} questions, about ${assistant.total_usage.cost:.2f}")
    if st.button("Start over"):
        del st.session_state.assistant
        st.rerun()
    st.markdown("[Code on GitHub](https://github.com/shahrozz1/retail-reorder-assistant)")

chat, order = st.columns([3, 2], gap="large")

with chat:
    for role, text, reply in history:
        with st.chat_message(role):
            st.markdown(text)
            if reply is not None:
                show_steps(reply)
    if not history:
        st.write("Try one of these:")
        for example in EXAMPLES:
            if st.button(example, width="stretch"):
                st.session_state.example = example

question = st.chat_input("Ask about sales or what to order") or st.session_state.pop("example", None)
if question:
    if sum(1 for role, _, _ in history if role == "user") >= MAX_QUESTIONS:
        with chat:
            st.warning(f"This visit has used its {MAX_QUESTIONS} questions. Press Start over for a new one.")
    else:
        with chat:
            with st.chat_message("user"):
                st.markdown(question)
            with st.spinner("Looking at the data..."):
                ask(question)
        if history and history[-1][0] == "assistant":
            st.rerun()

with order:
    draft = assistant.toolbox.draft
    st.subheader("Draft order")
    if draft is None:
        st.info("No order yet. Ask for one, like: *What should I order from the snack distributor this week?*")
    else:
        total, count, budget = st.columns(3)
        total.metric("Total", f"${draft.total:,.2f}")
        count.metric("Products", len(draft.lines))
        budget.metric("Budget", f"${draft.budget:,.0f}" if draft.budget else "None")
        st.caption(f"{draft.vendor or 'All vendors'} · covers {draft.days_to_cover} days after delivery · "
                   f"stock as of {draft.as_of}")
        st.dataframe(
            [{"Product": l.product_name, "Qty": l.quantity, "Cost": l.line_cost, "Days left": l.days_of_stock,
              "Why": l.urgency} for l in draft.lines],
            hide_index=True,
            column_config={"Cost": st.column_config.NumberColumn(format="$%.2f")},
        )
        if draft.left_out:
            with st.expander(f"Left out to stay on budget ({len(draft.left_out)})"):
                st.dataframe([{"Product": l.product_name, "Qty needed": l.quantity, "Cost": l.line_cost}
                              for l in draft.left_out], hide_index=True)
        for note in draft.notes:
            st.caption(note)
        st.download_button("Download for review (CSV)", draft.to_csv(), file_name="draft-order.csv",
                           mime="text/csv")
        st.caption("This is a draft. Check it, change what you need, then place the order with the vendor.")
