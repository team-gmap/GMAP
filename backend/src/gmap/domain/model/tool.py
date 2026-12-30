"""What a tool looks like, and what goes back and forth when the model uses one.

Our own shapes, the same for every provider: an adapter turns them into its provider's format.
Plain dicts, so they can be stored and checkpointed as they are.
"""

from typing import Any, TypedDict


class ToolSpec(TypedDict):
    """What the model is told about a tool."""

    name: str
    description: str  # when to use it and what it gives back: the model chooses by this
    parameters: dict[str, Any]  # JSON Schema of the arguments


class ToolCall(TypedDict):
    """The model asking for a tool. One reply can hold several."""

    id: str  # made up by the provider; the result has to carry the same one
    name: str  # what the model wrote: it may not be a tool we have
    arguments: str  # JSON as the model wrote it: it may not parse, and is sent back unchanged


class ToolResult(TypedDict):
    """What came of one call. A failure is a result too: the model reads it and decides."""

    call_id: str
    content: str
    is_error: bool
    tokens: int  # what it costs in later requests
