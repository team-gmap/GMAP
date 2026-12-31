from collections.abc import Callable, Sequence
from typing import Any, Protocol

from gmap.domain.model.run import ModelReply
from gmap.domain.model.tool import ToolSpec


class Model(Protocol):
    def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int,
        tools: Sequence[ToolSpec] = (),
        may_use_tools: bool = True,
        still_wanted: Callable[[], bool] | None = None,
    ) -> ModelReply:
        """`messages` are in our own field names, as api_messages builds them.

        `tools` are the ones the model may ask for. With may_use_tools=False it has to answer in
        words: the tools are still passed, because some providers want them whenever the messages
        hold tool calls.

        Raises ModelUnavailable (retry may help) or ModelRefused (do not ask again: it will
        not help, or output had already arrived and would be paid for twice).

        `still_wanted` is asked every few seconds while the answer comes in. Once it says no,
        the model is hung up on, what it wrote so far is dropped, and Superseded is raised.
        """
        ...


class Steps(Protocol):
    def run(
        self,
        name: str,
        fn: Callable[[], Any],
        *,
        retry: bool = False,
        patient: bool = False,
        paid: bool = False,
    ) -> Any:
        """Run fn once and save its result: a run that resumes gets the saved result back.

        Anything with a side effect or a changing value goes in a step. With retry=True a
        Transient failure is tried again (up to 3 attempts); anything else fails at once.
        patient=True tries a Transient failure for several minutes: only for a step that costs
        nothing to repeat.
        paid=True is for a step that calls the model: it retries like retry=True, but if the
        process dies inside it, it is not run again and fails instead.
        Raises StepFailed when the step does not succeed.
        """
        ...
