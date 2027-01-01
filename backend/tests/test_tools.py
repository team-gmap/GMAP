"""Carrying out one tool call: whatever the model wrote, a result comes back and is saved."""

from datetime import UTC, datetime
from typing import Any

import pytest

from gmap.domain.command_handlers.tools.current_time_tool import current_time_tool
from gmap.domain.command_handlers.tools.toolbox import (
    CUT_NOTE,
    MAX_RESULT_TOKENS,
    Tool,
    Toolbox,
    ToolContext,
    cut_to,
    run_tool,
)
from gmap.domain.exceptions.agent_exceptions import ToolFailed
from gmap.domain.model.chat import Message, NewReply
from gmap.domain.model.context import estimate_tokens
from gmap.domain.model.run import Failure
from gmap.domain.model.tool import ToolCall, ToolSpec
from tests.fakes import FakeChatStore

NOW = datetime(2026, 12, 31, 0, 30, tzinfo=UTC)
CHAT = [("user", "what time is it?", 10)]
CONTEXT = ToolContext(FakeChatStore(CHAT).run, 2, 0)


def now() -> datetime:
    return NOW


def tool(name: str, run) -> Tool:
    """A tool that only looks at its arguments."""
    spec = ToolSpec(name=name, description="", parameters={"type": "object"})
    return Tool(spec, lambda arguments, context: run(arguments))


def asked(name: str, arguments: str) -> FakeChatStore:
    """A chat whose newest message is a reply asking for one tool."""
    store = FakeChatStore(CHAT)
    call = ToolCall(id="call-0", name=name, arguments=arguments)
    reply = NewReply(
        content="", reasoning="", tokens=5, ctx_tokens=100, truncated=False, tool_calls=[call]
    )
    store.commit_reply(store.run, 2, reply)
    return store


def carry_out(store: FakeChatStore, *tools: Tool) -> tuple[dict[str, Any], Message | None]:
    result = run_tool(store.run, store, Toolbox(tools, store), 2, 0, now)
    return result, store.results.get((2, 0))


def saved(store: FakeChatStore, *tools: Tool) -> Message:
    _, message = carry_out(store, *tools)
    assert message is not None
    return message


# --- running a call ----------------------------------------------------------------------


def test_the_result_is_saved_under_the_call_it_belongs_to():
    store = asked("echo", '{"text": "hi"}')
    step, message = carry_out(store, tool("echo", lambda arguments: arguments["text"]))

    assert step == {"ok": True, "at": int(NOW.timestamp())}  # nothing of the content
    assert message is not None
    assert (message["role"], message["content"]) == ("tool", "hi")
    assert message.get("call_id") == "call-0"
    assert message.get("is_error") is False


@pytest.mark.parametrize("arguments", ["{not json", '["a", "list"]', "[" * 200_000])
def test_arguments_that_make_no_sense_are_reported_to_the_model_not_run(arguments):
    ran: list[Any] = []
    message = saved(asked("echo", arguments), tool("echo", lambda a: ran.append(a) or ""))
    assert message.get("is_error") is True
    assert "JSON" in message["content"]
    assert ran == []


def test_a_tool_is_told_which_call_of_which_run_it_is_carrying_out():
    store = asked("echo", "{}")
    seen: list[ToolContext] = []

    def note(arguments: dict[str, Any], context: ToolContext) -> str:
        seen.append(context)
        return ""

    saved(store, Tool(ToolSpec(name="echo", description="", parameters={}), note))
    assert seen == [ToolContext(store.run, 2, 0)]


def test_a_tool_that_does_not_exist_is_reported_with_the_ones_that_do():
    message = saved(asked("send_email", "{}"), tool("echo", lambda arguments: ""))
    assert message.get("is_error") is True
    assert "echo" in message["content"]


def test_a_tool_that_cannot_do_it_tells_the_model_why():
    def refuse(arguments: dict[str, Any]) -> str:
        raise ToolFailed("No such city.")

    message = saved(asked("echo", "{}"), tool("echo", refuse))
    assert (message["content"], message.get("is_error")) == ("No such city.", True)


def test_a_result_that_is_already_saved_is_not_worked_out_again():
    store = asked("echo", "{}")
    ran: list[int] = []
    echo = tool("echo", lambda arguments: ran.append(1) or "done")
    carry_out(store, echo)
    store.chat["active_run_id"] = "r-newer"  # even if the chat was lost in between
    step, _ = carry_out(store, echo)
    assert step["ok"] is True
    assert ran == [1]


def test_no_tool_is_started_once_the_run_has_lost_the_chat():
    store = asked("echo", "{}")
    store.chat["active_run_id"] = "r-newer"
    ran: list[int] = []
    step, message = carry_out(store, tool("echo", lambda arguments: ran.append(1) or ""))
    assert step == {"ok": False, "code": Failure.SUPERSEDED}
    assert (ran, message) == ([], None)


def test_a_tool_that_finishes_after_an_interrupt_still_leaves_its_result():
    store = asked("echo", "{}")

    def interrupted_meanwhile(arguments: dict[str, Any]) -> str:
        store.chat["active_run_id"] = "r-newer"
        return "done"

    assert saved(store, tool("echo", interrupted_meanwhile))["content"] == "done"


# --- long results ------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["a" * 200_000, "\u4f60" * 100_000])
def test_a_long_result_is_cut_and_says_so(text):
    message = saved(asked("echo", "{}"), tool("echo", lambda arguments: text))
    kept = message["content"].removesuffix(CUT_NOTE)
    assert message["content"].endswith(CUT_NOTE)
    assert MAX_RESULT_TOKENS - 1 <= estimate_tokens(kept) <= MAX_RESULT_TOKENS


def test_a_result_that_fits_is_left_alone():
    text = "a" * 10  # 3 tokens
    assert cut_to(text, 3) == text
    assert cut_to(text, 2) == "a" * 6 + CUT_NOTE


# --- get_current_time --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("timezone", "expected"),
    [
        ("Asia/Tokyo", "2026-12-31 09:30:00, Thursday, Asia/Tokyo (UTC+09:00)"),
        ("Australia/Sydney", "2026-12-31 11:30:00, Thursday, Australia/Sydney (UTC+11:00)"),
        ("America/New_York", "2026-12-30 19:30:00, Wednesday, America/New_York (UTC-05:00)"),
    ],
)
def test_the_time_is_given_for_the_zone_with_its_date_and_weekday(timezone, expected):
    assert current_time_tool(now).run({"timezone": timezone}, CONTEXT) == expected


@pytest.mark.parametrize("timezone", [None, "", 9, "Tokyo time", "../../etc/passwd", "Asia", "/x"])
def test_a_zone_that_is_not_one_is_refused_in_words_the_model_can_use(timezone):
    with pytest.raises(ToolFailed, match="Asia/Tokyo"):
        current_time_tool(now).run({"timezone": timezone}, CONTEXT)
