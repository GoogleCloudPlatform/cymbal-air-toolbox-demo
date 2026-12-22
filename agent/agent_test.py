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

"""Tests for resuming tool calls that wait for the user to log in (#655).

These run the real LangGraph graph, with a scripted model and fake Toolbox
tools, so no Vertex AI or Toolbox server is needed.
"""

import asyncio
import json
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
    """Stands in for a ToolboxTool, recording calls and auth token getters."""

    def __init__(self, name: str, result: str, auth: bool = False):
        self.name = name
        self.result = result
        self.delay = 0.0
        self.calls: list[dict[str, Any]] = []
        self.auth_token = None
        required = {"user_id": ["my_google_service"]} if auth else {}
        # Read by react_graph.__get_tool_to_run.
        self._ToolboxTool__core_tool = SimpleNamespace(
            _required_authz_tokens=[], _required_authn_params=required
        )
        self._getters: dict[str, Any] = {}

    def add_auth_token_getters(self, getters):
        self._getters = getters
        return self

    async def ainvoke(self, args):
        await asyncio.sleep(self.delay)
        getter = self._getters.get("my_google_service")
        self.auth_token = getter() if getter else None
        self.calls.append(args)
        return self.result


def fake_model_reply(prompt_value) -> AIMessage:
    """Scripted model: asks for tools for some prompts, else summarizes."""
    last = prompt_value.to_messages()[-1]
    if isinstance(last, HumanMessage) and last.content == "show my tickets":
        return AIMessage(
            content="", tool_calls=[{"id": "c1", "name": "list_tickets", "args": {}}]
        )
    if isinstance(last, HumanMessage) and last.content == "book CY 888":
        return AIMessage(
            content="",
            tool_calls=[{"id": "c2", "name": "insert_ticket", "args": FLIGHT}],
        )
    if isinstance(last, ToolMessage):
        return AIMessage(content=f"Tool said: {last.content}")
    return AIMessage(content=f"You said: {last.content}")


class FakeChatVertexAI:
    def __init__(self, **_):
        pass

    def bind_tools(self, _tools):
        return RunnableLambda(fake_model_reply)


@pytest.fixture
def tools():
    return SimpleNamespace(
        list_tickets=FakeTool("list_tickets", '[{"flight": "CY 123"}]', auth=True),
        search_airports=FakeTool("search_airports", "[]"),
        insert_ticket=FakeTool("insert_ticket", "null", auth=True),
        validate_ticket=FakeTool("validate_ticket", json.dumps([FLIGHT])),
    )


