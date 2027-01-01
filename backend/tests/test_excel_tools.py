"""The four file tools, with real workbooks and a store in memory."""

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from gmap.adapters.excel import ExcelWorkbooks
from gmap.domain.command_handlers.tools import excel_tools
from gmap.domain.command_handlers.tools.toolbox import ToolContext
from gmap.domain.exceptions.agent_exceptions import StoreUnavailable, ToolFailed
from gmap.domain.model.run import Run
from tests.fakes import FakeChatStore, FakeFileStore

NOW = datetime(2027, 1, 1, 3, 0, tzinfo=UTC)
RUN = "r-0198f0c4b2aa1122334455"
FIRST = "f-0198f0c4b2aa1122334455-0000000002-00"
SHEETS = [{"name": "Budget", "rows": [["Item", "Cost"], ["Rent", 2100]]}]


class Files:
    """The tools of one run, called as the loop calls them."""

    def __init__(self, store: FakeFileStore | None = None, **owner: Any) -> None:
        self.store = store or FakeFileStore()
        self.run = Run(**{**FakeChatStore([("user", "hi", 1)], run_id=RUN).run, **owner})
        made = excel_tools.excel_tools(self.store, ExcelWorkbooks(), lambda: NOW)
        self.tools = {tool.spec["name"]: tool for tool in made}

    def call(self, tool: str, seq: int = 2, index: int = 0, **arguments: Any) -> str:
        return self.tools[tool].run(arguments, ToolContext(self.run, seq, index))

    def rows(self, file_id: str) -> list:
        return json.loads(self.call("read_excel", file_id=file_id))["rows"]


def test_the_tools_are_the_four_the_model_is_told_about():
    assert list(Files().tools) == ["create_excel", "list_files", "read_excel", "edit_excel"]


def test_a_new_file_is_saved_for_the_owner_of_the_run():
    files = Files()
    told = files.call("create_excel", name="Budget", sheets=SHEETS)
    record = files.store.find("user-1", "personal", FIRST)
    assert (record["name"], record["created_at"]) == ("Budget.xlsx", "2027-01-01T03:00:00.000Z")
    assert record["size"] == len(files.store.load("user-1", "personal", FIRST)[1]) > 0
    assert FIRST in told and "Budget.xlsx" in told and "2 rows x 2 columns" in told
    assert "edited_from" not in record


def test_running_the_same_call_twice_leaves_one_file():
    files = Files()
    for _ in range(2):
        files.call("create_excel", name="Budget", sheets=SHEETS)
    assert list(files.store.files) == [("user-1", "personal", FIRST)]


def test_an_edit_makes_a_new_file_and_leaves_the_first_as_it_was():
    files = Files()
    files.call("create_excel", name="Budget", sheets=SHEETS)
    before = files.store.load("user-1", "personal", FIRST)
    told = files.call(
        "edit_excel",
        seq=4,
        file_id=FIRST,
        changes=[{"sheet": "Budget", "cell": "B2", "value": 2200}],
        append=[{"sheet": "Budget", "rows": [["Food", 600]]}],
    )
    second = "f-0198f0c4b2aa1122334455-0000000004-00"
    assert second in told and FIRST in told and "changed 1 cell" in told
    assert files.store.load("user-1", "personal", FIRST) == before
    assert files.store.find("user-1", "personal", second).get("edited_from") == FIRST
    assert files.store.find("user-1", "personal", second)["name"] == "Budget.xlsx"
    assert files.rows(second) == [["Item", "Cost"], ["Rent", 2200], ["Food", 600]]
    assert files.rows(FIRST) == [["Item", "Cost"], ["Rent", 2100]]


def test_an_edit_can_only_rename():
    files = Files()
    files.call("create_excel", name="Budget", sheets=SHEETS)
    told = files.call("edit_excel", seq=4, file_id=FIRST, name="预算")
    assert "预算.xlsx" in told
    assert files.store.newest("user-1", "personal", 1)[0]["name"] == "预算.xlsx"


