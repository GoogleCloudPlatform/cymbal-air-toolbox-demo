# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import asyncio
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from .eval_golden import EvalData, ToolCall
from .evaluation import _run_llm_for_eval_langgraph, extract_tool_calls_and_context


def _ai_tool_call(name: str, args: dict, **kwargs: Any) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"id": f"call-{name}", "name": name, "args": args}],
        **kwargs,
    )


def test_extract_tool_calls_and_json_context():
    messages = [
        HumanMessage(content="Where is the airport in San Francisco?"),
        _ai_tool_call("search_airports", {"city": "San Francisco"}),
        ToolMessage(
            content='[{"iata": "SFO"}]',
            name="search_airports",
            tool_call_id="call-search_airports",
        ),
        AIMessage(content="SFO."),
    ]
    tool_calls, contexts = extract_tool_calls_and_context(messages)
    assert tool_calls == [
        ToolCall(name="search_airports", arguments={"city": "San Francisco"})
    ]
    assert contexts == [[{"iata": "SFO"}]]


def test_extract_keeps_non_json_tool_output_as_text():
    messages = [
        _ai_tool_call("list_tickets", {}),
        ToolMessage(content="null", name="list_tickets", tool_call_id="call-x"),
        ToolMessage(
            content="Error: not logged in", name="list_tickets", tool_call_id="y"
        ),
    ]
    _, contexts = extract_tool_calls_and_context(messages)
    assert contexts == [None, "Error: not logged in"]


def test_extract_skips_booking_confirmation_message():
    args = {"airline": "CY", "flight_number": "922"}
    messages = [
        _ai_tool_call("insert_ticket", args),
        # Synthetic message emitted by the booking validation node.
        _ai_tool_call(
            "insert_ticket",
            {**args, "id": 5, "departure_gate": "D20"},
            additional_kwargs={"confirmation": True},
        ),
        HumanMessage(content="Looks good to me. Book it!"),
        AIMessage(content="Your flight has been successfully booked."),
    ]
    tool_calls, contexts = extract_tool_calls_and_context(messages)
    assert tool_calls == [ToolCall(name="insert_ticket", arguments=args)]
    assert contexts == []


class _FakeGraphState:
    def __init__(self, messages):
        self.values = {"messages": messages}


class _FakeGraph:
    def __init__(self, agent: "_FakeAgent"):
        self._agent = agent

    def get_state(self, _config):
        return _FakeGraphState(self._agent.messages)


class _FakeAgent:
    """Mimics agent.Agent with scripted responses."""

    def __init__(self, fail_on: str = ""):
        self.messages: list = []
        self.fail_on = fail_on
        self.resets = 0
        self.confirmed = 0
        self._langgraph_app = _FakeGraph(self)

    def get_config(self, uuid):
        return {"configurable": {"thread_id": uuid}}

    async def user_session_invoke(self, uuid, prompt):
        if prompt == self.fail_on:
            raise RuntimeError("boom")
        if prompt and prompt.startswith("book"):
            return {"output": "Please confirm", "confirmation": {}}
        self.messages = self.messages + [
            HumanMessage(content=prompt),
            _ai_tool_call("search_policies", {"query": prompt}),
            ToolMessage(content='[{"content": "policy"}]', tool_call_id="p"),
            AIMessage(content="answer"),
        ]
        return {"output": "answer", "state": {"messages": self.messages}}

    async def user_session_insert_ticket(self, uuid):
        self.confirmed += 1
        self.messages = self.messages + [
            _ai_tool_call("insert_ticket", {"airline": "CY"}),
            AIMessage(content="Your flight has been successfully booked."),
        ]
        return {"output": "booked", "state": {"messages": self.messages}}

    def user_session_reset(self, session, uuid):
        self.resets += 1
        self.messages = []


def test_run_confirms_booking_and_resets_after_failures():
    agent = _FakeAgent(fail_on="explode")
    goldens = [
        EvalData(query="explode"),
        EvalData(query="bags", reset=False),
        EvalData(query="book CY 922"),
    ]
    results = asyncio.run(_run_llm_for_eval_langgraph(goldens, agent, {}, "sid"))

    # The failing query still resets the session.
    assert results[0].llm_tool_calls == []
    # Only messages produced by the current query are evaluated.
    assert [t.name for t in results[1].llm_tool_calls] == ["search_policies"]
    assert results[1].context == [[{"content": "policy"}]]
    assert "policy" in results[1].instruction
    # The booking is confirmed and the insert_ticket call is recorded once.
    assert agent.confirmed == 1
    assert [t.name for t in results[2].llm_tool_calls] == ["insert_ticket"]
    assert results[2].llm_output == "booked"
    assert agent.resets == 2
