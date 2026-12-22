# Copyright 2024 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import logging
import uuid
from typing import Annotated, Any, Literal, Optional, Sequence, TypedDict

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    ToolCall,
    ToolMessage,
)
from langchain_core.prompts.chat import ChatPromptTemplate
from langchain_core.runnables import RunnableConfig, RunnableLambda
from langchain_google_vertexai import ChatVertexAI
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, StateGraph
from langgraph.graph.message import add_messages
from toolbox_langchain import ToolboxTool

from .tools import (
    get_auth_tools,
    get_confirmation_needing_tools,
    parse_rows,
)

logger = logging.getLogger(__name__)

# Booking validation (validate_ticket) can reject the model's insert_ticket call:
# no flight matches its arguments, or the arguments can't be checked at all. The
# most common cause is an airline name (e.g. "Southwest") instead of its code
# (e.g. "WN"). The model is told why, and gets one more try in the same run.
# If that fails too, the user is told instead.

# Set in the additional_kwargs of the ToolMessage answering a rejected
# insert_ticket call.
BOOKING_REJECTED = "booking_rejected"
AIRLINE_CODE_EXAMPLES = (
    "for example CY for Cymbal Air, UA for United Airlines or WN for Southwest "
    "Airlines"
)
FLIGHT_NOT_FOUND_TOOL_RESULT = "Not booked: no flight matches these details."
VALIDATION_FAILED_TOOL_RESULT = (
    "Not booked: these flight details could not be validated."
)
AIRLINE_NAME_TOOL_RESULT = (
    " `airline` must be the 2-letter airline code ("
    + AIRLINE_CODE_EXAMPLES
    + "), not the airline name. You passed {airline!r}."
)
MATCHING_FIELDS_TOOL_RESULT = (
    " airline, flight_number, departure_airport and departure_time must match "
    "an existing flight, with departure_time as YYYY-MM-DD HH:MM:SS. Correct "
    "the details and try again, or ask the user."
)
# Answers the other tool calls of the model's message, which weren't run.
NOT_EXECUTED_TOOL_RESULT = (
    "Not executed: the flight booking requested in the same turn could not be "
    "validated. Call this tool again if you still need it."
)
NOT_EXECUTED_BOOKING_TOOL_RESULT = (
    "Not executed: another flight booking requested in the same turn could not "
    "be validated. Book one flight at a time."
)
FLIGHT_NOT_FOUND_MESSAGE = "I couldn't find {flight}."
VALIDATION_FAILED_MESSAGE = "I couldn't check the details of {flight}."
CHECK_DETAILS_MESSAGE = (
    " Please check the airline, flight number, departure airport and departure "
    "time, and try again."
)
# Added to the user-facing message when the airline isn't a 2-letter code.
AIRLINE_CODE_HINT = (
    " It may help to give the airline's 2-letter code, " + AIRLINE_CODE_EXAMPLES + "."
)


def is_airline_code(airline: str) -> bool:
    return len(airline) == 2 and airline.isalnum()


def booking_rejected_tool_result(args: dict, found_none: bool) -> str:
    """Tells the model why its insert_ticket call was rejected."""
    result = (
        FLIGHT_NOT_FOUND_TOOL_RESULT if found_none else VALIDATION_FAILED_TOOL_RESULT
    )
    airline = str(args.get("airline") or "")
    if airline and not is_airline_code(airline):
        result += AIRLINE_NAME_TOOL_RESULT.format(airline=airline)
    return result + MATCHING_FIELDS_TOOL_RESULT


def booking_rejected_message(args: dict, found_none: bool) -> str:
    """Tells the user that the flight couldn't be booked."""
    flight = " ".join(
        str(args[key]) for key in ("airline", "flight_number") if args.get(key)
    )
    flight = f"flight {flight}" if flight else "that flight"
    if args.get("departure_airport"):
        flight += f" from {args['departure_airport']}"
    if args.get("departure_time"):
        flight += f" departing {args['departure_time']}"
    template = FLIGHT_NOT_FOUND_MESSAGE if found_none else VALIDATION_FAILED_MESSAGE
    message = template.format(flight=flight) + CHECK_DETAILS_MESSAGE
    airline = str(args.get("airline") or "")
    if airline and not is_airline_code(airline):
        message += AIRLINE_CODE_HINT
    return message


