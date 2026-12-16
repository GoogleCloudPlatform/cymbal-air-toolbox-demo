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

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

from app import init_app


class TestAppEndpointsErrorHandling(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = init_app(client_id="test_client_id", middleware_secret="test_secret")
        self.client = TestClient(self.app)

    @patch("agent.agent.initialize_tools", new_callable=AsyncMock)
    @patch("agent.agent.create_graph", new_callable=AsyncMock)
    async def test_chat_endpoint_error_handling(
        self, mock_create_graph, mock_initialize_tools
    ):
        mock_agent = MagicMock()
        mock_agent.user_session_exist.return_value = True
        mock_agent.get_user_id_token.return_value = "dummy_token"

        async def mock_user_session_create(session):
            session["uuid"] = "test_uuid"
            session["history"] = [{"type": "ai", "data": {"content": "Welcome"}}]

        mock_agent.user_session_create = AsyncMock(side_effect=mock_user_session_create)

        mock_agent.user_session_invoke = AsyncMock(
            return_value={
                "output": "Sorry, we couldn't answer your question 😢",
                "trace": [],
            }
        )

        self.app.state.agent = mock_agent

        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)

        chat_response = self.client.post("/chat", json={"prompt": "test question"})
        self.assertEqual(chat_response.status_code, 200)

        data = chat_response.json()
        self.assertEqual(data["type"], "message")
        self.assertIn("Sorry, we couldn't answer your question", data["content"])

    @patch("agent.agent.initialize_tools", new_callable=AsyncMock)
    @patch("agent.agent.create_graph", new_callable=AsyncMock)
    async def test_booking_flight_confirm_error_handling(
        self, mock_create_graph, mock_initialize_tools
    ):
        mock_agent = MagicMock()
        mock_agent.user_session_exist.return_value = True
        mock_agent.get_user_id_token.return_value = "dummy_token"

        async def mock_user_session_create(session):
            session["uuid"] = "test_uuid"
            session["history"] = [{"type": "ai", "data": {"content": "Welcome"}}]

        mock_agent.user_session_create = AsyncMock(side_effect=mock_user_session_create)

        mock_agent.user_session_insert_ticket = AsyncMock(
            return_value={"output": "Sorry, flight booking failed. 😢", "trace": []}
        )

        self.app.state.agent = mock_agent

        self.client.get("/")

        response = self.client.post("/book/flight")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text, "Sorry, flight booking failed. 😢")

    @patch("agent.agent.initialize_tools", new_callable=AsyncMock)
    @patch("agent.agent.create_graph", new_callable=AsyncMock)
    async def test_booking_flight_decline_error_handling(
        self, mock_create_graph, mock_initialize_tools
    ):
        mock_agent = MagicMock()
        mock_agent.user_session_exist.return_value = True
        mock_agent.get_user_id_token.return_value = "dummy_token"

        async def mock_user_session_create(session):
            session["uuid"] = "test_uuid"
            session["history"] = [{"type": "ai", "data": {"content": "Welcome"}}]

        mock_agent.user_session_create = AsyncMock(side_effect=mock_user_session_create)

        mock_agent.user_session_decline_ticket = AsyncMock(
            return_value={"output": "Sorry, something went wrong. 😢", "trace": []}
        )

        self.app.state.agent = mock_agent

        self.client.get("/")

        response = self.client.post("/book/flight/decline")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text, "Sorry, something went wrong. 😢")

    def test_error_message_survives_page_reload(self):
        # #656: the error used to disappear from the chat after a reload.
        mock_agent = MagicMock()
        mock_agent.user_session_exist.return_value = True
        mock_agent.get_user_id_token.return_value = None

        async def mock_user_session_create(session):
            session["uuid"] = "test_uuid"
            session["history"] = [{"type": "ai", "data": {"content": "Welcome"}}]

        mock_agent.user_session_create = AsyncMock(side_effect=mock_user_session_create)
        mock_agent.user_session_invoke = AsyncMock(
            return_value={
                "output": "Sorry, we couldn't answer your question 😢",
                "trace": [],
            }
        )
        self.app.state.agent = mock_agent
        self.client.get("/")

        self.client.post("/chat", json={"prompt": "test question"})
        page = self.client.get("/").text

        self.assertIn("test question", page)
        self.assertIn("Sorry, we couldn't answer your question", page)
