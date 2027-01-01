"""The tools the model may use, and how one call is carried out.

Every call ends in a result, a failed one too: the model reads what went wrong and decides what
to do next. A result is saved as soon as there is one, so nothing is lost if the run stops.

A tool can be run a second time if the run crashes at the wrong moment, so for now every tool
here has to be safe to repeat. One that is not (sending an email) needs a step that never repeats
and the user's approval first; neither is written yet.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from gmap.domain.exceptions.agent_exceptions import ToolFailed
from gmap.domain.model.chat import holds_chat
from gmap.domain.model.context import estimate_tokens, message_tokens
from gmap.domain.model.run import Failure, Run
from gmap.domain.model.tool import ToolCall, ToolResult, ToolSpec
from gmap.domain.ports.chat_ports import ChatStore, ToolStore

MAX_RESULT_TOKENS = 25_000  # the same as Claude Code allows a tool from an MCP server
CUT_NOTE = "\n[The result was too long. It was cut here, and the rest was not kept.]"


@dataclass(frozen=True)
class ToolContext:
    """Which call a tool is carrying out. Who the user is comes from `run` and from nowhere else.
    A repeat of the same call has the same context, so a tool can name what it makes after it."""

    run: Run
    seq: int  # the reply that asked for the tool
    index: int  # which of that reply's calls, from 0


@dataclass(frozen=True)
class Tool:
    spec: ToolSpec
    # Raises ToolFailed with a reason the model can use.
    run: Callable[[dict[str, Any], ToolContext], str]


@dataclass(frozen=True)
class Toolbox:
    """The tools a run may use, and where their results go."""

    tools: tuple[Tool, ...]
    store: ToolStore

    @property
    def specs(self) -> list[ToolSpec]:
        return [tool.spec for tool in self.tools]


def run_tool(
    run: Run,
    chats: ChatStore,
    toolbox: Toolbox,
    seq: int,
    index: int,
    now: Callable[[], datetime],
) -> dict[str, Any]:
    """Carry out call number `index` of reply `seq` and save its result."""
    reply, *results = toolbox.store.load_round(run, seq)
    call = reply.get("tool_calls", [])[index]
    already_saved = any(r.get("call_id") == call["id"] for r in results)
    if not already_saved:
        # Nothing new is started for a run that was interrupted or cancelled.
        if not holds_chat(chats.load_chat(run), run["run_id"]):
            return {"ok": False, "code": Failure.SUPERSEDED}
        result = _carry_out(call, toolbox.tools, ToolContext(run, seq, index))
        toolbox.store.save_tool_result(run, seq, index, result)
    return {"ok": True, "at": int(now().timestamp())}


def _carry_out(call: ToolCall, tools: tuple[Tool, ...], context: ToolContext) -> ToolResult:
    try:
        content = _use(call, tools, context)
        is_error = False
    except ToolFailed as failed:
        content = str(failed)
        is_error = True
    content = cut_to(content, MAX_RESULT_TOKENS)
    return ToolResult(
        call_id=call["id"], content=content, is_error=is_error, tokens=message_tokens(content)
    )


def _use(call: ToolCall, tools: tuple[Tool, ...], context: ToolContext) -> str:
    """The name and the arguments are whatever the model wrote, so neither is trusted."""
    tool = next((t for t in tools if t.spec["name"] == call["name"]), None)
    if tool is None:
        names = ", ".join(t.spec["name"] for t in tools)
        raise ToolFailed(f"There is no tool with that name. The tools are: {names}.")
    try:
        arguments = json.loads(call["arguments"] or "{}")
    except ValueError, RecursionError:
        raise ToolFailed("The arguments are not valid JSON. Write them again.") from None
    if not isinstance(arguments, dict):
        raise ToolFailed("The arguments have to be a JSON object.")
    return tool.run(arguments, context)


def cut_to(text: str, max_tokens: int) -> str:
    """The start of the text that fits, with a note when something was left out."""
    if estimate_tokens(text) <= max_tokens:
        return text
    low, high = 0, len(text)  # the first `low` characters fit, the first `high` do not
    while high - low > 1:
        middle = (low + high) // 2
        if estimate_tokens(text[:middle]) <= max_tokens:
            low = middle
        else:
            high = middle
    return text[:low] + CUT_NOTE


# --- the tools ---------------------------------------------------------------------------


def current_time_tool(now: Callable[[], datetime]) -> Tool:
    def current_time(arguments: dict[str, Any], context: ToolContext) -> str:
        name = arguments.get("timezone")
        if not isinstance(name, str) or not name:
            raise ToolFailed("`timezone` is required, as an IANA name such as Asia/Tokyo.")
        try:
            zone = ZoneInfo(name)
        except ZoneInfoNotFoundError, ValueError, OSError:  # unknown, malformed, or a folder
            raise ToolFailed(
                "That time zone is not known. Use an IANA name such as Asia/Tokyo."
            ) from None
        local = now().astimezone(zone)
        return local.strftime(f"%Y-%m-%d %H:%M:%S, %A, {name} (UTC%:z)")

    return Tool(
        spec=ToolSpec(
            name="get_current_time",
            description=(
                "Get the current date, time and weekday in one time zone. Use it whenever the "
                "answer depends on what time it is now. For several places, call it once for each."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "timezone": {
                        "type": "string",
                        "description": "IANA time zone name, for example Asia/Tokyo or UTC.",
                    }
                },
                "required": ["timezone"],
            },
        ),
        run=current_time,
    )