def booking_rejected_earlier_in_run(messages: Sequence[BaseMessage]) -> bool:
    """Whether booking validation already rejected a call since the user spoke."""
    for message in reversed(messages):
        if isinstance(message, HumanMessage):
            return False
        if isinstance(message, ToolMessage) and message.additional_kwargs.get(
            BOOKING_REJECTED
        ):
            return True
    return False


class UserState(TypedDict):
    """
    State with messages for each session/user.
    """

    messages: Annotated[Sequence[BaseMessage], add_messages]


def __is_logged_in(config: RunnableConfig) -> bool:
    """
    Checks if the user is logged in based on the provided config.
    """
    return bool(
        config
        and "configurable" in config
        and "auth_token_getters" in config["configurable"]
        and "my_google_service" in config["configurable"]["auth_token_getters"]
        and config["configurable"]["auth_token_getters"]["my_google_service"]()
    )


def __get_tool_to_run(tool: ToolboxTool, config: RunnableConfig):
    if (
        config
        and "configurable" in config
        and "auth_token_getters" in config["configurable"]
    ):
        auth_token_getters = config["configurable"]["auth_token_getters"]
        if auth_token_getters:

            # The `add_auth_token_getters` method requires that all provided
            # getters are used by the tool. To prevent validation errors,
            # filter the incoming getters to include only those that this
            # specific tool requires.
            core_tool = tool._ToolboxTool__core_tool  # type: ignore
            required_auth_keys = set(core_tool._required_authz_tokens)
            for auth_list in core_tool._required_authn_params.values():
                required_auth_keys.update(auth_list)
            filtered_getters = {
                k: v for k, v in auth_token_getters.items() if k in required_auth_keys
            }
            if filtered_getters:
                return tool.add_auth_token_getters(filtered_getters)
    return tool