@pytest.fixture
def agent(tools: SimpleNamespace) -> Iterator[agent_module.Agent]:
    async def initialize_tools():
        return (
            [tools.list_tickets, tools.search_airports, tools.insert_ticket],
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
        yield a


def messages(agent) -> list:
    return agent._langgraph_app.get_state(agent.get_config(agent.session_id)).values[
        "messages"
    ]


def assert_no_dangling_tool_calls(msgs):
    """Every tool call must be followed by its ToolMessage."""
    answered = {m.tool_call_id for m in msgs if isinstance(m, ToolMessage)}
    for m in msgs:
        for call in getattr(m, "tool_calls", None) or []:
            assert call["id"] in answered, f"tool call {call} has no response"


def test_auth_tool_call_pauses_for_login(agent, tools):
    response = asyncio.run(
        agent.user_session_invoke(agent.session_id, "show my tickets")
    )

    assert response["login_required"] is True
    assert response["output"] == react_graph.LOGIN_REQUIRED_MESSAGE
    assert agent.user_session_pending_login(agent.session_id)
    # The tool call is kept, unanswered, as the last message.
    assert messages(agent)[-1].tool_calls[0]["name"] == "list_tickets"
    assert tools.list_tickets.calls == []


def test_resume_after_login_runs_pending_tool_call(agent, tools):
    asyncio.run(agent.user_session_invoke(agent.session_id, "show my tickets"))
    agent.set_user_session_header(agent.session_id, "id-token")

    response = asyncio.run(agent.user_session_resume(agent.session_id))

    assert response["output"] == 'Tool said: [{"flight": "CY 123"}]'
    assert "login_required" not in response
    assert [t["tool_call_id"] for t in response["trace"]] == ["list_tickets"]
    assert tools.list_tickets.calls == [{}]
    assert tools.list_tickets.auth_token == "id-token"
    assert not agent.user_session_pending_login(agent.session_id)
    assert_no_dangling_tool_calls(messages(agent))


def test_resume_after_login_continues_to_booking_confirmation(agent, tools):
    first = asyncio.run(agent.user_session_invoke(agent.session_id, "book CY 888"))
    assert first["login_required"] is True
    agent.set_user_session_header(agent.session_id, "id-token")

    response = asyncio.run(agent.user_session_resume(agent.session_id))

    assert response["confirmation"]["tool"] == "insert_ticket"
    assert response["confirmation"]["params"] == FLIGHT
    assert tools.validate_ticket.calls == [FLIGHT]
    # Booking still waits for the user's explicit confirmation.
    assert tools.insert_ticket.calls == []

    asyncio.run(agent.user_session_insert_ticket(agent.session_id))
    assert tools.insert_ticket.calls == [FLIGHT]
    assert tools.insert_ticket.auth_token == "id-token"


def test_new_message_instead_of_login_drops_pending_tool_call(agent, tools):
    asyncio.run(agent.user_session_invoke(agent.session_id, "show my tickets"))

    response = asyncio.run(agent.user_session_invoke(agent.session_id, "hello"))

    assert response["output"] == "You said: hello"
    assert response["trace"] == []
    assert not agent.user_session_pending_login(agent.session_id)
    assert tools.list_tickets.calls == []
    assert_no_dangling_tool_calls(messages(agent))
    # Logging in later must not run the dropped tool call.
    agent.set_user_session_header(agent.session_id, "id-token")
    assert asyncio.run(agent.user_session_resume(agent.session_id)) is None
    assert tools.list_tickets.calls == []


def test_resume_while_still_logged_out_asks_to_sign_in(agent, tools):
    asyncio.run(agent.user_session_invoke(agent.session_id, "show my tickets"))

    response = asyncio.run(agent.user_session_resume(agent.session_id))

    assert response["output"] == react_graph.SIGN_IN_AND_RETRY_MESSAGE
    assert "login_required" not in response
    assert not agent.user_session_pending_login(agent.session_id)
    assert tools.list_tickets.calls == []
    assert_no_dangling_tool_calls(messages(agent))


def test_resume_without_pending_request_is_a_no_op(agent):
    assert asyncio.run(agent.user_session_resume(agent.session_id)) is None
    asyncio.run(agent.user_session_invoke(agent.session_id, "hello"))
    assert asyncio.run(agent.user_session_resume(agent.session_id)) is None


def test_tools_not_needing_auth_are_unaffected(agent, tools):
    agent_reply = asyncio.run(agent.user_session_invoke(agent.session_id, "hi"))
    assert agent_reply["output"] == "You said: hi"
    assert not agent.user_session_pending_login(agent.session_id)


def test_stale_booking_buttons_do_not_resume_pending_login(agent, tools):
    asyncio.run(agent.user_session_invoke(agent.session_id, "show my tickets"))

    insert = asyncio.run(agent.user_session_insert_ticket(agent.session_id))
    decline = asyncio.run(agent.user_session_decline_ticket(agent.session_id))

    assert insert == agent_module.STALE_BOOKING_RESPONSE
    assert decline == agent_module.STALE_BOOKING_RESPONSE
    assert tools.insert_ticket.calls == []
    # The request is still waiting for login.
    assert agent.user_session_pending_login(agent.session_id)
