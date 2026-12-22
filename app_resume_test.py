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

"""HTTP tests for resuming a request after the user logs in (#655)."""

import json
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import app as app_module
from agent import agent as agent_module
from agent import react_graph
from agent.agent_test import FLIGHT, FakeChatVertexAI, FakeTool


class StubAgent:
    """Minimal Agent double: pauses `show my tickets` until login."""

    def __init__(self) -> None:
        self.tokens: dict[str, str] = {}
        self.pending: set[str] = set()
        self.resume_calls = 0

    def user_session_exist(self, uuid: str) -> bool:
        return True

    async def user_session_create(self, session: dict[str, Any]):
        session.setdefault("uuid", "session-1")
        session.setdefault("history", [{"type": "ai", "data": {"content": "Hi"}}])

    def get_user_id_token(self, uuid: str) -> Optional[str]:
        return self.tokens.get(uuid)

    def set_user_session_header(self, uuid: str, token: str):
        self.tokens[uuid] = token

    def user_session_pending_login(self, uuid: str) -> bool:
        return uuid in self.pending

    async def user_session_invoke(self, uuid: str, prompt: Optional[str]):
        if prompt == "show my tickets" and uuid not in self.tokens:
            self.pending.add(uuid)
            return {"output": "Please sign in.", "trace": [], "login_required": True}
        return {"output": f"echo {prompt}", "trace": []}

    async def user_session_resume(self, uuid: str):
        self.resume_calls += 1
        if uuid not in self.pending:
            return None
        self.pending.discard(uuid)
        return {"output": "Your tickets: CY 123", "trace": []}


@pytest.fixture
def client():
    with patch.object(app_module, "Agent", StubAgent):
        app = app_module.init_app(client_id="client-id", middleware_secret="secret")
    # The ID token is verified on login and on every page load.
    user_info = {"name": "Ada", "user_img": "x"}
    with patch.object(app_module, "get_user_info", return_value=user_info):
        with TestClient(app) as c:
            c.get("/")
            yield c


def login(client):
    return client.post(
        "/login/google",
        data={"credential": "id-token"},
        headers={"Referer": "http://testserver/"},
        follow_redirects=False,
    )


def test_chat_returns_login_required(client):
    body = client.post("/chat", json={"prompt": "show my tickets"}).json()
    assert body["type"] == "login_required"
    assert "Please sign in." in body["content"]


def test_login_with_pending_request_resumes_it_once(client):
    client.post("/chat", json={"prompt": "show my tickets"})

    assert login(client).status_code == 307
    page = client.get("/").text
    assert 'data-resume-pending="true"' in page
    assert "Thanks for signing in, Ada!" in page

    body = client.post("/resume").json()
    assert body == {
        "type": "message",
        "content": "<p>Your tickets: CY 123</p>",
        "trace": [],
    }
    assert 'data-resume-pending="false"' in client.get("/").text
    # Reloading or calling /resume again must not resume a second time.
    assert client.post("/resume").json() == {"type": "none"}
    assert client.app.state.agent.resume_calls == 1


def test_resume_while_logged_out_does_nothing(client):
    client.post("/chat", json={"prompt": "show my tickets"})

    assert 'data-resume-pending="false"' in client.get("/").text
    assert client.post("/resume").json() == {"type": "none"}
    assert client.app.state.agent.resume_calls == 0


def test_resume_without_session_is_rejected():
    with patch.object(app_module, "Agent", StubAgent):
        app = app_module.init_app(client_id="client-id", middleware_secret="secret")
    with TestClient(app) as c:
        assert c.post("/resume").status_code == 400


def test_login_without_pending_request_does_not_resume(client):
    login(client)
    page = client.get("/").text
    assert 'data-resume-pending="false"' in page
    assert "Welcome to Cymbal Air, Ada!" in page
    assert client.post("/resume").json() == {"type": "none"}
    assert client.app.state.agent.resume_calls == 0


def test_resume_records_response_in_history(client):
    client.post("/chat", json={"prompt": "show my tickets"})
    login(client)
    client.post("/resume")
    assert "Your tickets: CY 123" in client.get("/").text


# The tests below run the real Agent and graph, with a scripted model and fake
# Toolbox tools (see agent/agent_test.py).


@pytest.fixture
def tools():
    return SimpleNamespace(
        list_tickets=FakeTool("list_tickets", '[{"flight": "CY 123"}]', auth=True),
        insert_ticket=FakeTool("insert_ticket", "null", auth=True),
        validate_ticket=FakeTool("validate_ticket", json.dumps([FLIGHT])),
    )


@pytest.fixture
def real_client(tools):
    async def initialize_tools():
        return (
            [tools.list_tickets, tools.insert_ticket],
            tools.insert_ticket,
            tools.validate_ticket,
        )

    user_info = {"name": "Ada", "user_img": "x"}
    with (
        patch.object(agent_module, "initialize_tools", initialize_tools),
        patch.object(react_graph, "ChatVertexAI", FakeChatVertexAI),
        patch.object(app_module, "get_user_info", return_value=user_info),
    ):
        app = app_module.init_app(client_id="client-id", middleware_secret="secret")
        with TestClient(app) as c:
            c.get("/")
            yield c


def test_real_agent_resumes_after_login(real_client, tools):
    body = real_client.post("/chat", json={"prompt": "show my tickets"}).json()
    assert body["type"] == "login_required"
    assert tools.list_tickets.calls == []

    login(real_client)
    assert 'data-resume-pending="true"' in real_client.get("/").text
    body = real_client.post("/resume").json()

    assert body["type"] == "message"
    assert "CY 123" in body["content"]
    assert tools.list_tickets.calls == [{}]
    assert tools.list_tickets.auth_token == "id-token"
    assert real_client.post("/resume").json() == {"type": "none"}


def test_real_agent_sign_out_after_resume(real_client, tools):
    real_client.post("/chat", json={"prompt": "show my tickets"})
    login(real_client)
    real_client.post("/resume")

    assert real_client.post("/logout/google").status_code == 200
    page = real_client.get("/")
    assert page.status_code == 200
    assert 'data-resume-pending="false"' in page.text
