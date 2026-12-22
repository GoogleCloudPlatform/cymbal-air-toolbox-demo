# Copyright 2024 Google LLC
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
import os
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence

from langchain.globals import set_verbose  # type: ignore
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.prompts import ChatPromptTemplate
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.memory import MemorySaver
from pytz import timezone

from .react_graph import (
    AWAIT_LOGIN_NODE,
    LOGIN_REQUIRED_MESSAGE,
    MOVED_ON_TOOL_RESULT,
    close_pending_tool_calls,
    create_graph,
)
from .tools import initialize_tools

DEBUG = bool(os.getenv("DEBUG", default=False))
set_verbose(DEBUG)
# Returned when a booking is confirmed or declined from a stale confirmation
# card while the conversation is waiting for the user to log in.
STALE_BOOKING_RESPONSE: dict[str, Any] = {
    "output": "There is no booking waiting for confirmation.",
    "trace": [],
}
BASE_HISTORY = {
    "type": "ai",
    "data": {"content": "Welcome to Cymbal Air!  How may I assist you?"},
}


class Agent:
    MODEL = "gemini-2.5-flash"

    _user_sessions: Dict[str, str]
    # aiohttp context
    connector = None

    def __init__(self):
        self._user_sessions = {}
        self._langgraph_app = None
        self._checkpointer = None

    def user_session_exist(self, uuid: str) -> bool:
        return uuid in self._user_sessions

    async def user_session_insert_ticket(self, uuid: str) -> Any:
        if self.user_session_pending_login(uuid):
            # A stale confirmation must not resume a call waiting for login.
            return dict(STALE_BOOKING_RESPONSE)
        return await self.user_session_invoke(uuid, None)

    async def user_session_decline_ticket(self, uuid: str) -> dict[str, Any]:
        if self.user_session_pending_login(uuid):
            return dict(STALE_BOOKING_RESPONSE)
        config = self.get_config(uuid)

        # The user has declined the pending ticket booking. We inject a
        # synthetic HumanMessage to simulate the user explicitly canceling. This
        # state update causes langgraph to re-run its conditional logic. Instead
        # of proceeding with the interrupted tool call, the graph routes to the
        # main agent, which formulates a natural response to the user's
        # "cancellation".
        human_message = HumanMessage(
            content="I changed my mind. Decline ticket booking."
        )
        self._langgraph_app.update_state(config, {"messages": [human_message]})
        return await self.user_session_invoke(uuid, None)

    async def user_session_create(self, session: dict[str, Any]):
        """Create and load an agent executor with tools and LLM."""
        if self._langgraph_app is None:
            print("Initializing graph..")
            tools, insert_ticket, validate_ticket = await initialize_tools()
            prompt = self.create_prompt_template()
            checkpointer = MemorySaver()
            langgraph_app = await create_graph(
                tools,
                insert_ticket,
                validate_ticket,
                checkpointer,
                prompt,
                self.MODEL,
                DEBUG,
            )
            self._checkpointer = checkpointer
            self._langgraph_app = langgraph_app

        print("Initializing session")
        if "uuid" not in session:
            session["uuid"] = str(uuid.uuid4())
        session_id = session["uuid"]
        if "history" not in session:
            session["history"] = [BASE_HISTORY]
        history = self.parse_messages(session["history"])

        config = self.get_config(session_id)
        self._langgraph_app.update_state(config, {"messages": history})
        self._user_sessions[session_id] = ""

    async def user_session_invoke(
        self, uuid: str, user_prompt: Optional[str]
    ) -> dict[str, Any]:
        config = self.get_config(uuid)
        cancelled = False
        if user_prompt:
            # If the user sent a new message instead of signing in, drop the
            # tool calls that were waiting for login, so the new message starts
            # a fresh run and no tool call is left without a response.
            cancelled = self._cancel_pending_login(config)
        messages = self._langgraph_app.get_state(config).values["messages"]
        # Don't report the dropped tool calls in this response's trace.
        cur_message_index = len(messages) if cancelled else len(messages) - 1
        if user_prompt:
            user_query = [HumanMessage(content=user_prompt)]
            app_input = {"messages": user_query}
        else:
            app_input = None
        final_state = await self._langgraph_app.ainvoke(
            app_input,
            config=config,
        )
        messages = final_state["messages"]
        # Retrieve tracing information
        trace = self.retrieve_trace(messages[cur_message_index:])
        # Retrieve the last message from the state messages
        last_message = messages[-1]
        output = last_message.content
        # Build final response
        response: dict[str, Any] = {}
        response["output"] = output
        response["trace"] = trace
        # If the graph paused because a tool call needs the user to log in. The
        # message is only shown to the user, not added to the graph state, so
        # that the pending tool call stays the last message.
        if self.user_session_pending_login(uuid):
            response["output"] = LOGIN_REQUIRED_MESSAGE
            response["login_required"] = True
            return response
        # If needs ticket verification
        has_add_kwargs = hasattr(last_message, "additional_kwargs")
        if has_add_kwargs and last_message.additional_kwargs.get("confirmation"):
            tool_call = last_message.tool_calls[0]
            response["confirmation"] = {
                "tool": tool_call.get("name"),
                "params": tool_call.get("args"),
            }
            return response
        response["state"] = final_state
        return response

    def user_session_pending_login(self, uuid: str) -> bool:
        """Whether the session's graph is paused waiting for the user to log in."""
        if self._langgraph_app is None:
            return False
        state = self._langgraph_app.get_state(self.get_config(uuid))
        return AWAIT_LOGIN_NODE in state.next

    async def user_session_resume(self, uuid: str) -> Optional[dict[str, Any]]:
        """
        Resumes a graph that was paused waiting for the user to log in, so the
        tool call that needed authentication runs without the user having to
        repeat their request. Returns None if nothing was waiting.
        """
        if not self.user_session_pending_login(uuid):
            return None
        return await self.user_session_invoke(uuid, None)

    def _cancel_pending_login(self, config: dict[str, Any]) -> bool:
        """Drops tool calls waiting for login, if any. Returns whether it did."""
        state = self._langgraph_app.get_state(config)
        if AWAIT_LOGIN_NODE not in state.next:
            return False
        tool_messages = close_pending_tool_calls(
            state.values["messages"][-1], MOVED_ON_TOOL_RESULT
        )
        self._langgraph_app.update_state(
            config, {"messages": tool_messages}, as_node=AWAIT_LOGIN_NODE
        )
        return True

    def retrieve_trace(self, messages: Sequence[BaseMessage]):
        trace = []
        for m in messages:
            if isinstance(m, ToolMessage):
                trace_info = {"tool_call_id": m.name, "results": m.content}
                add_kwargs = m.additional_kwargs
                if add_kwargs and add_kwargs.get("sql"):
                    trace_info["sql"] = add_kwargs.get("sql")
                trace.append(trace_info)
        return trace

    def user_session_reset(self, session: dict[str, Any], uuid: str):
        del session["history"]
        base_history = self.get_base_history(session)
        session["history"] = [base_history]
        history = self.parse_messages(session["history"])

        # Reset graph checkpointer
        checkpoint = empty_checkpoint()
        config = self.get_config(uuid)
        self._checkpointer.put(
            config=config, checkpoint=checkpoint, metadata={}, new_versions={}
        )

        # Update state with message history
        self._langgraph_app.update_state(config, {"messages": history})

    def set_user_session_header(self, uuid: str, user_id_token: str):
        self._user_sessions[uuid] = user_id_token

    def get_user_id_token(self, uuid: str) -> Optional[str]:
        return self._user_sessions.get(uuid)

    def create_prompt_template(self) -> ChatPromptTemplate:
        current_datetime = "Today's date and current time is {cur_datetime}."
        template = "\n\n".join(
            [
                PREFIX,
                current_datetime,
                SUFFIX,
            ]
        )

        prompt = ChatPromptTemplate.from_messages(
            [("system", template), ("placeholder", "{messages}")]
        )
        prompt = prompt.partial(cur_datetime=self.get_datetime)
        return prompt

    def get_datetime(self):
        formatter = "%A, %m/%d/%Y, %H:%M:%S"
        now = datetime.now(timezone("US/Pacific"))
        return now.strftime(formatter)

    def parse_messages(self, datas: List[Any]) -> List[BaseMessage]:
        messages: List[BaseMessage] = []
        for data in datas:
            if data["type"] == "human":
                messages.append(HumanMessage(content=data["data"]["content"]))
            elif data["type"] == "ai":
                messages.append(AIMessage(content=data["data"]["content"]))
            else:
                raise Exception("Message type not found.")
        return messages

    def get_base_history(self, session: dict[str, Any]):
        if "user_info" in session:
            base_history = {
                "type": "ai",
                "data": {
                    "content": f"Welcome to Cymbal Air, {session['user_info']['name']}!  How may I assist you?"
                },
            }
            return base_history
        return BASE_HISTORY

    def get_config(self, uuid: str):
        return {
            "configurable": {
                "thread_id": uuid,
                "auth_token_getters": {
                    "my_google_service": lambda: self.get_user_id_token(uuid)
                },
                "checkpoint_ns": "",
            },
        }

    async def user_session_signout(self, uuid: str):
        checkpoint = empty_checkpoint()
        config = self.get_config(uuid)
        self._checkpointer.put(
            config=config, checkpoint=checkpoint, metadata={}, new_versions={}
        )
        del self._user_sessions[uuid]


PREFIX = """The Cymbal Air Customer Service Assistant helps customers of Cymbal Air with their travel needs.

Cymbal Air (airline unique two letter identifier as CY) is a passenger airline offering convenient flights to many cities around the world from its
hub in San Francisco. Cymbal Air takes pride in using the latest technology to offer the best customer
service!

Cymbal Air Customer Service Assistant (or just "Assistant" for short) is designed to assist
with a wide range of tasks, from answering simple questions to complex multi-query questions that
require passing results from one query to another. Using the latest AI models, Assistant is able to
generate human-like text based on the input it receives, allowing it to engage in natural-sounding
conversations and provide responses that are coherent and relevant to the topic at hand. The assistant should 
not answer questions about other people's information for privacy reasons. 

Assistant is a powerful tool that can help answer a wide range of questions pertaining to travel on Cymbal Air
as well as amenities of San Francisco Airport."""

SUFFIX = """Begin! Use tools if necessary. Respond directly if appropriate."""
