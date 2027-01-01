"""The S3 and DynamoDB adapter for files, against moto."""

from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qs, urlsplit

import boto3
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from moto import mock_aws

from gmap.adapters.stored_files import StoredFiles, s3_client
from gmap.domain.exceptions.agent_exceptions import StoreUnavailable
from gmap.domain.model.file import FileRecord, file_id_for

REGION = "ap-southeast-2"
BUCKET = "gmap-test-files"
RUN = "r-0198f0c4b2aa1122334455"
LATER_RUN = "r-0198f0c4b2bb1122334455"


def record(file_id: str, name: str = "Budget.xlsx", **more: Any) -> FileRecord:
    return FileRecord(
        file_id=file_id, name=name, size=3, created_at="2027-01-01T03:00:00.000Z", **more
    )


@pytest.fixture
def aws(monkeypatch) -> Iterator[tuple[Any, Any]]:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    with mock_aws():
        dynamodb: Any = boto3.resource("dynamodb", region_name=REGION)  # no type stubs
        table = dynamodb.create_table(
            TableName="gmap",
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        s3 = s3_client(REGION)
        s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION})
        yield table, s3


@pytest.fixture
def files(aws) -> StoredFiles:
    return StoredFiles(aws[0], aws[1], BUCKET)


def keys(s3: Any) -> list[str]:
    return [o["Key"] for o in s3.list_objects_v2(Bucket=BUCKET).get("Contents", [])]


def test_a_saved_file_can_be_found_and_loaded_again(files, aws):
    file_id = file_id_for(RUN, 2, 0)
    saved = record(file_id, "预算.xlsx", edited_from=file_id_for(RUN, 1, 0))
    files.save("alice", "personal", saved, b"abc")
    assert files.find("alice", "personal", file_id) == saved
    assert files.load("alice", "personal", file_id) == (saved, b"abc")
    # The owner is in both keys, and the file's name is in neither.
    assert keys(aws[1]) == [f"users/alice/spaces/personal/files/{file_id}.xlsx"]
    items = aws[0].scan()["Items"]
    assert [(i["pk"], i["sk"]) for i in items] == [("USER#alice#SPACE#personal", f"FILE#{file_id}")]


def test_saving_the_same_file_again_leaves_one(files, aws):
    file_id = file_id_for(RUN, 2, 0)
    for _ in range(2):
        files.save("alice", "personal", record(file_id), b"abc")
    assert len(keys(aws[1])) == 1
    assert len(files.newest("alice", "personal", 10)) == 1


@pytest.mark.parametrize(
    ("user", "space"), [("bob", "personal"), ("alice", "a-company"), ("alice#SPACE#", "personal")]
)
def test_another_owner_or_workspace_finds_nothing(files, user, space):
    file_id = file_id_for(RUN, 2, 0)
    files.save("alice", "personal", record(file_id), b"abc")
    for look in (files.find, files.load):
        with pytest.raises(LookupError):
            look(user, space, file_id)
    with pytest.raises(LookupError):
        files.download_url(user, space, file_id, 300)
    assert files.newest(user, space, 10) == []


def test_the_list_is_newest_first_and_can_be_kept_to_one_run(files):
    ids = [file_id_for(RUN, 2, 0), file_id_for(RUN, 4, 0), file_id_for(LATER_RUN, 2, 0)]
    for file_id in ids:
        files.save("alice", "personal", record(file_id), b"abc")
    listed = [r["file_id"] for r in files.newest("alice", "personal", 10)]
    assert listed == list(reversed(ids))
    assert len(files.newest("alice", "personal", 2)) == 2
    of_run = [r["file_id"] for r in files.newest("alice", "personal", 10, run_id=RUN)]
    assert of_run == [ids[1], ids[0]]


def test_the_link_is_for_the_sydney_host_signed_the_new_way_and_keeps_a_chinese_name(files):
    file_id = file_id_for(RUN, 2, 0)
    files.save("alice", "personal", record(file_id, '预算 "2027".xlsx'), b"abc")
    url = urlsplit(files.download_url("alice", "personal", file_id, 300))
    query = parse_qs(url.query)
    assert url.netloc == f"{BUCKET}.s3.{REGION}.amazonaws.com"
    assert url.path == f"/users/alice/spaces/personal/files/{file_id}.xlsx"
    assert query["X-Amz-Algorithm"] == ["AWS4-HMAC-SHA256"]
    assert query["X-Amz-Expires"] == ["300"]
    assert query["response-content-disposition"] == [
        "attachment; filename=\"file.xlsx\"; filename*=UTF-8''%E9%A2%84%E7%AE%97%20%222027%22.xlsx"
    ]


def fail_with(code: str, status: int = 503):
    def call(*args: Any, **kwargs: Any) -> None:
        error = {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}
        raise ClientError(error, "PutObject")  # type: ignore[arg-type]

    return call


@pytest.mark.parametrize("code", ["SlowDown", "InternalError", "ServiceUnavailable"])
def test_a_storage_failure_that_may_pass_says_so(files, aws, monkeypatch, code):
    monkeypatch.setattr(aws[1], "put_object", fail_with(code))
    with pytest.raises(StoreUnavailable):
        files.save("alice", "personal", record(file_id_for(RUN, 2, 0)), b"abc")


def test_a_lost_connection_may_pass_too(files, aws, monkeypatch):
    def unreachable(*args: Any, **kwargs: Any) -> None:
        raise EndpointConnectionError(endpoint_url="https://s3.invalid")

    monkeypatch.setattr(aws[1], "put_object", unreachable)
    with pytest.raises(StoreUnavailable):
        files.save("alice", "personal", record(file_id_for(RUN, 2, 0)), b"abc")


def test_a_refusal_is_not_taken_for_a_passing_failure(files, aws, monkeypatch):
    monkeypatch.setattr(aws[1], "put_object", fail_with("AccessDenied", 403))
    with pytest.raises(ClientError):
        files.save("alice", "personal", record(file_id_for(RUN, 2, 0)), b"abc")


def test_the_record_is_written_only_once_the_file_is_there(files, aws, monkeypatch):
    file_id = file_id_for(RUN, 2, 0)
    monkeypatch.setattr(aws[0], "put_item", fail_with("ThrottlingException", 400))
    with pytest.raises(StoreUnavailable):
        files.save("alice", "personal", record(file_id), b"abc")
    assert len(keys(aws[1])) == 1  # an object nobody can see
    assert files.newest("alice", "personal", 10) == []
    monkeypatch.undo()
    files.save("alice", "personal", record(file_id), b"abc")  # the repeat mends it
    assert files.load("alice", "personal", file_id)[1] == b"abc"
