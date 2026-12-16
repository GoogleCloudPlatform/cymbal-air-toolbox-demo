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

"""Tests for recording errors in the graph state (#656).

These run the real LangGraph graph, with a scripted model and fake Toolbox
tools that can be made to fail, so no Vertex AI or Toolbox server is needed.
"""

import asyncio
import json
import logging
from types import SimpleNamespace
from typing import Any, Iterator
from unittest.mock import patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableLambda

from agent import agent as agent_module
from agent import react_graph

FLIGHT = {
    "airline": "CY",
    "flight_number": "888",
    "departure_airport": "SFO",
    "arrival_airport": "JFK",
    "departure_time": "2025-01-01 08:00:00",
    "arrival_time": "2025-01-01 16:30:00",
}


class FakeTool:
    """Stands in for a ToolboxTool. Raises `error` when set."""

    def __init__(self, name: str, result: str, auth: bool = False) -> None:
        self.name = name
        self.result = result
        self.error: Exception | None = None
        self.calls: list[dict[str, Any]] = []
        required = {"user_id": ["my_google_service"]} if auth else {}
        # Read by react_graph.__get_tool_to_run.
        self._ToolboxTool__core_tool = SimpleNamespace(
            _required_authz_tokens=[], _required_authn_params=required
        )

    def add_auth_token_getters(self, _getters):
        return self

    async def ainvoke(self, args):
        self.calls.append(args)
        if self.error:
            raise self.error
        return self.result


class FakeModel:
    """Scripted chat model. Fails on prompts that ask it to."""

    def __init__(self) -> None:
        # Set to make the model fail when it sees a tool result.
        self.fail_after_tool = False

    def reply(self, prompt_value) -> AIMessage:
        last = prompt_value.to_messages()[-1]
        if isinstance(last, HumanMessage):
            if last.content == "boom":
                raise RuntimeError("Vertex AI unavailable")
            if last.content == "search airports":
                return AIMessage(
                    content="",
                    tool_calls=[{"id": "s1", "name": "search_airports", "args": {}}],
                )
            if last.content == "book CY 888":
                return AIMessage(
                    content="",
                    tool_calls=[{"id": "b1", "name": "insert_ticket", "args": FLIGHT}],
                )
            if last.content.startswith("I changed my mind"):
                raise RuntimeError("rate limited")
        if isinstance(last, ToolMessage):
            if self.fail_after_tool:
                raise RuntimeError("rate limited")
            return AIMessage(content=f"Tool said: {last.content}")
        return AIMessage(content=f"You said: {last.content}")


@pytest.fixture
def model() -> FakeModel:
    return FakeModel()


@pytest.fixture
def tools() -> SimpleNamespace:
    return SimpleNamespace(
        search_airports=FakeTool("search_airports", '[{"iata": "SFO"}]'),
        insert_ticket=FakeTool("insert_ticket", "null", auth=True),
        validate_ticket=FakeTool("validate_ticket", json.dumps([FLIGHT])),
    )


@pytest.fixture
def agent(model: FakeModel, tools: SimpleNamespace) -> Iterator[agent_module.Agent]:
    class FakeChatVertexAI:
        def __init__(self, **_: Any) -> None:
            pass

        def bind_tools(self, _tools):
            return RunnableLambda(model.reply)

    async def initialize_tools():
        return (
            [tools.search_airports, tools.insert_ticket],
            tools.insert_ticket,
            tools.validate_ticket,
        )

    with (
        patch.object(agent_module, "initialize_tools", initialize_tools),
        patch.object(react_graph, "ChatVertexAI", FakeChatVertexAI),
    ):
        a = agent_module.Agent()
        session: dict[str, Any] = {}
        asyncio.run(a.user_session_create(session))
        a.session_id = session["uuid"]  # type: ignore[attr-defined]
        # Signed in, so that insert_ticket can be routed to booking.
        a.set_user_session_header(session["uuid"], "id-token")
        yield a


def state(agent):
    return agent._langgraph_app.get_state(agent.get_config(agent.session_id))


def invoke(agent, prompt):
    return asyncio.run(agent.user_session_invoke(agent.session_id, prompt))


def assert_finished(agent):
    """The run ended, so the next message starts a new run."""
    assert state(agent).next == ()


def assert_consistent(agent):
    """The run ended, and every tool call has a response."""
    assert_finished(agent)
    msgs = state(agent).values["messages"]
    answered = {m.tool_call_id for m in msgs if isinstance(m, ToolMessage)}
    for m in msgs:
        for call in getattr(m, "tool_calls", None) or []:
            assert call["id"] in answered, f"tool call {call} has no response"


def contents(agent, message_type) -> list:
    return [
        m.content for m in state(agent).values["messages"] if type(m) is message_type
    ]


def test_model_error_is_recorded_once(agent):
    response = invoke(agent, "boom")

    assert response["output"] == agent_module.CHAT_ERROR_MESSAGE
    assert contents(agent, HumanMessage).count("boom") == 1
    assert contents(agent, AIMessage)[-1] == agent_module.CHAT_ERROR_MESSAGE
    assert_consistent(agent)


def test_error_after_tool_call_keeps_history_valid(agent, model, tools):
    model.fail_after_tool = True

    response = invoke(agent, "search airports")

    assert response["output"] == agent_module.CHAT_ERROR_MESSAGE
    assert tools.search_airports.calls == [{}]
    # The user's message was already checkpointed; it must not be duplicated.
    assert contents(agent, HumanMessage).count("search airports") == 1
    assert_consistent(agent)

    # The next turn starts from a valid history.
    model.fail_after_tool = False
    assert invoke(agent, "hi")["output"] == "You said: hi"
    assert_consistent(agent)


def test_insert_ticket_error_finishes_the_run(agent, tools):
    tools.insert_ticket.error = RuntimeError("Toolbox unavailable")
    assert "confirmation" in invoke(agent, "book CY 888")

    response = asyncio.run(agent.user_session_insert_ticket(agent.session_id))

    assert response["output"] == react_graph.BOOKING_ERROR_MESSAGE
    assert contents(agent, HumanMessage)[-1] == "Looks good to me. Book it!"
    assert contents(agent, AIMessage)[-1] == react_graph.BOOKING_ERROR_MESSAGE
    assert_finished(agent)
    # The next message starts a new run rather than resuming the booking.
    assert invoke(agent, "hi")["output"] == "You said: hi"
    assert tools.insert_ticket.calls == [FLIGHT]


def test_booking_validation_error_closes_pending_booking(agent, tools):
    tools.validate_ticket.error = RuntimeError("Toolbox unavailable")

    response = invoke(agent, "book CY 888")

    assert response["output"] == agent_module.CHAT_ERROR_MESSAGE
    assert "confirmation" not in response
    assert_consistent(agent)
    assert invoke(agent, "hi")["output"] == "You said: hi"


def test_decline_error_is_recorded_once(agent):
    assert "confirmation" in invoke(agent, "book CY 888")

    response = asyncio.run(agent.user_session_decline_ticket(agent.session_id))

    assert response["output"] == agent_module.GENERIC_ERROR_MESSAGE
    decline = "I changed my mind. Decline ticket booking."
    assert contents(agent, HumanMessage).count(decline) == 1
    assert contents(agent, AIMessage)[-1] == agent_module.GENERIC_ERROR_MESSAGE
    assert_finished(agent)


def test_error_is_logged_with_traceback(agent, caplog):
    with caplog.at_level(logging.ERROR):
        invoke(agent, "boom")

    record = next(r for r in caplog.records if r.levelno == logging.ERROR)
    assert record.exc_info is not None
    assert "Vertex AI unavailable" in caplog.text
