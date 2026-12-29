from collections.abc import Callable
from typing import Any, Protocol

from gmap.domain.run import Failure, ModelReply


class Transient(Exception):
    """A failure that is worth trying again: the same call may well work in a moment."""


class ModelUnavailable(Transient):
    """Timeout, rate limit, server error or no connection."""


class ModelRefused(Exception):
    """The model vendor said no, and asking again will not help."""

    def __init__(self, code: Failure) -> None:
        super().__init__(code.value)
        self.code = code


class Superseded(Exception):
    """Another run holds the chat now, so this one must not write to it."""


class StepFailed(Exception):
    """A step ran out of retries. `error_type` is the class name of what it last raised."""

    def __init__(self, name: str, error_type: str) -> None:
        super().__init__(f"step {name} failed: {error_type}")
        self.name = name
        self.error_type = error_type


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
