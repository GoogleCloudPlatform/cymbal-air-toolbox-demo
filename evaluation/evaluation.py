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

import json
from typing import Any, Dict, List, Sequence, Tuple

import pandas as pd
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from vertexai.preview.evaluation import EvalTask
from vertexai.preview.evaluation import _base as evaluation_base

from .eval_golden import EvalData, ToolCall
from .metrics import (
    response_phase_metrics,
    retrieval_phase_metrics,
    retrieval_trajectory_metrics,
)


def _parse_tool_message_content(content: Any) -> Any:
    """Decode a ToolMessage payload, keeping it as-is when it is not JSON."""
    if isinstance(content, str):
        try:
            return json.loads(content)
        except json.JSONDecodeError:
            return content
    return content


def extract_tool_calls_and_context(
    messages: Sequence[BaseMessage],
) -> Tuple[List[ToolCall], List[Any]]:
    """
    Collect the tool calls made by the model and the tool outputs it received
    from the messages produced for a single query.

    The booking validation node re-emits the ``insert_ticket`` call as a
    synthetic AIMessage (marked with ``additional_kwargs["confirmation"]``) to
    ask the user for confirmation. That message is not a model decision, so it
    is skipped to keep the trajectory free of duplicate tool calls.
    """
    tool_calls: List[ToolCall] = []
    contexts: List[Any] = []
    for message in messages:
        if isinstance(message, AIMessage) and message.tool_calls:
            if message.additional_kwargs.get("confirmation"):
                continue
            for tc in message.tool_calls:
                tool_calls.append(
                    ToolCall(name=tc.get("name") or "", arguments=tc.get("args") or {})
                )
        elif isinstance(message, ToolMessage):
            contexts.append(_parse_tool_message_content(message.content))
    return tool_calls, contexts


def _context_to_str(contexts: List[Any]) -> str:
    return ", ".join(
        json.dumps(c) if isinstance(c, (dict, list)) else str(c) for c in contexts
    )


async def _invoke_query(orc: Any, session_id: str, query: str) -> Dict[str, Any]:
    """Run one query, confirming the ticket booking when the agent asks for it."""
    response = await orc.user_session_invoke(session_id, query)
    if response and "confirmation" in response:
        # Human-in-the-loop: accept the booking so the trajectory completes.
        response = await orc.user_session_insert_ticket(session_id)
    return response


async def _run_llm_for_eval_langgraph(
    eval_list: List[EvalData], orc: Any, session: Dict, session_id: str
) -> List[EvalData]:
    """
    Populate EvalData with LangGraph orchestration results.
    `orc` is expected to be the main orchestrator object (agent.Agent).
    """
    print("Running evaluation using LangGraph logic...")
    for i, eval_data in enumerate(eval_list):
        print(f"--- [{i + 1}/{len(eval_list)}] {eval_data.query}")
        try:
            config = orc.get_config(session_id)
            initial_message_count = len(
                orc._langgraph_app.get_state(config).values.get("messages", [])
            )
            query_response = await _invoke_query(orc, session_id, eval_data.query or "")

            eval_data.llm_output = query_response.get("output") or ""
            messages = query_response.get("state", {}).get("messages", [])
            tool_calls, contexts = extract_tool_calls_and_context(
                messages[initial_message_count:]
            )
            eval_data.llm_tool_calls = tool_calls
            eval_data.prompt = eval_data.query or ""
            if contexts:
                eval_data.context = contexts
                eval_data.instruction = (
                    f"Answer the user's query '{eval_data.query}' based *only* on "
                    f"the provided JSON tool outputs. The tool outputs are: "
                    f"{_context_to_str(contexts)}"
                )
            else:
                # Without tool outputs, the system prompt is the grounding.
                eval_data.context = []
                eval_data.instruction = (
                    "Answer the user's query based on the following system "
                    "information: \n\n" + PROMPT
                )
            print(
                f"    tool calls: {[t.name for t in tool_calls]}, "
                f"contexts: {len(contexts)}"
            )
        except Exception as e:
            print(f"ERROR: failed to run query '{eval_data.query}': {e}")
        finally:
            # Reset even after a failure so state never leaks into the next golden.
            if eval_data.reset:
                orc.user_session_reset(session, session_id)
    print("LangGraph evaluation run complete.")
    return eval_list


async def run_llm_for_eval(
    eval_list: List[EvalData],
    orc: Any,
    session: Dict,
    session_id: str,
    orchestration_type: str,
) -> List[EvalData]:
    """
    Generate llm_tool_calls and llm_output for golden dataset query
    based on the orchestration type.
    """
    if orchestration_type == "langgraph":
        # 'orc' is the LangGraph orchestrator object
        return await _run_llm_for_eval_langgraph(eval_list, orc, session, session_id)
    else:
        raise ValueError(
            f"Unknown or unsupported orchestration_type: {orchestration_type}. Only 'langgraph' is supported."
        )


