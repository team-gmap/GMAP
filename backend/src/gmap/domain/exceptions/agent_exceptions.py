from gmap.domain.model.run import Failure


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


class ToolFailed(Exception):
    """A tool could not do what was asked. The message is written for the model to read, so it
    says what to change and holds nothing private."""


class StepFailed(Exception):
    """A step ran out of retries. `error_type` is the class name of what it last raised."""

    def __init__(self, name: str, error_type: str) -> None:
        super().__init__(f"step {name} failed: {error_type}")
        self.name = name
        self.error_type = error_type
