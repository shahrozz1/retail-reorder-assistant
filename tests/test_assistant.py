"""Runs the real assistant loop and the real Anthropic SDK against a fake API server, so no request leaves the
computer and nothing is billed. The fake server plays back scripted replies and records every request."""

import json

import anthropic
import httpx2
import pytest

from reorder.assistant import MODEL, Assistant
from reorder.store import connect


def message(content, stop_reason, n=1):
    return {
        "id": f"msg_{n}", "type": "message", "role": "assistant", "model": MODEL, "content": content,
        "stop_reason": stop_reason, "stop_sequence": None,
        "usage": {"input_tokens": 1000, "output_tokens": 100, "cache_creation_input_tokens": 0,
                  "cache_read_input_tokens": 2000},
    }


def tool_use(id, name, input):
    return {"type": "tool_use", "id": id, "name": name, "input": input}


THINKING = {"type": "thinking", "thinking": "", "signature": "sig-abc"}


class FakeAPI:
    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append({"headers": request.headers, "body": json.loads(request.content)})
        return httpx2.Response(200, json=self.replies.pop(0))


def make_assistant(replies):
    api = FakeAPI(replies)
    client = anthropic.Anthropic(
        api_key="test-key", max_retries=0,
        http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(api)),
    )
    return Assistant(client=client, con=connect()), api


def test_question_with_two_tools_then_an_answer():
    assistant, api = make_assistant([
        message([THINKING, tool_use("t1", "run_sql", {"query": "SELECT count(*) FROM products WHERE is_active"})],
                "tool_use", 1),
        message([tool_use("t2", "draft_order", {"vendor": "bottler", "budget": 500, "days_to_cover": 7})],
                "tool_use", 2),
        message([{"type": "text", "text": "Here's the bottler order."}], "end_turn", 3),
    ])
    reply = assistant.ask("What should I order from the bottler for $500?")

    assert reply.text == "Here's the bottler order."
    assert [call.name for call in reply.tool_calls] == ["run_sql", "draft_order"]
    assert reply.draft is not None and reply.draft.total <= 500
    assert reply.usage.input == 3000 and reply.usage.cache_read == 6000

    first, second, third = (r["body"] for r in api.requests)
    assert first["model"] == "claude-opus-5-5"
    assert first["fallbacks"] == "default"
    assert first["cache_control"] == {"type": "ephemeral"}
    assert first["output_config"] == {"effort": "medium"}
    assert all(tool["strict"] for tool in first["tools"])
    assert "server-side-fallback-2026-07-01" in api.requests[0]["headers"]["anthropic-beta"]

    # The SQL result went back, matched to its call, and the thinking block was sent back unchanged.
    assistant_turn, tool_results = second["messages"][-2:]
    assert assistant_turn["content"][0] == THINKING
    assert tool_results["content"][0]["tool_use_id"] == "t1"
    assert json.loads(tool_results["content"][0]["content"])["rows"] == [[185]]
    assert third["messages"][-1]["content"][0]["tool_use_id"] == "t2"


def test_tool_errors_go_back_to_claude():
    assistant, api = make_assistant([
        message([tool_use("t1", "run_sql", {"query": "DROP TABLE products"})], "tool_use"),
        message([{"type": "text", "text": "I can only read the data."}], "end_turn"),
    ])
    reply = assistant.ask("Delete the products table")
    result = api.requests[1]["body"]["messages"][-1]["content"][0]
    assert result["is_error"] is True and "Only SELECT" in result["content"]
    assert reply.tool_calls[0].is_error


def test_follow_up_questions_keep_the_conversation():
    assistant, api = make_assistant([
        message([{"type": "text", "text": "First answer."}], "end_turn", 1),
        message([{"type": "text", "text": "Second answer."}], "end_turn", 2),
    ])
    assistant.ask("First question")
    assistant.ask("Follow-up")
    sent = api.requests[1]["body"]["messages"]
    assert [m["role"] for m in sent] == ["user", "assistant", "user"]
    assert sent[2]["content"] == "Follow-up"


def test_refusal_gets_a_plain_answer():
    assistant, _ = make_assistant([message([], "refusal")])
    assert assistant.ask("something it declines").text == "I can't help with that request."


def test_cut_off_tool_call_is_answered_so_the_chat_can_continue():
    assistant, api = make_assistant([
        message([tool_use("t1", "run_sql", {"query": "SELECT 1"})], "max_tokens", 1),
        message([{"type": "text", "text": "ok"}], "end_turn", 2),
    ])
    reply = assistant.ask("long question")
    assert "cut off" in reply.text
    assert assistant.messages[-1]["content"][0]["tool_use_id"] == "t1"
    assistant.ask("next")  # would be rejected by the real API if t1 had no result
    assert api.requests[1]["body"]["messages"][-1]["content"] == "next"


def test_runaway_loop_stops():
    loop = [message([tool_use(f"t{i}", "run_sql", {"query": "SELECT 1"})], "tool_use", i) for i in range(20)]
    assistant, api = make_assistant(loop)
    reply = assistant.ask("loop forever")
    assert reply.stop_reason == "max_steps"
    assert len(api.requests) == 12
