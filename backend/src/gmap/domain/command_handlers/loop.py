"""One run: answer the user's newest message, using tools on the way if the model asks for them,
and first shortening the chat if it has grown too big.

Every step returns something small (a flag, a sequence number, token counts). Messages are never
returned from a step, because a step's result is saved in a checkpoint with a size limit and a
chat can hold hundreds of thousands of tokens. Steps read and write the chat store themselves.
A resumed run therefore re-reads the chat inside the step that needs it, and every write is safe
to repeat.

A model call costs the user money, so the same answer is never paid for twice:
- A result that cannot be saved is lost. The store already waits out a failure; if that is not
  enough, the step reports it instead of raising, which would run the model call once more.
- A step that calls the model is `paid`: if the function dies inside it, it is not run again.
- The model adapter asks for no retry once output, text or a tool call, has started to arrive.

Step names are part of the saved history of a running execution: do not rename them.
"""

from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from typing import Any

from gmap.domain.command_handlers.tools.toolbox import Toolbox, run_tool
from gmap.domain.exceptions.agent_exceptions import (
    ModelRefused,
    ModelUnavailable,
    StepFailed,
    StoreUnavailable,
    Superseded,
)
from gmap.domain.model.chat import Message, NewReply, Summary, holds_chat
from gmap.domain.model.context import (
    MESSAGE_OVERHEAD_TOKENS,
    ContextPolicy,
    api_messages,
    choose_cut,
    compaction_request,
    needs_compaction,
    request_tokens,
    tokens_after_compaction,
    wrap_up_request,
)
from gmap.domain.model.run import Failure, ModelReply, Outcome, Run, Usage, add_usage
from gmap.domain.model.tool import ToolCall
from gmap.domain.ports.agent_ports import Model, Steps
from gmap.domain.ports.chat_ports import ChatStore

KEY_PROBLEMS = (Failure.NO_KEY, Failure.BAD_KEY, Failure.NO_BALANCE)
NOTHING_TO_SUMMARISE = "nothing_to_summarise"


def _utc_now() -> datetime:
    return datetime.now(UTC)


def run_agent(
    run: Run,
    chats: ChatStore,
    model: Model,
    steps: Steps,
    policy: ContextPolicy = ContextPolicy(),  # noqa: B008 (frozen)
    *,
    toolbox: Toolbox | None = None,
    now: Callable[[], datetime] = _utc_now,
) -> Outcome:
    """Ask the model; while it asks for tools, run them and ask again with the results. One call
    to the model is a round: model-0, then its tools tool-0-0, tool-0-1 ..., then model-1 ..."""
    compacted = False
    usage: Usage | None = None  # of all rounds together
    tool_calls = 0
    wrap_up = False
    round_number = 0
    try:
        plan = steps.run("prepare", lambda: _prepare(run, chats, policy, now), retry=True)
        if not plan["owner"]:
            return _failed(Failure.SUPERSEDED, compacted, "prepare")
        if plan["compact"]:
            try:
                done = steps.run(
                    "compact",
                    lambda: _compact(run, chats, model, policy, plan["today"], toolbox),
                    paid=True,
                )
            except StepFailed:  # carry on without a summary; the size check decides if we can
                done = {"ok": False, "code": Failure.MODEL_UNAVAILABLE}
            if not done["ok"] and done["code"] in KEY_PROBLEMS + (Failure.SUPERSEDED,):
                return _failed(Failure(done["code"]), compacted, "compact")
            compacted = done["ok"]

        while True:
            step = f"model-{round_number}"
            ask = partial(
                _reply,
                run,
                chats,
                model,
                policy,
                plan["today"],
                toolbox,
                round_number=round_number,
                wrap_up=wrap_up,
                now=now,
            )
            try:
                result = steps.run(step, ask, paid=True)
            except StepFailed as failed:
                if failed.error_type == ModelUnavailable.__name__:
                    raise  # it never answered
                # The function may have died just after the reply was saved. Then it is there,
                # paid for, and the run can carry on from it.
                look = partial(_find_saved, run, chats, run["user_seq"] + 1 + round_number, now)
                result = steps.run(f"recover-{round_number}", look, retry=True)
                if not result["ok"]:
                    raise
            if not result["ok"]:
                return _failed(Failure(result["code"]), compacted, step, usage)
            if "usage" in result:
                usage = add_usage(usage, result["usage"]) if usage else result["usage"]
            if toolbox is None or result["calls"] == 0:
                break  # this is the answer

            tool_calls += result["calls"]
            used = _use_tools(run, chats, toolbox, steps, round_number, result, now)
            if not used["ok"]:
                return _failed(Failure(used["code"]), compacted, used["step"], usage)
            round_number += 1
            # Only times that were saved by a step are compared: a resumed run decides the same.
            out_of_time = used["at"] - plan["at"] >= policy.max_run_seconds
            wrap_up = round_number >= policy.max_rounds or out_of_time
    except StepFailed as failed:
        cause = (
            Failure.MODEL_UNAVAILABLE
            if failed.error_type == ModelUnavailable.__name__
            else (Failure.INTERNAL)
        )
        return _failed(cause, compacted, failed.name, usage)

    outcome = Outcome(status="done", compacted=compacted, reply_seq=result["seq"])
    if usage:
        outcome["usage"] = usage
    if tool_calls:
        outcome["tool_calls"] = tool_calls
    if wrap_up:
        outcome["hit_limit"] = True
    return outcome


