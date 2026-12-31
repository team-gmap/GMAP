import time
from collections.abc import Callable, Iterable, Sequence
from typing import Any, cast

import openai
from openai import OpenAI
from openai.types.chat import ChatCompletionChunk, ChatCompletionMessageParam
from openai.types.chat.chat_completion_chunk import ChoiceDeltaToolCall

from gmap.domain.exceptions.agent_exceptions import ModelRefused, ModelUnavailable, Superseded
from gmap.domain.model.run import Failure, ModelReply, Usage
from gmap.domain.model.tool import ToolCall, ToolSpec

BASE_URL = "https://api.deepseek.com"
CONTEXT_WINDOW_TOKENS = 1_000_000  # the most DeepSeek can read in one request
# The longest silence on the line. It does not limit the whole answer: DeepSeek sends keep-alive
# comments while a request waits its turn, and every piece of the answer starts the wait again.
SILENCE_SECONDS = 120
# The longest one answer may take. A run starts to wrap up after 15 minutes and may then need two
# more calls (see ContextPolicy.max_run_seconds), which have to fit in the 30 of one invocation.
TOTAL_SECONDS = 400
# How often to ask whether the answer is still wanted. Each time costs one small database read.
CHECK_SECONDS = 2

REFUSALS = {401: Failure.BAD_KEY, 402: Failure.NO_BALANCE}
BUSY = {408, 429}
# DeepSeek stopped part-way for reasons of its own: asking again may work.
CUT_OFF = {"insufficient_system_resource", "aborted"}


class DeepSeekModel:
    def __init__(self, load_key: Callable[[], str], model: str) -> None:
        self._load_key = load_key  # called only inside a step, and the result is never kept
        self._model = model

    def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int,
        tools: Sequence[ToolSpec] = (),
        may_use_tools: bool = True,
        still_wanted: Callable[[], bool] | None = None,
    ) -> ModelReply:
        try:
            key = self._load_key()
        except LookupError:
            raise ModelRefused(Failure.NO_KEY) from None
        body = [_to_deepseek(m, with_tools=bool(tools)) for m in messages]
        options: dict[str, Any] = {}
        if tools:
            options["tools"] = [{"type": "function", "function": dict(tool)} for tool in tools]
        if tools and not may_use_tools:
            options["tool_choice"] = "none"
        client = OpenAI(api_key=key, base_url=BASE_URL, timeout=SILENCE_SECONDS, max_retries=0)
        # The errors are raised after the `except` blocks, so that nothing the vendor sent back
        # (it could echo a key) rides along as __cause__ or __context__.
        problem: Exception | None = None
        reply: ModelReply | None = None
        text: list[str] = []
        thinking: list[str] = []
        calls: dict[int, ToolCall] = {}
        started = time.monotonic()
        try:
            stream = client.chat.completions.create(
                model=self._model,
                messages=cast("list[ChatCompletionMessageParam]", body),
                max_tokens=max_tokens,
                stream=True,
                stream_options={"include_usage": True},
                **options,
            )
            with stream:  # leaving this block, for whatever reason, closes the connection
                reply = _read(stream, text, thinking, calls, started, still_wanted)
        except openai.APIStatusError as error:
            problem = _for_status(error.status_code)
        except openai.APIError:  # no connection, a long silence, or an error part-way
            problem = ModelUnavailable("the answer did not arrive in full")
        except ModelUnavailable as error:  # from _read: cut off, or kept waiting
            problem = error
        if reply is None:
            if text or thinking or calls:  # these pieces are billed: asking again would pay twice
                raise ModelRefused(Failure.MODEL_UNAVAILABLE)
            raise problem or ModelUnavailable("no answer from the model")
        return reply


