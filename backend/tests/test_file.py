"""The checks on what the model asks for: names, cell values, formulas, limits and edits."""

import pytest

from gmap.adapters.excel import ExcelWorkbooks
from gmap.domain.model.file import (
    MAX_CELLS,
    MAX_COLUMNS,
    MAX_READ_CELLS,
    MAX_ROWS,
    MAX_SHEETS,
    MAX_TEXT_CHARS,
    FileProblem,
    Sheet,
    apply_edit,
    check_name,
    file_id_for,
    is_file_id,
    new_sheets,
    read_range,
    run_prefix,
)

PARTS = ExcelWorkbooks().formula_parts
RUN = "r-0198f0c4b2aa1122334455"


def made(*rows, name: str = "S") -> list[Sheet]:
    return new_sheets([{"name": name, "rows": list(rows)}], PARTS)


def edited(sheets: list[Sheet], **edit) -> list[Sheet]:
    return apply_edit(sheets, edit, PARTS)[0]


# --- ids and names -------------------------------------------------------------------------


def test_the_id_of_a_file_comes_from_the_call_that_made_it():
    file_id = file_id_for(RUN, 2, 0)
    assert file_id == "f-0198f0c4b2aa1122334455-0000000002-00"
    assert is_file_id(file_id)
    assert file_id.startswith(run_prefix(RUN))
    assert file_id_for(RUN, 2, 0) == file_id  # a repeat makes the same file, not a second one
    assert len({file_id, file_id_for(RUN, 2, 1), file_id_for(RUN, 3, 0)}) == 3


@pytest.mark.parametrize("value", [None, 5, "", "f-x", "c-0198f0c4b2aa1122334455", "../etc"])
def test_what_is_not_a_file_id_is_not_taken_for_one(value):
    assert not is_file_id(value)


@pytest.mark.parametrize(
    ("asked", "name"),
    [("Budget", "Budget.xlsx"), (" 预算 2027.XLSX ", "预算 2027.xlsx"), ("a.csv", "a.csv.xlsx")],
)
def test_a_file_name_ends_in_xlsx(asked, name):
    assert check_name(asked) == name


@pytest.mark.parametrize(
    "name", [None, 7, "", "   ", ".xlsx", "a/b", "a\\b", "a\nb", "half \ud83d", "n" * 101]
)
def test_a_name_that_cannot_be_a_file_name_is_refused(name):
    with pytest.raises(FileProblem, match="name"):
        check_name(name)


# --- cell values ---------------------------------------------------------------------------


def test_plain_values_formulas_and_dates_are_kept_as_given():
    row = ["=not a formula", 1, -2.5, True, None, {"formula": "=A1"}, {"date": "2027-01-31"}]
    assert made(row)[0]["rows"] == [row]


@pytest.mark.parametrize(
    "value",
    [
        float("nan"),
        float("inf"),
        10**400,
        "bell \x07",
        "half \ud83d",
        "not in xml \uffff",
        "x" * (MAX_TEXT_CHARS + 1),
        ["a", "list"],
        {"text": "hi"},
        {"formula": 1},
        {"formula": "=A1", "date": "2027-01-31"},
        {"date": "31/01/2027"},
        {"date": "2027-02-30"},
        {"date": "1899-12-31"},
    ],
)
def test_a_value_excel_could_not_hold_is_refused(value):
    with pytest.raises(FileProblem):
        made([value])


def test_the_longest_text_excel_takes_is_kept_whole():
    assert made(["x" * MAX_TEXT_CHARS])[0]["rows"][0][0] == "x" * MAX_TEXT_CHARS


# --- formulas ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "formula",
    [
        "=SUM(A1:A3)",
        "=sum($A$1:B2)+AVERAGE(A:A)/MIN(1:1)",
        '=IF(COUNTA(A1:A9)>0,"yes","no")',
        "=ROUND(MAX(A1,B1)*10%, 2) - COUNT(C1:C4)",
        "=-A1^2 & TRUE",
        "=IF(A1>1,,2)+(1+2)*3",
        "=SUM('My Sheet'!A1:A2, S!B1, 预算!C1)",
    ],
)
def test_the_allowed_formulas_pass(formula):
    sheets = new_sheets(
        [
            {"name": "S", "rows": [[{"formula": formula}]]},
            {"name": "My Sheet", "rows": []},
            {"name": "预算", "rows": []},
        ],
        PARTS,
    )
    assert sheets[0]["rows"][0][0] == {"formula": formula}


@pytest.mark.parametrize(
    "formula",
    [
        '=HYPERLINK("http://example.com","x")',
        '=WEBSERVICE("http://example.com")',
        "=INDIRECT(A1)",
        "=_xlfn.SUM(A1)",
        "=[Other.xlsx]S!A1",
        "=SUM('[1]S'!A1)",
        "=cmd|' /C calc'!A0",
        "=Missing!A1",
        "=SomeName+1",
        "=SUM({1,2})",
        "=#REF!",
        '="unfinished',
        "=SUM(A1",
        "=1+",
        "=A1 B1",
        "=SUM()",
        "=()",
        "=ROUND(A1)",
        "=IF(A1,1,2,3)",
        "=(1,2)",
        "=A1,B1",
        "=",
        "SUM(A1)",
        "=1+" + "1" * 9_000,
    ],
)
def test_anything_else_in_a_formula_is_refused(formula):
    with pytest.raises(FileProblem, match="ormula"):
        made([{"formula": formula}])


# --- sheets and size -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "name", [None, "", "a" * 32, "a[1]", "a:b", "a*b", "a?b", "a/b", "a\\b", "'a", "History"]
)
def test_a_sheet_name_excel_would_not_take_is_refused(name):
    with pytest.raises(FileProblem, match="sheet"):
        made(["x"], name=name)


