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

These run the real LangGraph graph with the test doubles in testing_fakes.
"""

import asyncio
import logging
from types import SimpleNamespace
from typing import Any, Iterator
from unittest.mock import patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from agent import agent as agent_module
from agent import react_graph
from agent.testing_fakes import FLIGHT, FakeModel, fake_graph, fake_tools


@pytest.fixture
def model() -> FakeModel:
    return FakeModel()


@pytest.fixture
def tools() -> SimpleNamespace:
    return fake_tools()


@pytest.fixture
def agent(model: FakeModel, tools: SimpleNamespace) -> Iterator[agent_module.Agent]:
    with fake_graph(model, tools):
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

    assert response["output"] == react_graph.CHAT_ERROR_MESSAGE
    assert response["error"] is True
    assert contents(agent, HumanMessage).count("boom") == 1
    assert contents(agent, AIMessage)[-1] == react_graph.CHAT_ERROR_MESSAGE
    assert_consistent(agent)


def test_same_failing_prompt_twice_is_recorded_twice(agent):
    invoke(agent, "boom")
    invoke(agent, "boom")

    assert contents(agent, HumanMessage).count("boom") == 2
    assert contents(agent, AIMessage).count(react_graph.CHAT_ERROR_MESSAGE) == 2


def test_error_after_tool_call_keeps_history_valid(agent, model, tools):
    model.fail_after_tool = True

    response = invoke(agent, "search airports")

    assert response["output"] == react_graph.CHAT_ERROR_MESSAGE
    # The tool that ran before the failure is reported.
    assert [t["tool_call_id"] for t in response["trace"]] == ["search_airports"]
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
    assert response["error"] is True
    assert contents(agent, HumanMessage)[-1] == "Looks good to me. Book it!"
    assert contents(agent, AIMessage)[-1] == react_graph.BOOKING_ERROR_MESSAGE
    # The booking confirmation's own tool call is never answered, also on
    # success, so only check that the run ended.
    assert_finished(agent)
    # The next message starts a new run rather than resuming the booking.
    assert invoke(agent, "hi")["output"] == "You said: hi"
    assert tools.insert_ticket.calls == [FLIGHT]


def test_insert_ticket_auth_error_is_a_booking_error(agent, tools):
    assert "confirmation" in invoke(agent, "book CY 888")

    # Preparing the tool with the user's auth token fails, inside the node.
    with patch.object(
        tools.insert_ticket,
        "add_auth_token_getters",
        side_effect=RuntimeError("token refresh failed"),
    ):
        response = asyncio.run(agent.user_session_insert_ticket(agent.session_id))

    assert response["output"] == react_graph.BOOKING_ERROR_MESSAGE
    assert contents(agent, HumanMessage)[-1] == "Looks good to me. Book it!"
    assert_finished(agent)


def test_booking_validation_error_closes_pending_booking(agent, tools):
    tools.validate_ticket.error = RuntimeError("Toolbox unavailable")

    response = invoke(agent, "book CY 888")

    assert response["output"] == react_graph.CHAT_ERROR_MESSAGE
    assert "confirmation" not in response
    pending = [m for m in state(agent).values["messages"] if type(m) is ToolMessage]
    assert [m.content for m in pending] == [agent_module.FAILED_TOOL_RESULT]
    assert_consistent(agent)
    assert invoke(agent, "hi")["output"] == "You said: hi"


def test_decline_error_is_recorded_once(agent, model):
    model.fail_on_decline = True
    assert "confirmation" in invoke(agent, "book CY 888")

    response = asyncio.run(agent.user_session_decline_ticket(agent.session_id))

    assert response["output"] == react_graph.GENERIC_ERROR_MESSAGE
    assert response["error"] is True
    decline = "I changed my mind. Decline ticket booking."
    assert contents(agent, HumanMessage).count(decline) == 1
    assert contents(agent, AIMessage)[-1] == react_graph.GENERIC_ERROR_MESSAGE
    assert_finished(agent)


def test_failure_while_recording_the_error_still_answers(agent, caplog):
    graph = agent._langgraph_app
    with (
        patch.object(graph, "update_state", side_effect=RuntimeError("disk full")),
        caplog.at_level(logging.ERROR),
    ):
        response = invoke(agent, "boom")

    assert response["output"] == react_graph.CHAT_ERROR_MESSAGE
    assert "Vertex AI unavailable" in caplog.text
    assert "disk full" in caplog.text


def test_error_is_logged_with_traceback(agent, caplog):
    with caplog.at_level(logging.ERROR):
        invoke(agent, "boom")

    record = next(r for r in caplog.records if r.levelno == logging.ERROR)
    assert record.exc_info is not None
    assert "Vertex AI unavailable" in caplog.text


def test_booking_succeeds(agent, tools):
    assert "confirmation" in invoke(agent, "book CY 888")

    response = asyncio.run(agent.user_session_insert_ticket(agent.session_id))

    assert response["output"] == "Your flight has been successfully booked."
    assert "error" not in response
    assert tools.insert_ticket.calls == [FLIGHT]
    assert_finished(agent)


def test_insert_ticket_error_result_is_a_booking_error(agent, tools, caplog):
    # Toolbox returns tool errors as the result instead of raising.
    db_error = "unable to execute query: duplicate key value"
    tools.insert_ticket.result = db_error
    assert "confirmation" in invoke(agent, "book CY 888")

    with caplog.at_level(logging.ERROR):
        response = asyncio.run(agent.user_session_insert_ticket(agent.session_id))

    assert response["output"] == react_graph.BOOKING_ERROR_MESSAGE
    assert response["error"] is True
    assert db_error in caplog.text
    assert contents(agent, AIMessage)[-1] == react_graph.BOOKING_ERROR_MESSAGE
    assert db_error not in contents(agent, AIMessage)
    assert_finished(agent)


def test_confirm_error_outside_the_node_records_the_confirmation(agent):
    assert "confirmation" in invoke(agent, "book CY 888")

    # Resuming fails before insert_ticket_node adds the user's confirmation.
    graph = agent._langgraph_app
    with patch.object(graph, "ainvoke", side_effect=RuntimeError("checkpoint lost")):
        response = asyncio.run(agent.user_session_insert_ticket(agent.session_id))

    assert response["output"] == react_graph.BOOKING_ERROR_MESSAGE
    assert contents(agent, HumanMessage)[-1] == react_graph.BOOKING_CONFIRM_MESSAGE
    assert contents(agent, AIMessage)[-1] == react_graph.BOOKING_ERROR_MESSAGE
    assert_finished(agent)


def test_decline_succeeds(agent, tools):
    assert "confirmation" in invoke(agent, "book CY 888")

    response = asyncio.run(agent.user_session_decline_ticket(agent.session_id))

    decline = react_graph.BOOKING_DECLINE_MESSAGE
    assert response["output"] == f"You said: {decline}"
    assert "error" not in response
    assert contents(agent, HumanMessage).count(decline) == 1
    assert tools.insert_ticket.calls == []
    assert_finished(agent)


def test_decline_state_update_error_is_recorded(agent):
    assert "confirmation" in invoke(agent, "book CY 888")

    # Adding the user's decline to the graph state fails once.
    graph = agent._langgraph_app
    update_state = graph.update_state
    failures = [RuntimeError("disk full")]

    def flaky_update_state(*args, **kwargs):
        if failures:
            raise failures.pop()
        return update_state(*args, **kwargs)

    with patch.object(graph, "update_state", side_effect=flaky_update_state):
        response = asyncio.run(agent.user_session_decline_ticket(agent.session_id))

    assert response["output"] == react_graph.GENERIC_ERROR_MESSAGE
    decline = react_graph.BOOKING_DECLINE_MESSAGE
    assert contents(agent, HumanMessage).count(decline) == 1
    assert contents(agent, AIMessage)[-1] == react_graph.GENERIC_ERROR_MESSAGE
    assert_finished(agent)


def test_unreadable_state_still_answers(agent, caplog):
    graph = agent._langgraph_app
    with (
        patch.object(graph, "get_state", side_effect=KeyError("messages")),
        caplog.at_level(logging.ERROR),
    ):
        response = invoke(agent, "hi")

    assert response == {
        "output": react_graph.CHAT_ERROR_MESSAGE,
        "trace": [],
        "error": True,
    }
    assert "KeyError" in caplog.text


def test_unknown_tool_is_answered(agent):
    response = invoke(agent, "call unknown tool")

    assert response["output"] == "Tool said: Error: Tool 'no_such_tool' not found."
    tool_message = next(
        m for m in state(agent).values["messages"] if isinstance(m, ToolMessage)
    )
    assert tool_message.name == "no_such_tool"
    assert_consistent(agent)