def _use_tools(
    run: Run,
    chats: ChatStore,
    toolbox: Toolbox,
    steps: Steps,
    round_number: int,
    reply: dict[str, Any],
    now: Callable[[], datetime],
) -> dict[str, Any]:
    """Run every tool the reply asked for, one after the other, in the order it asked."""
    at = reply["at"]
    for index in range(reply["calls"]):
        step = f"tool-{round_number}-{index}"
        carry_out = partial(run_tool, run, chats, toolbox, reply["seq"], index, now)
        try:
            # Safe only because every tool there is may be run twice (see toolbox.py).
            result = steps.run(step, carry_out, retry=True)
        except StepFailed:
            continue  # it left no result, and the next request tells the model so
        if not result["ok"]:
            return {"ok": False, "code": result["code"], "step": step}
        at = result["at"]
    return {"ok": True, "at": at}


def _failed(code: Failure, compacted: bool, step: str, usage: Usage | None = None) -> Outcome:
    outcome = Outcome(status="failed", compacted=compacted, error=code, stopped_at=step)
    if usage:  # the rounds before it were paid for all the same
        outcome["usage"] = usage
    return outcome


def _prepare(
    run: Run, chats: ChatStore, policy: ContextPolicy, now: Callable[[], datetime]
) -> dict:
    """Decisions that depend on stored state are made once and saved, so a resumed run takes the
    same path even though the state has moved on (a summary now exists, for one)."""
    chat = chats.load_chat(run)
    started = now()
    return {
        "owner": holds_chat(chat, run["run_id"]),
        "compact": needs_compaction(chat, policy),
        "today": started.date().isoformat(),
        "at": int(started.timestamp()),
    }


def _text_tokens(usage: Usage) -> int:
    """What the model wrote, without its thinking."""
    return max(0, usage["completion_tokens"] - usage["reasoning_tokens"])


def _still_wanted(run: Run, chats: ChatStore) -> bool:
    """Asked while the model is writing: has an interrupt or a cancel taken the chat away?"""
    try:
        chat = chats.load_chat(run)
    except Exception:
        # One failed look is no reason to throw a good answer away. Saving it checks again.
        return True
    return holds_chat(chat, run["run_id"])


