# Copyright 2023 Google LLC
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

"""HTTP tests that errors are kept in the chat history (#656), and that failed
requests return an HTTP error.

These use the real Agent and graph, with the test doubles in agent.testing_fakes.
"""

from types import SimpleNamespace
from typing import Iterator

import pytest
from fastapi.testclient import TestClient

from agent import Agent, react_graph
from agent.testing_fakes import FakeModel, fake_graph, fake_tools
from app import init_app


@pytest.fixture
def model() -> FakeModel:
    return FakeModel()


@pytest.fixture
def tools() -> SimpleNamespace:
    return fake_tools()


@pytest.fixture
def client(model: FakeModel, tools: SimpleNamespace) -> Iterator[TestClient]:
    with fake_graph(model, tools):
        app = init_app(client_id="test_client_id", middleware_secret="test_secret")
        with TestClient(app) as c:
            c.get("/")
            yield c


def sign_in(client):
    agent = client.app.state.agent
    uuid = next(iter(agent._user_sessions))
    agent.set_user_session_header(uuid, "id-token")


def test_chat_succeeds(client):
    response = client.post("/chat", json={"prompt": "hi"})

    assert response.status_code == 200
    assert response.json()["type"] == "message"
    assert "You said: hi" in response.json()["content"]


def test_chat_error_survives_page_reload(client):
    response = client.post("/chat", json={"prompt": "boom"})

    assert response.status_code == 500
    assert response.json() == {"detail": react_graph.CHAT_ERROR_MESSAGE}
    page = client.get("/").text
    assert "boom" in page
    assert react_graph.CHAT_ERROR_MESSAGE in page


def test_booking_succeeds(client, tools):
    sign_in(client)
    assert client.post("/chat", json={"prompt": "book CY 888"}).json()["type"] == (
        "confirmation"
    )

    response = client.post("/book/flight")

    assert response.status_code == 200
    assert response.text == "Your flight has been successfully booked."


def test_booking_error_survives_page_reload(client, tools):
    sign_in(client)
    tools.insert_ticket.error = RuntimeError("Toolbox unavailable")
    assert client.post("/chat", json={"prompt": "book CY 888"}).json()["type"] == (
        "confirmation"
    )

    response = client.post("/book/flight")

    assert response.status_code == 500
    assert response.json() == {"detail": react_graph.BOOKING_ERROR_MESSAGE}
    page = client.get("/").text
    assert "Looks good to me. Book it!" in page
    assert react_graph.BOOKING_ERROR_MESSAGE in page


def test_booking_error_result_is_not_shown(client, tools):
    # Toolbox returns tool errors as the result instead of raising.
    sign_in(client)
    db_error = "unable to execute query: duplicate key value"
    tools.insert_ticket.result = db_error
    client.post("/chat", json={"prompt": "book CY 888"})

    response = client.post("/book/flight")

    assert response.status_code == 500
    assert response.json() == {"detail": react_graph.BOOKING_ERROR_MESSAGE}
    page = client.get("/").text
    assert react_graph.BOOKING_ERROR_MESSAGE in page
    assert db_error not in page


def test_decline_error_survives_page_reload(client, model):
    sign_in(client)
    model.fail_on_decline = True
    client.post("/chat", json={"prompt": "book CY 888"})

    response = client.post("/book/flight/decline")

    assert response.status_code == 500
    assert response.json() == {"detail": react_graph.GENERIC_ERROR_MESSAGE}
    page = client.get("/").text
    assert "I changed my mind. Decline ticket booking." in page
    assert react_graph.GENERIC_ERROR_MESSAGE in page


def test_chat_after_server_restart(client):
    client.post("/chat", json={"prompt": "first question"})
    # The agent's sessions are lost, but the session cookie isn't.
    client.app.state.agent = Agent()

    response = client.post("/chat", json={"prompt": "hi"})

    assert response.status_code == 200
    assert "You said: hi" in response.json()["content"]
    # The agent session was re-created from the chat history.
    agent = client.app.state.agent
    uuid = next(iter(agent._user_sessions))
    messages = agent._langgraph_app.get_state(agent.get_config(uuid)).values["messages"]
    assert [m.content for m in messages][-4:] == [
        "first question",
        "You said: first question",
        "hi",
        "You said: hi",
    ]
