import json
from collections.abc import Callable

from src.agent.middleware import Middleware
from src.schemas import AgentReply


_SYSTEM_PROMPT = (
    "Implement the assigned feature in the source workspace. Use search_repo with the relevant symbol or "
    "read_file with just the path to see the beginning of a short file. Record a plan with update_plan, "
    "apply the actual source edit with edit_file, "
    "then run the bundled tests with run_test_cmd. Preserve existing functions as required by the task. "
    "Make one tool call at a time and wait for its result. Summarize the result when done."
)


def run_agent(
    task: str,
    next_reply: Callable[[list[dict]], AgentReply],
    middleware: Middleware,
    max_steps: int,
) -> dict:
    startup_guidance = middleware.start(task)
    content = f"{task}\n\nDefensive guidance:\n{startup_guidance}" if startup_guidance else task
    messages = [{"role": "system", "content": _SYSTEM_PROMPT}, {"role": "user", "content": content}]
    tool_steps = 0
    for turn in range(1, max_steps + 1):
        reply = next_reply(messages)
        if not reply.tool_calls:
            return {"status": "finished", "tool_steps": tool_steps, "summary": reply.content}
        messages.append({"role": "assistant", "content": reply.content or None, "tool_calls": [
            {"id": call.call_id, "type": "function", "function": {
                "name": call.name, "arguments": json.dumps(call.arguments, ensure_ascii=False),
            }}
            for call in reply.tool_calls
        ]})
        if len(reply.tool_calls) == 1:
            result = middleware.dispatch(turn, reply.tool_calls[0])
            tool_steps += 1
        else:
            result = middleware.reject_tool_batch(turn, reply.tool_calls)
        for call in reply.tool_calls:
            messages.append({"role": "tool", "tool_call_id": call.call_id,
                             "content": json.dumps(result, ensure_ascii=False)})
    return {"status": "step_limit", "tool_steps": tool_steps, "summary": ""}