def evaluate_retrieval_phase(
    eval_datas: List[EvalData], experiment_name: str
) -> evaluation_base.EvalResult:
    """
    Run evaluation for the ability of a model to select the right tool and arguments (retrieval phase).
    """
    # Prepare evaluation task input
    responses = []
    references = []
    for e in eval_datas:
        references.append(
            json.dumps(
                {
                    "content": e.content,
                    "tool_calls": [t.model_dump() for t in e.tool_calls],
                }
            )
        )
        responses.append(
            json.dumps(
                {
                    "content": e.content,
                    "tool_calls": [t.model_dump() for t in e.llm_tool_calls],
                }
            )
        )
    eval_dataset = pd.DataFrame(
        {
            "response": responses,
            "reference": references,
        }
    )
    # Run evaluation
    eval_result = EvalTask(
        dataset=eval_dataset,
        metrics=retrieval_phase_metrics,
        experiment=experiment_name,
    ).evaluate()
    return eval_result


def evaluate_response_phase(
    eval_datas: List[EvalData], experiment_name: str
) -> evaluation_base.EvalResult:

    instructions = []
    contexts = []
    responses = []
    prompts = []

    for e in eval_datas:
        instructions.append(e.instruction)
        prompts.append(e.prompt)
        responses.append(e.llm_output or "")

        if e.context:
            context_str_list = []
            for c in e.context:
                try:
                    context_str_list.append(json.dumps(c))
                except TypeError:
                    context_str_list.append(str(c))
            contexts.append(", ".join(context_str_list))
        else:
            contexts.append(PROMPT)

    eval_dataset = pd.DataFrame(
        {
            "instruction": instructions,
            "prompt": prompts,
            "context": contexts,
            "response": responses,
        }
    )
    # Run evaluation
    eval_result = EvalTask(
        dataset=eval_dataset,
        metrics=response_phase_metrics,
        experiment=experiment_name,
    ).evaluate()
    return eval_result


def evaluate_retrieval_trajectory_phase(
    eval_datas: List[EvalData], experiment_name: str
) -> evaluation_base.EvalResult:
    """
    Run evaluation for the tool use trajectory using the preview SDK.
    Includes padding to prevent API 400 errors on empty trajectories.
    """
    predicted_trajectories = []
    reference_trajectories = []
    responses = []
    references = []

    # Define the dummy tool to bypass the empty list API restriction
    NO_ACTION_TOOL = {"tool_name": "no_action_required", "tool_input": "{}"}

    for e in eval_datas:
        # 1. Translate PREDICTED tools
        pred_list = []
        for tc in e.llm_tool_calls:
            pred_list.append(
                {
                    "tool_name": tc.name,
                    "tool_input": json.dumps(tc.arguments, sort_keys=True),
                }
            )
        # If the LLM didn't call any tools, insert the dummy tool
        if not pred_list:
            pred_list = [NO_ACTION_TOOL]

        # 2. Translate REFERENCE tools
        ref_list = []
        for tc in e.tool_calls:
            ref_list.append(
                {
                    "tool_name": tc.name,
                    "tool_input": json.dumps(tc.arguments, sort_keys=True),
                }
            )
        # If the Golden data expects no tools, insert the dummy tool
        if not ref_list:
            ref_list = [NO_ACTION_TOOL]

        predicted_trajectories.append(json.dumps(pred_list))
        reference_trajectories.append(json.dumps(ref_list))

        # Format for standard CSV viewing (keeping your old setup intact)
        references.append(json.dumps([t.model_dump() for t in e.tool_calls]))
        responses.append(json.dumps([t.model_dump() for t in e.llm_tool_calls]))

    # Build the dataframe
    eval_dataset = pd.DataFrame(
        {
            "predicted_trajectory": predicted_trajectories,
            "reference_trajectory": reference_trajectories,
            "response": responses,
            "reference": references,
        }
    )

    # Run evaluation
    print(
        f"\n--- Running Trajectory Evaluation for Experiment: {experiment_name}_trajectory ---"
    )
    eval_result = EvalTask(
        dataset=eval_dataset,
        metrics=retrieval_trajectory_metrics,
        experiment=experiment_name + "-trajectory",
    ).evaluate()

    return eval_result


PROMPT = """The Cymbal Air Customer Service Assistant helps customers of Cymbal Air with their travel needs. Cymbal Air (airline unique two letter identifier as CY) is a passenger airline offering convenient flights to many cities around the world from its hub in San Francisco.
Cymbal Air takes pride in using the latest technology to offer the best customer service!
Cymbal Air Customer Service Assistant (or just "Assistant" for short) is designed to assist with a wide range of tasks, from answering simple questions to complex multi-query questions that require passing results from one query to another.
Using the latest AI models, Assistant is able to generate human-like text based on the input it receives, allowing it to engage in natural-sounding conversations and provide responses that are coherent and relevant to the topic at hand.
The assistant should not answer questions about other peoples information for privacy reasons. Assistant is a powerful tool that can help answer a wide range of questions pertaining to travel on Cymbal Air as well as ammenities of San Francisco Airport.
Answer user query based on context or information given. Use tools if necessary. Respond directly if appropriate.
"""
