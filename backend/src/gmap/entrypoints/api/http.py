"""What every API handler needs: who is asking, the body, the reply.

API Gateway checks the Cognito token before it calls us and passes the verified claims along.
`verified_user` is the only place a user id is read, and it never looks at the body or the path.

Every error is RFC 9457 Problem Details plus a `code` for programs, the same shape API Gateway
uses for its own errors (infra/api-gateway-rest.tf), so a client reads one format.
"""

import json
from typing import Any

JSON = {"Content-Type": "application/json"}
PROBLEM = {"Content-Type": "application/problem+json"}
TITLES = {
    400: "Bad Request",
    401: "Unauthorized",
    404: "Not Found",
    409: "Conflict",
    500: "Internal Server Error",
}


def reply(status: int, body: Any = None) -> dict[str, Any]:
    response: dict[str, Any] = {"statusCode": status, "headers": JSON}
    if body is not None:
        response["body"] = json.dumps(body)
    return response


def problem(status: int, code: str, detail: str) -> dict[str, Any]:
    body = {
        "type": "about:blank",
        "title": TITLES[status],
        "status": status,
        "detail": detail,
        "code": code,
    }
    return {"statusCode": status, "headers": PROBLEM, "body": json.dumps(body)}


def unauthorised() -> dict[str, Any]:
    return problem(401, "UNAUTHORIZED", "Sign in first.")


def not_found() -> dict[str, Any]:
    """Also the answer for someone else's data: they must not learn it exists."""
    return problem(404, "NOT_FOUND", "There is nothing here.")


def bad_request(detail: str, code: str = "BAD_REQUEST_BODY") -> dict[str, Any]:
    return problem(400, code, detail)


def verified_user(event: dict[str, Any]) -> str | None:
    claims = ((event.get("requestContext") or {}).get("authorizer") or {}).get("claims") or {}
    sub = claims.get("sub")
    return sub if isinstance(sub, str) and sub else None


def json_object(event: dict[str, Any]) -> dict[str, Any] | None:
    try:
        body = json.loads(event.get("body") or "")
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def int_param(params: dict[str, str], name: str, default: int, low: int, high: int) -> int | None:
    """The value, kept to `high`; the default if absent; None if it is not a number >= `low`."""
    if name not in params:
        return default
    try:
        value = int(params[name])
    except ValueError:
        return None
    return None if value < low else min(value, high)


def aws_config() -> Any:
    from botocore.config import Config

    # Every call has a timeout: a Lambda that waits on a dead connection is billed for it.
    return Config(
        connect_timeout=2, read_timeout=10, retries={"mode": "standard", "total_max_attempts": 3}
    )
