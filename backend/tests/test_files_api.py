"""The two file endpoints, with the store in memory."""

import logging

import pytest

from gmap.domain.model.file import FileRecord, file_id_for
from gmap.entrypoints.api import files as files_handler
from tests.fakes import FakeFileStore
from tests.test_handlers import ALICE, answer, event

RUN = "r-0198f0c4b2aa1122334455"
OLDER = file_id_for(RUN, 2, 0)
NEWER = file_id_for(RUN, 4, 0)


@pytest.fixture
def store(monkeypatch) -> FakeFileStore:
    store = FakeFileStore()
    for file_id, extra in ((OLDER, {}), (NEWER, {"edited_from": OLDER})):
        record = FileRecord(
            file_id=file_id, name="预算.xlsx", size=3, created_at="2027-01-01T03:00:00.000Z"
        )
        record.update(extra)  # type: ignore[typeddict-item]
        store.save(ALICE, "personal", record, b"abc")
    monkeypatch.setattr(files_handler, "deps", lambda: files_handler.Deps(store))
    return store


def listed(**how) -> tuple[int, dict]:
    return answer(files_handler.handler(event("GET", "/v1/files", **how), None))


def download(file_id: str, **how) -> tuple[int, dict]:
    request = event("GET", "/v1/files/{file_id}/download", path={"file_id": file_id}, **how)
    return answer(files_handler.handler(request, None))


def test_the_users_files_are_listed_newest_first(store):
    status, body = listed()
    assert status == 200
    assert body["files"] == [
        {
            "file_id": NEWER,
            "name": "预算.xlsx",
            "size": 3,
            "created_at": "2027-01-01T03:00:00.000Z",
            "edited_from": OLDER,
        },
        {
            "file_id": OLDER,
            "name": "预算.xlsx",
            "size": 3,
            "created_at": "2027-01-01T03:00:00.000Z",
        },
    ]


def test_the_list_can_be_kept_to_one_run(store):
    assert len(listed(query={"run_id": RUN})[1]["files"]) == 2
    other = "r-0198f0c4b2bb1122334455"
    assert listed(query={"run_id": other}) == (200, {"files": []})


def test_a_run_id_that_is_not_one_is_refused(store):
    status, body = listed(query={"run_id": "f-"})
    assert (status, body["code"]) == (400, "INVALID_PARAMETER")


def test_a_download_is_a_link_that_lasts_five_minutes(store, caplog):
    with caplog.at_level(logging.INFO):
        status, body = download(OLDER)
    assert status == 200
    assert body == {"url": f"https://files.invalid/{OLDER}?expires=300", "expires_in": 300}
    assert "https://" not in caplog.text and "预算" not in caplog.text  # no link, no name


@pytest.mark.parametrize("file_id", [file_id_for(RUN, 9, 0), "nonsense", "f-../.."])
def test_a_file_that_is_not_there_is_404(store, file_id):
    assert download(file_id)[0] == 404


def test_another_users_file_is_404_and_their_list_is_empty(store):
    assert download(OLDER, sub="bob")[0] == 404
    assert listed(sub="bob") == (200, {"files": []})


def test_nothing_is_given_without_a_verified_user(store):
    assert listed(sub=None)[0] == 401
    assert download(OLDER, sub=None)[0] == 401
