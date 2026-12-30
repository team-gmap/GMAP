from collections.abc import Callable
from typing import Any, Protocol

from gmap.domain.model.run import ModelReply


class Model(Protocol):
    def complete(
        self,
        messages: list[dict[str, str]],
        *,
        max_tokens: int,
        still_wanted: Callable[[], bool] | None = None,
    ) -> ModelReply:
        """Raises ModelUnavailable (retry may help) or ModelRefused (it will not).

        `still_wanted` is asked every few seconds while the answer comes in. Once it says no,
        the model is hung up on, what it wrote so far is dropped, and Superseded is raised.
        """
        ...


class Steps(Protocol):
    def run(self, name: str, fn: Callable[[], Any], *, retry: bool = False) -> Any:
        """Run fn once and save its result: a run that resumes gets the saved result back.

        Anything with a side effect or a changing value goes in a step. With retry=True a
        Transient failure is tried again (up to 3 attempts); anything else fails at once.
        Raises StepFailed when the step does not succeed.
        """
        ...
