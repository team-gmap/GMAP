"""PUT /v1/settings/model-key: save the user's own model key, encrypted, for their runs to use."""

import os
import re
from dataclasses import dataclass
from functools import cache
from typing import Any, Protocol

from gmap.entrypoints.api.http import (
    aws_config,
    bad_request,
    json_object,
    reply,
    unauthorised,
    verified_user,
)

# Printable ASCII with no spaces. DeepSeek keys look like sk-... and are well inside this.
KEY_SHAPE = re.compile(r"[\x21-\x7e]{8,400}")


class Vault(Protocol):
    def save(self, owner: str, provider: str, secret: str) -> None: ...


@dataclass(frozen=True)
class Deps:
    vault: Vault


@cache
def deps() -> Deps:
    import boto3

    from gmap.adapters.secrets import SecretVault

    aws = aws_config()
    dynamodb: Any = boto3.resource("dynamodb", config=aws)  # no type stubs
    table = dynamodb.Table(os.environ["TABLE_NAME"])
    return Deps(SecretVault(table, boto3.client("kms", config=aws), os.environ["KMS_KEY_ID"]))


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    user_id = verified_user(event)
    if user_id is None:
        return unauthorised()
    body = json_object(event) or {}
    key = body.get("key")
    if body.get("provider") != "deepseek":
        return bad_request('The only provider so far is "deepseek".', "INVALID_KEY")
    if not isinstance(key, str) or not KEY_SHAPE.fullmatch(key):
        return bad_request("That does not look like an API key.", "INVALID_KEY")
    # Nothing here logs the body, and the reply does not repeat the key.
    deps().vault.save(f"USER#{user_id}", "deepseek", key)
    return reply(204)
