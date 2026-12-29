from collections.abc import Callable
from typing import cast

import openai
from openai import OpenAI
from openai.types.chat import ChatCompletionMessageParam

from gmap.domain.run import Failure, ModelReply, Usage
from gmap.ports.agent_ports import ModelRefused, ModelUnavailable

BASE_URL = "https://api.deepseek.com"
# A long answer or a summary of a very long chat can take minutes. The Lambda running the call
# lasts 15 minutes, so this leaves room for the work around it.
TIMEOUT_SECONDS = 600

REFUSALS = {401: Failure.BAD_KEY, 402: Failure.NO_BALANCE}
BUSY = {408, 429}


class DeepSeekModel:
    def __init__(self, load_key: Callable[[], str], model: str) -> None:
        self._load_key = load_key  # called only inside a step, and the result is never kept
        self._model = model

    def complete(self, messages: list[dict[str, str]], *, max_tokens: int) -> ModelReply:
        try:
            key = self._load_key()
        except LookupError:
            raise ModelRefused(Failure.NO_KEY) from None
        client = OpenAI(api_key=key, base_url=BASE_URL, timeout=TIMEOUT_SECONDS, max_retries=0)
        # The errors are raised after the `except` blocks, so that nothing the vendor sent back
        # (it could echo a key) rides along as __cause__ or __context__.
        problem: Exception | None = None
        response = None
        try:
            response = client.chat.completions.create(
                model=self._model,
                messages=cast("list[ChatCompletionMessageParam]", messages),
                max_tokens=max_tokens,
            )
        except openai.APIStatusError as error:
            problem = _for_status(error.status_code)
        except openai.APIConnectionError:  # includes timeouts
            problem = ModelUnavailable("could not reach the model")
        if response is None:
            raise problem or ModelUnavailable("no answer from the model")

        choice = response.choices[0]
        if choice.finish_reason == "insufficient_system_resource":
            raise ModelUnavailable("the model ran out of capacity")
        message = choice.message
        return ModelReply(
            text=message.content or "",
            # Thinking mode is on by default. Without tools it is never sent back, but it is kept.
            reasoning=getattr(message, "reasoning_content", None) or "",
            finish_reason=choice.finish_reason,
            usage=_usage(response.usage),
        )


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