def test_an_edit_that_asks_for_nothing_makes_no_file():
    files = Files()
    files.call("create_excel", name="Budget", sheets=SHEETS)
    with pytest.raises(ToolFailed, match="changes"):
        files.call("edit_excel", seq=4, file_id=FIRST, changes=[])
    assert files.store.saves == 1


def test_reading_gives_the_sheet_names_and_the_values_asked_for():
    files = Files()
    sheets = [*SHEETS, {"name": "Notes", "rows": [["=kept as text", {"formula": "=Budget!B2"}]]}]
    files.call("create_excel", name="Budget", sheets=sheets)
    whole = json.loads(files.call("read_excel", file_id=FIRST))
    assert [s["name"] for s in whole["sheets"]] == ["Budget", "Notes"]
    assert (whole["sheet"], whole["range"]) == ("Budget", "A1:B2")
    assert "more" not in whole
    notes = json.loads(files.call("read_excel", file_id=FIRST, sheet="notes", range="A1:B1"))
    assert notes["rows"] == [["=kept as text", {"formula": "=Budget!B2"}]]


def test_a_read_that_stops_early_says_there_is_more():
    files = Files()
    files.call("create_excel", name="Big", sheets=[{"name": "S", "rows": [["x"] * 10] * 300}])
    got = json.loads(files.call("read_excel", file_id=FIRST))
    assert got["range"] == "A1:J200"
    assert "300 rows" in got["more"]


def test_the_list_is_newest_first_and_shows_what_came_from_what():
    files = Files()
    assert "no files" in files.call("list_files")
    files.call("create_excel", name="Budget", sheets=SHEETS)
    files.call("edit_excel", seq=4, file_id=FIRST, name="Budget 2")
    listed = files.call("list_files").splitlines()
    assert "Budget 2.xlsx" in listed[0] and f"edited from {FIRST}" in listed[0]
    assert "Budget.xlsx" in listed[1] and "2027-01-01" in listed[1]


@pytest.mark.parametrize("owner", [{"user_id": "someone-else"}, {"space_id": "a-company"}])
def test_a_file_of_another_user_or_workspace_does_not_exist(owner):
    mine = Files()
    mine.call("create_excel", name="Budget", sheets=SHEETS)
    other = Files(mine.store, **owner)
    assert "no files" in other.call("list_files")
    asked: list[tuple[str, dict[str, Any]]] = [("read_excel", {}), ("edit_excel", {"name": "s"})]
    for tool, arguments in asked:
        with pytest.raises(ToolFailed, match="no file with that id"):
            other.call(tool, seq=4, file_id=FIRST, **arguments)
    assert mine.store.saves == 1


@pytest.mark.parametrize("file_id", [None, 7, "", "Budget.xlsx", "f-../../x"])
def test_something_that_is_not_a_file_id_is_not_looked_up(file_id):
    with pytest.raises(ToolFailed, match="no file with that id"):
        Files().call("read_excel", file_id=file_id)


@pytest.mark.parametrize(
    ("tool", "arguments", "said"),
    [
        ("create_excel", {"sheets": SHEETS}, "name"),
        ("create_excel", {"name": "a", "sheets": []}, "sheets"),
        ("create_excel", {"name": "a", "sheets": [{"name": "S", "rows": [["\x00"]]}]}, "store"),
    ],
)
def test_what_is_wrong_with_a_request_reaches_the_model(tool, arguments, said):
    files = Files()
    with pytest.raises(ToolFailed, match=said):
        files.call(tool, **arguments)
    assert files.store.saves == 0


def test_a_file_that_would_be_too_large_is_not_saved(monkeypatch):
    monkeypatch.setattr(excel_tools, "MAX_FILE_BYTES", 100)
    files = Files()
    with pytest.raises(ToolFailed, match="too large"):
        files.call("create_excel", name="Budget", sheets=SHEETS)
    assert files.store.saves == 0


def test_a_store_that_fails_for_the_moment_is_not_the_models_problem():
    files = Files(FakeFileStore(failures=1))
    with pytest.raises(StoreUnavailable):
        files.call("create_excel", name="Budget", sheets=SHEETS)
