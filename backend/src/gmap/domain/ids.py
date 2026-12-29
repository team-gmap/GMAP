"""Ids that sort by creation time, so a list of chats comes back newest first with no index."""

import re
import secrets
import time

CHAT_ID = re.compile(r"^c-[0-9a-f]{22}$")
RUN_ID = re.compile(r"^r-[0-9a-f]{22}$")


def new_id(prefix: str) -> str:
    """12 hex digits of milliseconds since 1970, then 10 random ones."""
    return f"{prefix}-{int(time.time() * 1000):012x}{secrets.token_hex(5)}"


def is_chat_id(value: object) -> bool:
    return isinstance(value, str) and CHAT_ID.fullmatch(value) is not None


def is_run_id(value: object) -> bool:
    return isinstance(value, str) and RUN_ID.fullmatch(value) is not None
