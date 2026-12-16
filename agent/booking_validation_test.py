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

"""Tests for booking a flight that booking validation can't find (#252).

These run the real LangGraph graph with a scripted model and fake Toolbox
tools, so no Vertex AI or Toolbox server is needed.
"""

import asyncio
import json
import re
from types import SimpleNamespace
from typing import Any, Iterator
from unittest.mock import patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableLambda

from agent import agent as agent_module
from agent import react_graph

FLIGHT = {
    "airline": "WN",
    "flight_number": "2346",
    "departure_airport": "SFO",
    "arrival_airport": "LAX",
    "departure_time": "2025-01-01 09:59:00",
    "arrival_time": "2025-01-01 11:17:00",
}


class FakeTool:
    def __init__(self, name: str, result: str) -> None:
        self.name = name
        self.result = result
        self.calls: list[dict[str, Any]] = []
        # Read by react_graph.__get_tool_to_run.
        self._ToolboxTool__core_tool = SimpleNamespace(
            _required_authz_tokens=[], _required_authn_params={}
        )

    def add_auth_token_getters(self, _getters):
        return self

    async def ainvoke(self, args):
        self.calls.append(args)
        return self.result


def fake_model_reply(prompt_value) -> AIMessage:
    """Books with whatever airline the user named; otherwise echoes."""
    last = prompt_value.to_messages()[-1]
    content = str(last.content)
    if isinstance(last, HumanMessage) and content.startswith("book "):
        airline = content.split()[1]
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "id": "b1",
                    "name": "insert_ticket",
                    "args": {**FLIGHT, "airline": airline},
                }
            ],
        )
    return AIMessage(content=f"You said: {content}")


@pytest.fixture
def tools() -> SimpleNamespace:
    def validate(args: dict) -> str:
        # Like the validate_ticket SQL: only the airline code matches.
        return json.dumps(FLIGHT) if args.get("airline") == "WN" else "null"

    validate_ticket = FakeTool("validate_ticket", "")

    async def ainvoke(args):
        validate_ticket.calls.append(args)
        return validate(args)

    validate_ticket.ainvoke = ainvoke  # type: ignore[method-assign]
    return SimpleNamespace(
        insert_ticket=FakeTool("insert_ticket", "null"),
        validate_ticket=validate_ticket,
    )


@pytest.fixture
def agent(tools: SimpleNamespace) -> Iterator[agent_module.Agent]:
    class FakeChatVertexAI:
        def __init__(self, **_: Any) -> None:
            pass

        def bind_tools(self, _tools):
            return RunnableLambda(fake_model_reply)

    async def initialize_tools():
        return ([tools.insert_ticket], tools.insert_ticket, tools.validate_ticket)

    with (
        patch.object(agent_module, "initialize_tools", initialize_tools),
        patch.object(react_graph, "ChatVertexAI", FakeChatVertexAI),
    ):
        a = agent_module.Agent()
        session: dict[str, Any] = {}
        asyncio.run(a.user_session_create(session))
        a.session_id = session["uuid"]  # type: ignore[attr-defined]
        # Signed in, so that insert_ticket is routed to booking validation.
        a.set_user_session_header(session["uuid"], "id-token")
        yield a


def invoke(agent, prompt):
    return asyncio.run(agent.user_session_invoke(agent.session_id, prompt))


def state(agent):
    return agent._langgraph_app.get_state(agent.get_config(agent.session_id))


def test_airline_name_gets_a_helpful_answer_instead_of_failing(agent, tools):
    response = invoke(agent, "book Southwest 2346")

    assert "confirmation" not in response
    assert response["output"] == (
        react_graph.FLIGHT_NOT_FOUND_MESSAGE.format(
            **{**FLIGHT, "airline": "Southwest"}
        )
        + react_graph.AIRLINE_CODE_HINT
    )
    assert tools.insert_ticket.calls == []
    # The model's tool call gets a response explaining what was wrong.
    tool_message = state(agent).values["messages"][-2]
    assert isinstance(tool_message, ToolMessage)
    assert tool_message.tool_call_id == "b1"
    assert tool_message.content == react_graph.FLIGHT_NOT_FOUND_TOOL_RESULT
    # The run ended, so the next message starts a new one.
    assert state(agent).next == ()
    assert invoke(agent, "hi")["output"] == "You said: hi"


def test_unknown_flight_with_a_code_skips_the_airline_hint(agent, tools):
    response = invoke(agent, "book UA 2346")

    assert response["output"] == react_graph.FLIGHT_NOT_FOUND_MESSAGE.format(
        **{**FLIGHT, "airline": "UA"}
    )
    assert react_graph.AIRLINE_CODE_HINT not in response["output"]


def test_airline_code_still_gets_a_confirmation(agent, tools):
    response = invoke(agent, "book WN 2346")

    assert response["confirmation"]["tool"] == "insert_ticket"
    assert response["confirmation"]["params"] == FLIGHT
    assert tools.insert_ticket.calls == []

    asyncio.run(agent.user_session_insert_ticket(agent.session_id))
    assert tools.insert_ticket.calls == [FLIGHT]


def test_retry_with_the_code_after_a_miss(agent, tools):
    invoke(agent, "book Southwest 2346")

    response = invoke(agent, "book WN 2346")

    assert response["confirmation"]["params"] == FLIGHT


def test_tool_descriptions_ask_for_the_airline_code():
    with open("tools.yaml") as f:
        config = f.read()
    for name in ("insert_ticket", "search_flights_by_number"):
        # The tool's block, up to the next top-level tool.
        block = re.search(rf"^  {name}:\n((?:    .*\n|\n)+)", config, re.M)
        assert block is not None, name
        airline = re.search(
            r"- name: airline\n\s+type: string\n\s+description: (.*)", block.group(1)
        )
        assert airline is not None, name
        assert "2-letter code" in airline.group(1), name
        assert "Not the airline name" in airline.group(1), name