async def create_graph(
    tools: list[ToolboxTool],
    insert_ticket: ToolboxTool,
    validate_ticket: ToolboxTool,
    checkpointer: MemorySaver,
    prompt: ChatPromptTemplate,
    model_name: str,
    debug: bool,
):
    """
    Creates a graph that works with a chat model that utilizes tool calling.

    Args:
        tools: A list of ToolboxTools that will bind with the chat model.
        insert_ticket: A ToolboxTool that inserts ticket for the logged in user.
        validate_ticket: A ToolboxTool that validates the given flight data.
        checkpointer: The checkpoint saver object. This is useful for persisting
            the state of the graph (e.g., as chat memory).
        prompt: Initial prompt for the model. This applies to messages before they
            are passed into the LLM.
        model_name: The chat model name.

    Returns:
        A compilled LangChain runnable that can be used for chat interactions.

    The resulting graph looks like this:

    [*] -> Agent
    |
    +-- (No tool calls) -> [*]
    |
    +-- (Tool calls) -> Request Login?
        |
        +-- (No) -> Tools -> Agent
        |
        +-- (Yes, but not logged in) -> [*]
        |
        +-- (Yes, and logged in) -> Needs Confirmation?
            |
            +-- (No) -> Tools -> Agent
            |
            +-- (Yes) -> Booking Validation
                |
                +-- (Valid) -> [user confirms] -> Insert Ticket -> [*]
                |
                +-- (Invalid) -> Agent (once per run, then [*])
    """

    # tool node
    async def tool_node(state: UserState, config: RunnableConfig):
        last_message = state["messages"][-1]
        tool_messages = []

        if not hasattr(last_message, "tool_calls"):
            return {"messages": []}

        for tool_call in last_message.tool_calls:
            tool_name = tool_call["name"]
            # Find the corresponding tool from the provided list
            selected_tool = next((t for t in tools if t.name == tool_name), None)

            if not selected_tool:
                # Handle case where the model hallucinates a tool name
                output = f"Error: Tool '{tool_name}' not found."
            else:
                try:
                    tool_to_run: ToolboxTool = __get_tool_to_run(selected_tool, config)
                    # Manually invoke the tool with its arguments
                    output = await tool_to_run.ainvoke(tool_call["args"])
                except Exception as e:
                    output = f"Error executing tool {tool_name}: {e}"

            # Create a ToolMessage with the result and original tool_call_id
            tool_messages.append(
                ToolMessage(
                    name=tool_to_run.name,
                    content=output,
                    tool_call_id=tool_call["id"],
                )
            )

        return {"messages": tool_messages}

    # model node
    model = ChatVertexAI(max_output_tokens=512, model_name=model_name, temperature=0.0)

    # Bind the tools with the LLM.
    model_with_tools = model.bind_tools(tools)

    # Add the prompt to the model to create a model runnable
    model_runnable = prompt | model_with_tools

    async def acall_model(state: UserState, config: RunnableConfig):
        """
        The node representing async function that calls the model.
        After invoking model, it will return AIMessage back to the user.
        """
        messages = state["messages"]
        res = await model_runnable.ainvoke({"messages": messages}, config)
        return {"messages": [res]}

    def request_login_node(_: UserState):
        """
        If the user needs to log in, this node sends a message to the user.
        """
        return {
            "messages": [
                AIMessage(
                    content="This action requires you to be signed in. Please log in and then try again."
                )
            ]
        }

    def agent_should_continue(
        state: UserState, config: RunnableConfig
    ) -> Literal["booking_validation", "continue", "request_login", "end"]:
        """
        Function to determine which node is called after the agent node.
        """
        messages = state["messages"]
        last_message = messages[-1]

        # First check if the last message has tool calls.
        if not hasattr(last_message, "tool_calls") or len(last_message.tool_calls) == 0:
            return "end"

        # Next, check if any tool requires authentication.
        for tool_call in last_message.tool_calls:
            if tool_call["name"] in get_auth_tools():
                if not __is_logged_in(config):
                    return "request_login"
            if tool_call["name"] in get_confirmation_needing_tools():
                if tool_call["name"] == "insert_ticket":
                    return "booking_validation"

        # If no special conditions are met, proceed to the "tool" node.
        return "continue"

    async def booking_validation_node(state: UserState):
        """
        The node representing async function that validate the ticket.
        After ticket validation, it will return AIMessage with updated ticket args.
        """
        messages = state["messages"]
        last_message = messages[-1]
        tool_calls = getattr(last_message, "tool_calls", None) or []
        # agent_should_continue routes here if any of the calls is insert_ticket.
        tool_call = next(
            (call for call in tool_calls if call.get("name") == "insert_ticket"), None
        )
        args = (tool_call.get("args") if tool_call else None) or {}
        flights: Optional[list[dict[str, Any]]]
        try:
            if tool_call is None:
                raise ValueError("No insert_ticket call to validate.")
            # Run ticket validation and return the correct ticket information.
            # Toolbox returns tool errors as text, which parse_rows can't parse.
            flights = parse_rows(await validate_ticket.ainvoke(args))
        except Exception:
            logger.exception("Booking validation failed")
            flights = None

        if tool_call is not None and flights:
            flight_info = flights[0]

            new_message = AIMessage(
                content="Please confirm if you would like to book the ticket.",
                tool_calls=[
                    ToolCall(
                        id=str(uuid.uuid4()),
                        name=tool_call.get("name"),
                        args=flight_info,
                    )
                ],
                additional_kwargs={"confirmation": True},
            )
            return {"messages": [new_message]}

        # The booking can't proceed. Answer every tool call of the model's
        # message: Gemini needs as many function responses as function calls.
        found_none = flights is not None
        tool_messages: list[BaseMessage] = []
        for call in tool_calls:
            additional_kwargs = {}
            if call is tool_call:
                content = booking_rejected_tool_result(args, found_none)
                additional_kwargs[BOOKING_REJECTED] = True
            elif call.get("name") == "insert_ticket":
                content = NOT_EXECUTED_BOOKING_TOOL_RESULT
            else:
                content = NOT_EXECUTED_TOOL_RESULT
            tool_messages.append(
                ToolMessage(
                    name=call.get("name"),
                    content=content,
                    tool_call_id=call.get("id"),
                    additional_kwargs=additional_kwargs,
                )
            )
        if not booking_rejected_earlier_in_run(messages[:-1]):
            # Back to the model, so it can correct the details (e.g. use the
            # airline code) or explain the problem to the user.
            return {"messages": tool_messages}
        # The model already had another try in this run. Tell the user instead
        # of retrying again.
        ai_message = AIMessage(content=booking_rejected_message(args, found_none))
        return {"messages": tool_messages + [ai_message]}

    def booking_should_continue(
        state: UserState,
    ) -> Literal["continue", "agent", "end"]:
        """
        Function to determine which node is called after booking validation,
        and again after the user declines the booking.
        """
        messages = state["messages"]
        last_message = messages[-1]
        # If last message makes a tool call, then we route to the
        # "insert_ticket" node to proceed with booking.
        if hasattr(last_message, "tool_calls") and len(last_message.tool_calls) > 0:
            return "continue"
        # Booking validation failed again, and the user has been told.
        if isinstance(last_message, AIMessage):
            return "end"
        # Otherwise (booking validation failed, or the user declined), send the
        # response back to the agent.
        return "agent"

    async def insert_ticket_node(state: UserState, config: RunnableConfig):
        """
        Node to update human response.
        """
        messages = state["messages"]
        last_message = messages[-1]
        # Run insert ticket
        if hasattr(last_message, "tool_calls") and len(last_message.tool_calls) > 0:
            tool_call = last_message.tool_calls[0]
            tool_args = tool_call.get("args")
            __insert_ticket = __get_tool_to_run(insert_ticket, config)
            output = await __insert_ticket.ainvoke(tool_args)
            human_message = HumanMessage(content="Looks good to me. Book it!")
            ai_message = AIMessage(
                content=(
                    "Your flight has been successfully booked."
                    if output == "null"
                    else output
                )
            )
            return {"messages": [human_message, ai_message]}

    # Define constant node strings
    AGENT_NODE = "agent"
    TOOL_NODE = "tools"
    BOOKING_VALIDATION_NODE = "booking_validation"
    INSERT_TICKET_NODE = "insert_ticket"
    REQUEST_LOGIN_NODE = "request_login"

    # Define a new graph
    llm_graph = StateGraph(UserState)
    llm_graph.add_node(AGENT_NODE, RunnableLambda(acall_model))
    llm_graph.add_node(TOOL_NODE, tool_node)
    llm_graph.add_node(BOOKING_VALIDATION_NODE, RunnableLambda(booking_validation_node))
    llm_graph.add_node(INSERT_TICKET_NODE, RunnableLambda(insert_ticket_node))
    llm_graph.add_node(REQUEST_LOGIN_NODE, request_login_node)

    # Set agent node as the first node to call
    llm_graph.set_entry_point(AGENT_NODE)

    # Add edges
    llm_graph.add_conditional_edges(
        AGENT_NODE,
        agent_should_continue,
        {
            "continue": TOOL_NODE,
            "booking_validation": BOOKING_VALIDATION_NODE,
            "request_login": REQUEST_LOGIN_NODE,
            "end": END,
        },
    )
    llm_graph.add_edge(TOOL_NODE, AGENT_NODE)
    llm_graph.add_conditional_edges(
        BOOKING_VALIDATION_NODE,
        booking_should_continue,
        {"continue": INSERT_TICKET_NODE, "agent": AGENT_NODE, "end": END},
    )
    llm_graph.add_edge(INSERT_TICKET_NODE, END)
    llm_graph.add_edge(REQUEST_LOGIN_NODE, END)

    # Compile graph into a LangChain Runnable. The run stops before booking, so
    # that the user can confirm or decline. (Stopping after booking validation
    # would also stop when validation fails and the model should retry.)
    langgraph_app = llm_graph.compile(
        checkpointer=checkpointer, debug=debug, interrupt_before=[INSERT_TICKET_NODE]
    )
    return langgraph_app