def _compact(
    run: Run,
    chats: ChatStore,
    model: Model,
    policy: ContextPolicy,
    today: str,
    toolbox: Toolbox | None,
) -> dict[str, Any]:
    chat = chats.load_chat(run)
    if not holds_chat(chat, run["run_id"]):  # an interrupt took the chat: do not spend on a summary
        return {"ok": False, "code": Failure.SUPERSEDED}
    messages = chats.load_messages(run, chat)
    # Half the limit, so that the next summary is a long way off.
    upto = choose_cut(messages, policy.keep_recent, policy.max_messages // 2)
    if upto == 0:
        return {"ok": False, "code": NOTHING_TO_SUMMARISE}
    covered = [m for m in messages if m["seq"] <= upto]
    tail = [m for m in messages if m["seq"] > upto]
    earlier = chats.load_summary(run, chat)

    try:
        reply = model.complete(
            compaction_request(
                earlier, covered, today, chats.load_memories(run), policy.memory_tokens
            ),
            max_tokens=policy.summary_max,
            # The same tools as a normal request, and not forbidden either: a provider may put
            # them before the chat, and any change there makes the whole chat full price.
            tools=toolbox.specs if toolbox else (),
            still_wanted=lambda: _still_wanted(run, chats),
        )
    except ModelRefused as refused:
        return {"ok": False, "code": refused.code}
    except Superseded:
        return {"ok": False, "code": Failure.SUPERSEDED}
    # A summary that was cut off would lose facts, and one that wants a tool first is not done.
    unfinished = reply["finish_reason"] == "length" or "tool_calls" in reply
    if unfinished or not reply["text"].strip():
        return {"ok": False, "code": Failure.MODEL_REFUSED}

    summary = Summary(upto=upto, text=reply["text"].strip(), tokens=_text_tokens(reply["usage"]))
    try:
        chats.save_summary(
            run, summary, tokens_after_compaction(summary["tokens"], tail), len(tail)
        )
    except Superseded:
        return {"ok": False, "code": Failure.SUPERSEDED}
    except StoreUnavailable:  # not raised: the retried step would pay for the summary again
        return {"ok": False, "code": Failure.INTERNAL}
    return {"ok": True, "upto": upto, "summary_tokens": summary["tokens"]}


def _reply(
    run: Run,
    chats: ChatStore,
    model: Model,
    policy: ContextPolicy,
    today: str,
    toolbox: Toolbox | None,
    *,
    round_number: int,
    wrap_up: bool,
    now: Callable[[], datetime],
) -> dict[str, Any]:
    """One call to the model. Its reply is saved whether it is the answer or asks for tools."""
    seq = run["user_seq"] + 1 + round_number
    chat = chats.load_chat(run)
    if not holds_chat(chat, run["run_id"]):  # do not spend on an answer nobody waits for
        # An answer this run saved just before it lost the chat still counts. Only its own: after
        # an interrupt, the user's new message can have the seq the answer would have had.
        answer_seq = chats.find_reply(run)
        if answer_seq is None:
            return {"ok": False, "code": Failure.SUPERSEDED}
        return _saved(answer_seq, [], now)
    messages = chats.load_messages(run, chat)
    # Did this step run before and save its reply? Then the model was already paid for it.
    earlier = _own_reply(messages, run, seq)
    if earlier is not None:
        return _saved(seq, earlier.get("tool_calls", []), now)
    if request_tokens(chat, messages) >= policy.hard_limit:
        return {"ok": False, "code": Failure.CONTEXT_TOO_LARGE}

    build_request = wrap_up_request if wrap_up else api_messages
    try:
        reply = model.complete(
            build_request(
                chats.load_summary(run, chat),
                messages,
                today,
                chats.load_memories(run),
                policy.memory_tokens,
            ),
            max_tokens=policy.reply_max,
            tools=toolbox.specs if toolbox else (),
            may_use_tools=not wrap_up,
            still_wanted=lambda: _still_wanted(run, chats),
        )
    except ModelRefused as refused:
        return {"ok": False, "code": refused.code}
    except Superseded:
        return {"ok": False, "code": Failure.SUPERSEDED}

    cut_short = reply["finish_reason"] == "length"
    calls = reply.get("tool_calls", [])
    if toolbox is None or wrap_up or cut_short:
        calls = []  # it was offered none, or the last call may have lost half its arguments
    if not reply["text"].strip() and not calls:
        return {"ok": False, "code": Failure.REPLY_TOO_LONG if cut_short else Failure.MODEL_REFUSED}

    new_reply = _new_reply(reply, calls, cut_short, thinking_goes_back=toolbox is not None)
    try:
        chats.commit_reply(run, seq, new_reply)
    except Superseded:
        return {"ok": False, "code": Failure.SUPERSEDED}
    except StoreUnavailable:  # not raised: the retried step would pay for the answer again
        return {"ok": False, "code": Failure.INTERNAL}
    return {**_saved(seq, calls, now), "usage": reply["usage"]}


def _find_saved(
    run: Run, chats: ChatStore, seq: int, now: Callable[[], datetime]
) -> dict[str, Any]:
    """Did a step that never reported back save its reply all the same?"""
    messages = chats.load_messages(run, chats.load_chat(run))
    reply = _own_reply(messages, run, seq)
    if reply is None:
        return {"ok": False}
    return _saved(seq, reply.get("tool_calls", []), now)


def _own_reply(messages: list[Message], run: Run, seq: int) -> Message | None:
    for message in messages:
        is_reply = message["role"] == "assistant" and message["seq"] == seq
        if is_reply and message["run_id"] == run["run_id"]:
            return message
    return None


def _saved(seq: int, calls: list[ToolCall], now: Callable[[], datetime]) -> dict[str, Any]:
    return {"ok": True, "seq": seq, "calls": len(calls), "at": int(now().timestamp())}


def _new_reply(
    reply: ModelReply, calls: list[ToolCall], cut_short: bool, *, thinking_goes_back: bool
) -> NewReply:
    usage = reply["usage"]
    # With tools, the thinking is sent back in every later request, so it takes up room too.
    written = usage["completion_tokens"] if thinking_goes_back else _text_tokens(usage)
    tokens = written + MESSAGE_OVERHEAD_TOKENS
    new_reply = NewReply(
        content=reply["text"],
        reasoning=reply["reasoning"],
        tokens=tokens,
        # The size of the request that just ran is exact; add what the model wrote.
        ctx_tokens=usage["prompt_tokens"] + tokens,
        truncated=cut_short,
    )
    if calls:
        new_reply["tool_calls"] = calls
    return new_reply
