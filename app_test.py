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

"""HTTP tests that errors are kept in the chat history (#656).

These use the real Agent and graph, with the test doubles in agent.testing_fakes.
"""

from types import SimpleNamespace
from typing import Iterator

import pytest
from fastapi.testclient import TestClient

from agent import react_graph
from agent.testing_fakes import FakeModel, fake_graph, fake_tools
from app import init_app


@pytest.fixture
def tools() -> SimpleNamespace:
    return fake_tools()


@pytest.fixture
def client(tools: SimpleNamespace) -> Iterator[TestClient]:
    with fake_graph(FakeModel(), tools):
        app = init_app(client_id="test_client_id", middleware_secret="test_secret")
        with TestClient(app) as c:
            c.get("/")
            yield c


def test_chat_error_survives_page_reload(client):
    response = client.post("/chat", json={"prompt": "boom"})

    assert response.status_code == 200
    assert response.json()["type"] == "message"
    assert react_graph.CHAT_ERROR_MESSAGE in response.json()["content"]
    page = client.get("/").text
    assert "boom" in page
    assert react_graph.CHAT_ERROR_MESSAGE in page


def test_booking_error_survives_page_reload(client, tools):
    agent = client.app.state.agent
    uuid = next(iter(agent._user_sessions))
    agent.set_user_session_header(uuid, "id-token")  # signed in
    tools.insert_ticket.error = RuntimeError("Toolbox unavailable")
    assert client.post("/chat", json={"prompt": "book CY 888"}).json()["type"] == (
        "confirmation"
    )

    response = client.post("/book/flight")

    assert response.status_code == 200
    assert response.text == react_graph.BOOKING_ERROR_MESSAGE
    page = client.get("/").text
    assert "Looks good to me. Book it!" in page
    assert react_graph.BOOKING_ERROR_MESSAGE in page