def _to_deepseek(message: dict[str, Any], *, with_tools: bool) -> dict[str, Any]:
    """One of our messages in DeepSeek's words."""
    if message["role"] == "tool":
        # DeepSeek has no field that says a call failed, so the text has to.
        content = f"Error: {message['content']}" if message["is_error"] else message["content"]
        return {"role": "tool", "tool_call_id": message["call_id"], "content": content}

    turn = {"role": message["role"], "content": message["content"]}
    if message["role"] == "assistant" and (with_tools or "reasoning" in message):
        # With tools in the request, DeepSeek asks for the thinking of every earlier reply.
        turn["reasoning_content"] = message.get("reasoning", "")
    if "tool_calls" in message:
        turn["tool_calls"] = [
            {
                "id": call["id"],
                "type": "function",
                "function": {"name": call["name"], "arguments": call["arguments"]},
            }
            for call in message["tool_calls"]
        ]
    return turn


def _read(
    chunks: Iterable[ChatCompletionChunk],
    text_parts: list[str],
    reasoning_parts: list[str],
    calls: dict[int, ToolCall],
    started: float,
    still_wanted: Callable[[], bool] | None,
) -> ModelReply:
    """Put the answer together piece by piece. It lives only in this call: nothing is stored
    until the whole answer is here. The caller passes the collections in, so that after a failure
    it can tell whether any output had arrived."""
    finish_reason: str | None = None
    usage: object = None
    last_check = started

    for chunk in chunks:
        if chunk.usage is not None:
            usage = chunk.usage
        if chunk.choices:
            choice = chunk.choices[0]
            if choice.delta.content:
                text_parts.append(choice.delta.content)
            for piece in choice.delta.tool_calls or []:
                _add_call_piece(calls, piece)
            # Thinking mode is on by default.
            reasoning = getattr(choice.delta, "reasoning_content", None)
            if reasoning:
                reasoning_parts.append(reasoning)
            if choice.finish_reason:
                finish_reason = choice.finish_reason
        if finish_reason is not None:
            continue  # the answer is complete: too late to give up on it

        now = time.monotonic()
        if now - started > TOTAL_SECONDS:
            if not text_parts and not reasoning_parts and not calls:
                raise ModelUnavailable("the model kept us waiting too long")
            raise ModelRefused(Failure.REPLY_TOO_LONG)  # a second try would cost the same again
        if still_wanted is not None and now - last_check >= CHECK_SECONDS:
            last_check = now
            if not still_wanted():
                raise Superseded

    if finish_reason is None or finish_reason in CUT_OFF:
        raise ModelUnavailable("the model stopped before the end of its answer")
    reply = ModelReply(
        text="".join(text_parts),
        reasoning="".join(reasoning_parts),
        finish_reason=finish_reason,
        usage=_usage(usage),
    )
    if calls:
        reply["tool_calls"] = [calls[index] for index in sorted(calls)]
    return reply


def _add_call_piece(calls: dict[int, ToolCall], piece: ChoiceDeltaToolCall) -> None:
    """A call comes in pieces too: its id and name first, then its arguments bit by bit. `index`
    says which call a piece belongs to."""
    call = calls.setdefault(piece.index, ToolCall(id="", name="", arguments=""))
    if piece.id:
        call["id"] = piece.id
    if piece.function and piece.function.name:
        call["name"] = piece.function.name
    if piece.function and piece.function.arguments:
        call["arguments"] += piece.function.arguments


def _for_status(status: int) -> Exception:
    if status in REFUSALS:
        return ModelRefused(REFUSALS[status])
    if status in BUSY or status >= 500:
        return ModelUnavailable(f"the model answered {status}")
    return ModelRefused(Failure.MODEL_REFUSED)


def _usage(usage: object) -> Usage:
    """DeepSeek adds cache and thinking figures to the usual OpenAI ones."""
    details = getattr(usage, "completion_tokens_details", None)
    return Usage(
        prompt_tokens=getattr(usage, "prompt_tokens", 0) or 0,
        cache_hit_tokens=getattr(usage, "prompt_cache_hit_tokens", 0) or 0,
        completion_tokens=getattr(usage, "completion_tokens", 0) or 0,
        reasoning_tokens=getattr(details, "reasoning_tokens", 0) or 0,
    )
