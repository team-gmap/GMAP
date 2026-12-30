"""One run: answer the user's newest message, first shortening the chat if it has grown too big.

Every step returns something small (a flag, a sequence number, token counts). Messages are never
returned from a step, because a step's result is saved in a checkpoint with a size limit and a
chat can hold hundreds of thousands of tokens. Steps read and write the chat store themselves.
A resumed run therefore re-reads the chat inside the step that needs it, and every write is safe
to repeat.

Step names are part of the saved history of a running execution: do not rename them.
"""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from gmap.domain.exceptions.agent_exceptions import (
    ModelRefused,
    ModelUnavailable,
    StepFailed,
    Superseded,
)
from gmap.domain.model.chat import Chat, NewReply, Summary
from gmap.domain.model.context import (
    MESSAGE_OVERHEAD_TOKENS,
    ContextPolicy,
    api_messages,
    choose_cut,
    compaction_request,
    needs_compaction,
    tokens_after_compaction,
)
from gmap.domain.model.run import Failure, ModelReply, Outcome, Run, Usage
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
    now: Callable[[], datetime] = _utc_now,
) -> Outcome:
    compacted = False
    try:
        plan = steps.run("prepare", lambda: _prepare(run, chats, policy, now))
        if not plan["owner"]:
            return _failed(Failure.SUPERSEDED, compacted, "prepare")
        if plan["compact"]:
            try:
                done = steps.run(
                    "compact",
                    lambda: _compact(run, chats, model, policy, plan["today"]),
                    retry=True,
                )
            except StepFailed:  # carry on without a summary; the size check decides if we can
                done = {"ok": False, "code": Failure.MODEL_UNAVAILABLE}
            if not done["ok"] and done["code"] in KEY_PROBLEMS + (Failure.SUPERSEDED,):
                return _failed(Failure(done["code"]), compacted, "compact")
            compacted = done["ok"]
        result = steps.run(
            "model-0", lambda: _reply(run, chats, model, policy, plan["today"]), retry=True
        )
    except StepFailed as failed:
        cause = (
            Failure.MODEL_UNAVAILABLE
            if failed.error_type == ModelUnavailable.__name__
            else (Failure.INTERNAL)
        )
        return _failed(cause, compacted, failed.name)
    if not result["ok"]:
        return _failed(Failure(result["code"]), compacted, "model-0")
    outcome = Outcome(status="done", compacted=compacted, reply_seq=result["seq"])
    if "usage" in result:
        outcome["usage"] = result["usage"]
    return outcome


def _failed(code: Failure, compacted: bool, step: str) -> Outcome:
    return Outcome(status="failed", compacted=compacted, error=code, stopped_at=step)


def _prepare(
    run: Run, chats: ChatStore, policy: ContextPolicy, now: Callable[[], datetime]
) -> dict:
    """Decisions that depend on stored state are made once and saved, so a resumed run takes the
    same path even though the state has moved on (a summary now exists, for one)."""
    chat = chats.load_chat(run)
    return {
        "owner": chat.get("active_run_id") == run["run_id"],
        "compact": needs_compaction(chat, policy),
        "today": now().date().isoformat(),
    }


def _content_tokens(usage: Usage) -> int:
    """What the model wrote that is kept: its thinking is not sent back, so it does not count."""
    return max(0, usage["completion_tokens"] - usage["reasoning_tokens"])


def _holds(chat: Chat, run: Run) -> bool:
    return chat.get("active_run_id") == run["run_id"]


def _still_wanted(run: Run, chats: ChatStore) -> bool:
    """Asked while the model is writing: has an interrupt or a cancel taken the chat away?"""
    try:
        chat = chats.load_chat(run)
    except Exception:
        # One failed look is no reason to throw a good answer away. Saving it checks again.
        return True
    return _holds(chat, run)


def _compact(
    run: Run, chats: ChatStore, model: Model, policy: ContextPolicy, today: str
) -> dict[str, Any]:
    chat = chats.load_chat(run)
    if not _holds(chat, run):  # an interrupt took the chat: do not spend on a summary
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
            still_wanted=lambda: _still_wanted(run, chats),
        )
    except ModelRefused as refused:
        return {"ok": False, "code": refused.code}
    except Superseded:
        return {"ok": False, "code": Failure.SUPERSEDED}
    if reply["finish_reason"] == "length" or not reply["text"].strip():
        return {"ok": False, "code": Failure.MODEL_REFUSED}  # a cut-off summary would lose facts

    summary = Summary(upto=upto, text=reply["text"].strip(), tokens=_content_tokens(reply["usage"]))
    try:
        chats.save_summary(
            run, summary, tokens_after_compaction(summary["tokens"], tail), len(tail)
        )
    except Superseded:
        return {"ok": False, "code": Failure.SUPERSEDED}
    return {"ok": True, "upto": upto, "summary_tokens": summary["tokens"]}


def _reply(
    run: Run, chats: ChatStore, model: Model, policy: ContextPolicy, today: str
) -> dict[str, Any]:
    seq = run["user_seq"] + 1
    # Did this step run before and save its answer? Only this run's own message counts: after an
    # interrupt, the user's new message has the seq the answer would have had.
    saved_seq = chats.find_reply(run)
    if saved_seq is not None:
        return {"ok": True, "seq": saved_seq}
    chat = chats.load_chat(run)
    if not _holds(chat, run):  # an interrupt took the chat: do not spend on an answer
        return {"ok": False, "code": Failure.SUPERSEDED}
    messages = chats.load_messages(run, chat)
    if chat["ctx_tokens"] >= policy.hard_limit:
        return {"ok": False, "code": Failure.CONTEXT_TOO_LARGE}

    try:
        reply = model.complete(
            api_messages(
                chats.load_summary(run, chat),
                messages,
                today,
                chats.load_memories(run),
                policy.memory_tokens,
            ),
            max_tokens=policy.reply_max,
            still_wanted=lambda: _still_wanted(run, chats),
        )
    except ModelRefused as refused:
        return {"ok": False, "code": refused.code}
    except Superseded:
        return {"ok": False, "code": Failure.SUPERSEDED}
    cut_short = reply["finish_reason"] == "length"
    if not reply["text"].strip():
        return {"ok": False, "code": Failure.REPLY_TOO_LONG if cut_short else Failure.MODEL_REFUSED}

    try:
        saved = chats.commit_reply(run, seq, _new_reply(reply, cut_short))
    except Superseded:
        return {"ok": False, "code": Failure.SUPERSEDED}
    return {"ok": True, "seq": saved["seq"], "usage": reply["usage"]}


def _new_reply(reply: ModelReply, cut_short: bool) -> NewReply:
    tokens = _content_tokens(reply["usage"]) + MESSAGE_OVERHEAD_TOKENS
    return NewReply(
        content=reply["text"],
        reasoning=reply["reasoning"],
        tokens=tokens,
        # The size of the request that just ran is exact; add what the model wrote.
        ctx_tokens=reply["usage"]["prompt_tokens"] + tokens,
        truncated=cut_short,
    )
