"""The files the agent made for the user.

GET /v1/files?run_id=               the newest, or those of one run
GET /v1/files/{file_id}/download    a link to one of them that works for five minutes
"""

import json
import logging
import os
from dataclasses import dataclass
from functools import cache
from typing import Any

from gmap.domain.model.file import LISTED_FILES, FileRecord, is_file_id
from gmap.domain.model.ids import is_run_id
from gmap.domain.model.run import PERSONAL_SPACE
from gmap.domain.ports.file_ports import FileApi
from gmap.entrypoints.api.http import (
    aws_config,
    bad_request,
    not_found,
    reply,
    unauthorised,
    verified_user,
)

LINK_SECONDS = 300

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


@dataclass(frozen=True)
class Deps:
    files: FileApi


@cache
def deps() -> Deps:
    import boto3

    from gmap.adapters.stored_files import StoredFiles, s3_client

    dynamodb: Any = boto3.resource("dynamodb", config=aws_config())  # no type stubs
    table = dynamodb.Table(os.environ["TABLE_NAME"])
    return Deps(StoredFiles(table, s3_client(None), os.environ["FILES_BUCKET"]))


def _view(record: FileRecord) -> dict[str, Any]:
    keep = ("file_id", "name", "size", "created_at", "edited_from")
    return {name: record[name] for name in keep if name in record}  # type: ignore[literal-required]


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    user_id = verified_user(event)
    if user_id is None:
        return unauthorised()
    files = deps().files

    match (event.get("httpMethod"), event.get("resource")):
        case ("GET", "/v1/files"):
            run_id = (event.get("queryStringParameters") or {}).get("run_id")
            if run_id is not None and not is_run_id(run_id):
                return bad_request("run_id has to be a run id.", "INVALID_PARAMETER")
            found = files.newest(user_id, PERSONAL_SPACE, LISTED_FILES, run_id)
            return reply(200, {"files": [_view(r) for r in found]})

        case ("GET", "/v1/files/{file_id}/download"):
            file_id = (event.get("pathParameters") or {}).get("file_id")
            if not is_file_id(file_id):
                return not_found()
            assert file_id is not None
            try:
                url = files.download_url(user_id, PERSONAL_SPACE, file_id, LINK_SECONDS)
            except LookupError:
                return not_found()
            # Never the link itself: whoever has it can download the file.
            logger.info(json.dumps({"event": "download_link", "file_id": file_id}))
            return reply(200, {"url": url, "expires_in": LINK_SECONDS})

    return not_found()
