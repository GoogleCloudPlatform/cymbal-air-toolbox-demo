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

"""Test doubles for running the real LangGraph graph without Vertex AI or
Toolbox: a scripted chat model and Toolbox tools that can be made to fail."""

import json
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, Iterator
from unittest.mock import patch

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableLambda

from . import agent as agent_module
from . import react_graph

FLIGHT = {
    "airline": "CY",
    "flight_number": "888",
    "departure_airport": "SFO",
    "arrival_airport": "JFK",
    "departure_time": "2025-01-01 08:00:00",
    "arrival_time": "2025-01-01 16:30:00",
}


class FakeTool:
    """Stands in for a ToolboxTool. Raises `error` when it is set, and returns
    `result` otherwise."""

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
    """Scripted chat model, which fails on some prompts."""

    def __init__(self) -> None:
        # Set to make the model fail when it sees a tool result.
        self.fail_after_tool = False
        # Set to make the model fail when the user declines a booking.
        self.fail_on_decline = False

    def reply(self, prompt_value) -> AIMessage:
        last = prompt_value.to_messages()[-1]
        content = str(last.content)
        if isinstance(last, HumanMessage):
            if content == "boom":
                raise RuntimeError("Vertex AI unavailable")
            if content == "search airports":
                return AIMessage(
                    content="",
                    tool_calls=[{"id": "s1", "name": "search_airports", "args": {}}],
                )
            if content == "call unknown tool":
                return AIMessage(
                    content="",
                    tool_calls=[{"id": "u1", "name": "no_such_tool", "args": {}}],
                )
            if content == "book CY 888":
                return AIMessage(
                    content="",
                    tool_calls=[{"id": "b1", "name": "insert_ticket", "args": FLIGHT}],
                )
            if content.startswith("I changed my mind") and self.fail_on_decline:
                raise RuntimeError("rate limited")
        if isinstance(last, ToolMessage):
            if self.fail_after_tool:
                raise RuntimeError("rate limited")
            return AIMessage(content=f"Tool said: {content}")
        return AIMessage(content=f"You said: {content}")


def fake_tools() -> SimpleNamespace:
    return SimpleNamespace(
        search_airports=FakeTool("search_airports", '[{"iata": "SFO"}]'),
        insert_ticket=FakeTool("insert_ticket", "null", auth=True),
        validate_ticket=FakeTool("validate_ticket", json.dumps([FLIGHT])),
    )


@contextmanager
def fake_graph(model: FakeModel, tools: SimpleNamespace) -> Iterator[None]:
    """Makes Agent build its graph with `model` and `tools`."""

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
        yield