def test_two_sheets_cannot_have_the_same_name_in_any_case():
    with pytest.raises(FileProblem, match="sheet"):
        new_sheets([{"name": "Jan", "rows": []}, {"name": "JAN", "rows": []}], PARTS)


@pytest.mark.parametrize(
    "sheets", [None, [], "S", [1], [{"name": "S"}], [{"name": "S", "rows": 1}]]
)
def test_a_request_without_proper_sheets_is_refused(sheets):
    with pytest.raises(FileProblem):
        new_sheets(sheets, PARTS)


@pytest.mark.parametrize(
    ("sheets", "limit"),
    [
        ([{"name": f"s{i}", "rows": []} for i in range(MAX_SHEETS + 1)], "20 sheets"),
        ([{"name": "S", "rows": [[]] * (MAX_ROWS + 1)}], "5,000 rows"),
        ([{"name": "S", "rows": [[1] * (MAX_COLUMNS + 1)]}], "50 columns"),
        (
            [{"name": "S", "rows": [[1] * MAX_COLUMNS] * (MAX_CELLS // MAX_COLUMNS + 1)}],
            "50,000 cells",
        ),
    ],
)
def test_each_limit_is_named_in_the_refusal(sheets, limit):
    with pytest.raises(FileProblem, match=limit):
        new_sheets(sheets, PARTS)


# --- editing -------------------------------------------------------------------------------


def test_a_change_sets_one_cell_and_leaves_the_source_alone():
    source = made(["a", "b"], ["c"])
    result = edited(source, changes=[{"sheet": "s", "cell": "C3", "value": 5}])
    assert result[0]["rows"] == [["a", "b"], ["c"], [None, None, 5]]
    assert source[0]["rows"] == [["a", "b"], ["c"]]


def test_null_empties_a_cell():
    result = edited(made(["a", "b"]), changes=[{"sheet": "S", "cell": "b1", "value": None}])
    assert result[0]["rows"] == [["a"]]


def test_rows_are_appended_after_the_last_one_that_holds_anything():
    source = edited(made(["a"], ["b"]), changes=[{"sheet": "S", "cell": "A2", "value": None}])
    result = edited(source, append=[{"sheet": "S", "rows": [["c"], ["d"]]}])
    assert result[0]["rows"] == [["a"], ["c"], ["d"]]


def test_a_new_sheet_can_be_filled_and_referred_to_in_the_same_edit():
    result = edited(
        made([1]),
        add_sheets=[{"name": "Totals", "rows": [["Total"]]}],
        append=[{"sheet": "Totals", "rows": [[{"formula": "=SUM(S!A1:A9)"}]]}],
        changes=[{"sheet": "S", "cell": "B1", "value": {"formula": "=Totals!A2"}}],
    )
    assert [s["name"] for s in result] == ["S", "Totals"]
    assert result[1]["rows"] == [["Total"], [{"formula": "=SUM(S!A1:A9)"}]]


def test_an_edit_says_what_it_changed():
    _, done = apply_edit(
        made(["a"]),
        {
            "changes": [{"sheet": "S", "cell": "A1", "value": "b"}],
            "append": [{"sheet": "S", "rows": [["c"], ["d"]]}],
            "add_sheets": [{"name": "T", "rows": []}],
        },
        PARTS,
    )
    assert done == ["added sheet T", "changed 1 cell", "appended 2 rows to S"]


@pytest.mark.parametrize(
    "edit",
    [
        {"changes": [{"sheet": "Nope", "cell": "A1", "value": 1}]},
        {"changes": [{"sheet": "S", "cell": "1A", "value": 1}]},
        {"changes": [{"sheet": "S", "cell": "A0", "value": 1}]},
        {"changes": [{"sheet": "S", "cell": "AZ1", "value": 1}]},
        {"changes": [{"sheet": "S", "cell": "A5001", "value": 1}]},
        {"changes": [{"sheet": "S", "cell": "A1"}]},
        {"changes": "A1"},
        {"append": [{"sheet": "S", "rows": [["x"]] * MAX_ROWS}]},
        {"add_sheets": [{"name": "s", "rows": []}]},
    ],
)
def test_an_edit_that_cannot_be_made_is_refused(edit):
    with pytest.raises(FileProblem):
        apply_edit(made(["a"]), edit, PARTS)


# --- reading -------------------------------------------------------------------------------


def test_the_whole_of_a_small_sheet_is_read_with_its_range():
    sheet = made(["a", "b"], ["c"])[0]
    assert read_range(sheet, None) == ("A1:B2", [["a", "b"], ["c", None]])


def test_an_empty_sheet_has_nothing_to_read():
    assert read_range(made()[0], None) == ("", [])


@pytest.mark.parametrize(
    ("asked", "values"),
    [("B1:C2", [["b", None], [None, None]]), ("B1", [["b"]]), ("$a$2:a3", [["c"], [None]])],
)
def test_a_range_is_read_as_asked(asked, values):
    assert read_range(made(["a", "b"], ["c"])[0], asked)[1] == values


def test_a_large_sheet_is_read_only_up_to_the_limit():
    sheet = made(*([["x"] * 10] * 400))[0]  # 4,000 cells
    area, values = read_range(sheet, None)
    assert area == "A1:J200"
    assert sum(len(row) for row in values) == MAX_READ_CELLS


@pytest.mark.parametrize("asked", ["nonsense", "A1:ZZ9999999", "B2:A1", "A1:J201", 7])
def test_a_range_that_is_wrong_or_too_large_is_refused(asked):
    with pytest.raises(FileProblem):
        read_range(made(["a"])[0], asked)
