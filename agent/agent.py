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
import logging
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
    AGENT_NODE,
    BOOKING_CONFIRM_MESSAGE,
    BOOKING_DECLINE_MESSAGE,
    BOOKING_ERROR_MESSAGE,
    CHAT_ERROR_MESSAGE,
    ERROR_KWARG,
    GENERIC_ERROR_MESSAGE,
    create_graph,
)
from .tools import initialize_tools

DEBUG = bool(os.getenv("DEBUG", default=False))
set_verbose(DEBUG)
logger = logging.getLogger(__name__)

# Recorded for the tool calls a failed run left without a response.
FAILED_TOOL_RESULT = "Not executed: the request failed with an error."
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
        # insert_ticket_node adds the user's confirmation to the graph state.
        return await self.user_session_invoke(
            uuid,
            None,
            error_message=BOOKING_ERROR_MESSAGE,
            resume_prompt=BOOKING_CONFIRM_MESSAGE,
        )

    async def user_session_decline_ticket(self, uuid: str) -> dict[str, Any]:
        # The user has declined the pending ticket booking. We inject a
        # synthetic HumanMessage to simulate the user explicitly canceling. This
        # state update causes langgraph to re-run its conditional logic. Instead
        # of proceeding with the interrupted tool call, the graph routes to the
        # main agent, which formulates a natural response to the user's
        # "cancellation".
        return await self.user_session_invoke(
            uuid,
            None,
            error_message=GENERIC_ERROR_MESSAGE,
            resume_prompt=BOOKING_DECLINE_MESSAGE,
            add_resume_prompt=True,
        )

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
        self,
        uuid: str,
        user_prompt: Optional[str],
        error_message: str = CHAT_ERROR_MESSAGE,
        resume_prompt: Optional[str] = None,
        add_resume_prompt: bool = False,
    ) -> dict[str, Any]:
        """
        Runs the graph with the user's prompt, or resumes the interrupted run
        (a pending booking) if there is none.

        Args:
            uuid: The user session id.
            user_prompt: The user's message, which starts a new run.
            error_message: Returned if the run fails.
            resume_prompt: When resuming, the user's message for this request.
            add_resume_prompt: Add `resume_prompt` to the graph state before
                resuming. Otherwise, the graph is expected to add it.

        If the run fails, the response has "error" set and `error_message` as
        its "output". The error and the user's message are recorded in the graph
        state, so the conversation stays consistent with the chat history.
        """
        config = self.get_config(uuid)
        prompt = user_prompt or resume_prompt
        message_count: Optional[int] = None
        try:
            message_count = len(
                self._langgraph_app.get_state(config).values["messages"]
            )
            cur_message_index = message_count - 1
            app_input = None
            if user_prompt:
                app_input = {"messages": [HumanMessage(content=user_prompt)]}
            elif resume_prompt and add_resume_prompt:
                self._langgraph_app.update_state(
                    config, {"messages": [HumanMessage(content=resume_prompt)]}
                )
            final_state = await self._langgraph_app.ainvoke(
                app_input,
                config=config,
            )
        except Exception:
            logger.exception("Error invoking LangGraph")
            return self._error_response(config, prompt, message_count, error_message)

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
        # A node handled an error itself (e.g. insert_ticket failed).
        if getattr(last_message, "additional_kwargs", {}).get(ERROR_KWARG):
            response["error"] = True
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

    def _error_response(
        self,
        config: dict[str, Any],
        user_prompt: Optional[str],
        message_count: Optional[int],
        error_message: str,
    ) -> dict[str, Any]:
        """Records the error of a failed run, and returns the response."""
        # Report the tools that ran before the failure.
        trace = []
        if message_count is None:
            # The graph state couldn't be read, so it can't be updated either.
            logger.error("Not recording the error in the graph state")
        else:
            try:
                messages = self._langgraph_app.get_state(config).values["messages"]
                trace = self.retrieve_trace(messages[message_count:])
                self._record_error(config, user_prompt, message_count, error_message)
            except Exception:
                # Still answer the user; the original error is logged.
                logger.exception("Error recording the error in the graph state")
        return {"output": error_message, "trace": trace, "error": True}

    def _record_error(
        self,
        config: dict[str, Any],
        user_prompt: Optional[str],
        message_count: int,
        error_message: str,
    ):
        """
        Records a failed run in the graph state and ends it, so the next message
        starts a new run from a valid history.

        A run can fail after some of its steps were already checkpointed (e.g.
        the user's message, or a tool call and its result), so only what is
        missing is added.
        """
        messages = self._langgraph_app.get_state(config).values["messages"]
        new_messages = messages[message_count:]
        messages_to_add: list[BaseMessage] = []

        # Respond to the pending tool calls of this run's last AI message.
        last_ai = next(
            (m for m in reversed(new_messages) if isinstance(m, AIMessage)), None
        )
        if last_ai is not None:
            answered = {m.tool_call_id for m in messages if isinstance(m, ToolMessage)}
            messages_to_add += [
                ToolMessage(
                    name=call["name"],
                    content=FAILED_TOOL_RESULT,
                    tool_call_id=call["id"],
                )
                for call in last_ai.tool_calls
                if call["id"] not in answered
            ]

        # Add the user's message, unless it was already checkpointed.
        if user_prompt and not any(
            isinstance(m, HumanMessage) and m.content == user_prompt
            for m in new_messages
        ):
            messages_to_add.append(HumanMessage(content=user_prompt))

        messages_to_add.append(AIMessage(content=error_message))
        # Write as the agent node: its last message has no tool calls, so the
        # run ends instead of staying interrupted (e.g. mid-booking).
        self._langgraph_app.update_state(
            config, {"messages": messages_to_add}, as_node=AGENT_NODE
        )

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
