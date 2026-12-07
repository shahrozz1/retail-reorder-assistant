"""Runs the web app headless, with the assistant talking to the fake API server from test_assistant.py."""

from pathlib import Path

from streamlit.testing.v1 import AppTest

from test_assistant import make_assistant, message, tool_use

APP = str(Path(__file__).resolve().parent.parent / "app.py")


def test_asking_for_an_order_shows_the_draft():
    assistant, _ = make_assistant([
        message([tool_use("t1", "draft_order", {"vendor": "snack", "budget": 400, "days_to_cover": 7})], "tool_use", 1),
        message([{"type": "text", "text": "Here's this week's snack order."}], "end_turn", 2),
    ])
    app = AppTest.from_file(APP, default_timeout=30)
    app.session_state["assistant"] = assistant
    app.session_state["history"] = []
    app.run()
    assert "No order yet" in app.info[0].value

    app.chat_input[0].set_value("What should I order from the snack distributor? $400 max.").run()

    assert not app.exception
    assert app.chat_message[1].markdown[0].value == "Here's this week's snack order."
    total = app.metric[0].value
    assert total.startswith("$") and float(total[1:].replace(",", "")) <= 400
    assert app.metric[1].value == str(len(assistant.toolbox.draft.lines))
    assert any("Snack distributor (DSD)" in caption.value for caption in app.caption)


def test_question_limit(monkeypatch):
    monkeypatch.setenv("MAX_QUESTIONS", "1")
    assistant, api = make_assistant([message([{"type": "text", "text": "One."}], "end_turn")])
    app = AppTest.from_file(APP, default_timeout=30)
    app.session_state["assistant"] = assistant
    app.session_state["history"] = []
    app.run()
    app.chat_input[0].set_value("first").run()
    app.chat_input[0].set_value("second").run()
    assert len(api.requests) == 1
    assert "used its 1 questions" in app.warning[0].value
