"""The tool that tells the time."""

from collections.abc import Callable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from gmap.domain.command_handlers.tools.toolbox import Tool, ToolContext
from gmap.domain.exceptions.agent_exceptions import ToolFailed
from gmap.domain.model.tool import ToolSpec


def current_time_tool(now: Callable[[], datetime]) -> Tool:
    def current_time(arguments: dict[str, Any], context: ToolContext) -> str:
        name = arguments.get("timezone")
        if not isinstance(name, str) or not name:
            raise ToolFailed("`timezone` is required, as an IANA name such as Asia/Tokyo.")
        try:
            zone = ZoneInfo(name)
        except ZoneInfoNotFoundError, ValueError, OSError:  # unknown, malformed, or a folder
            raise ToolFailed(
                "That time zone is not known. Use an IANA name such as Asia/Tokyo."
            ) from None
        local = now().astimezone(zone)
        return local.strftime(f"%Y-%m-%d %H:%M:%S, %A, {name} (UTC%:z)")

    return Tool(
        spec=ToolSpec(
            name="get_current_time",
            description=(
                "Get the current date, time and weekday in one time zone. Use it whenever the "
                "answer depends on what time it is now. For several places, call it once for each."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "timezone": {
                        "type": "string",
                        "description": "IANA time zone name, for example Asia/Tokyo or UTC.",
                    }
                },
                "required": ["timezone"],
            },
        ),
        run=current_time,
    )
