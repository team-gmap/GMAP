"""The files the agent made: the bytes in a private S3 bucket, a record of each in the table.

    table   pk = USER#<sub>#SPACE#<space>   sk = FILE#<file_id>
    bucket  users/<sub>/spaces/<space>/files/<file_id>.xlsx

Both keys are built from the owner and the id, so nothing outside the owner's own space can be
reached. A record is read under the owner's partition before its object is touched, and written
only after the object is there. The file's name is never part of a key.
"""

import inspect
import json
import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any
from urllib.parse import quote

from botocore.exceptions import ClientError, ConnectionError, HTTPClientError

from gmap.adapters.dynamo_chats import PASSING_ERRORS, owner_key
from gmap.domain.exceptions.agent_exceptions import StoreUnavailable
from gmap.domain.model.file import FileRecord, run_prefix

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PASSING = PASSING_ERRORS | {"InternalError", "SlowDown", "RequestTimeout"}  # S3's own names


def s3_client(region: str | None) -> Any:
    """Set up so that a download link names the region's own host and is signed with SigV4: with
    boto3's defaults it came out with the old signature and the global host."""
    import boto3
    from botocore.config import Config

    config = Config(
        signature_version="s3v4",
        s3={"addressing_style": "virtual"},
        connect_timeout=2,
        read_timeout=10,
        retries={"mode": "standard", "total_max_attempts": 3},
    )
    return boto3.client("s3", region_name=region, config=config)


def file_sk(file_id: str) -> str:
    return f"FILE#{file_id}"


def object_key(user_id: str, space_id: str, file_id: str) -> str:
    return f"users/{user_id}/spaces/{space_id}/files/{file_id}.xlsx"


@contextmanager
def _passing_errors() -> Iterator[None]:
    try:
        yield
    except ClientError as error:
        if error.response["Error"]["Code"] not in PASSING:
            raise
        raise StoreUnavailable(error.response["Error"]["Code"]) from None
    except (ConnectionError, HTTPClientError) as error:  # no connection, or no reply in time
        raise StoreUnavailable(type(error).__name__) from None


def _translated[T](cls: type[T]) -> type[T]:
    for name, method in list(vars(cls).items()):
        if not name.startswith("_") and inspect.isfunction(method):
            setattr(cls, name, _passing_errors()(method))
    return cls


def _record_from(item: Mapping[str, Any]) -> FileRecord:
    record = FileRecord(
        file_id=item["file_id"],
        name=item["name"],
        size=int(item["size"]),
        created_at=item["created_at"],
    )
    if "edited_from" in item:
        record["edited_from"] = item["edited_from"]
    return record


@_translated
class StoredFiles:
    """A FileStore and a FileApi. Every public method raises StoreUnavailable for a failure that
    may pass."""

    def __init__(self, table: Any, s3: Any, bucket: str) -> None:
        self._table, self._s3, self._bucket = table, s3, bucket

    def save(self, user_id: str, space_id: str, record: FileRecord, data: bytes) -> None:
        self._s3.put_object(
            Bucket=self._bucket,
            Key=object_key(user_id, space_id, record["file_id"]),
            Body=data,
            ContentType=XLSX_TYPE,
        )
        self._table.put_item(
            Item={
                "pk": owner_key(user_id, space_id),
                "sk": file_sk(record["file_id"]),
                **record,
            }
        )
        # The id and size only: a file's name and content are the user's own.
        saved = {"event": "file_saved", "file_id": record["file_id"], "bytes": record["size"]}
        logger.info(json.dumps(saved))

    def find(self, user_id: str, space_id: str, file_id: str) -> FileRecord:
        item = self._table.get_item(
            Key={"pk": owner_key(user_id, space_id), "sk": file_sk(file_id)}, ConsistentRead=True
        ).get("Item")
        if not item:
            raise LookupError("no such file")
        return _record_from(item)

    def load(self, user_id: str, space_id: str, file_id: str) -> tuple[FileRecord, bytes]:
        record = self.find(user_id, space_id, file_id)
        stored = self._s3.get_object(
            Bucket=self._bucket, Key=object_key(user_id, space_id, record["file_id"])
        )
        return record, stored["Body"].read()

    def newest(
        self, user_id: str, space_id: str, limit: int, run_id: str | None = None
    ) -> list[FileRecord]:
        page = self._table.query(
            KeyConditionExpression="#pk = :pk AND begins_with(#sk, :prefix)",
            ExpressionAttributeNames={"#pk": "pk", "#sk": "sk"},
            ExpressionAttributeValues={
                ":pk": owner_key(user_id, space_id),
                ":prefix": file_sk(run_prefix(run_id) if run_id else "f-"),
            },
            ScanIndexForward=False,
            ConsistentRead=True,
            Limit=limit,
        )
        return [_record_from(item) for item in page["Items"]]

    def download_url(self, user_id: str, space_id: str, file_id: str, seconds: int) -> str:
        record = self.find(user_id, space_id, file_id)
        # The plain name is for old clients; the encoded one carries any language.
        disposition = (
            f"attachment; filename=\"file.xlsx\"; filename*=UTF-8''{quote(record['name'], safe='')}"
        )
        return self._s3.generate_presigned_url(
            "get_object",
            Params={
                "Bucket": self._bucket,
                "Key": object_key(user_id, space_id, record["file_id"]),
                "ResponseContentDisposition": disposition,
                "ResponseContentType": XLSX_TYPE,
            },
            ExpiresIn=seconds,
        )
