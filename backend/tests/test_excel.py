"""The workbook adapter: what is written comes back as it was, and nothing turns into something
else on the way."""

from io import BytesIO

import pytest
from openpyxl import load_workbook

from gmap.adapters.excel import ExcelWorkbooks
from gmap.domain.model.file import Sheet

BOOKS = ExcelWorkbooks()


def test_every_kind_of_value_comes_back_as_it_was_written():
    sheets = [
        Sheet(
            name="Budget 预算",
            rows=[
                ["Item", "Cost", "Paid", "When"],
                ["Rent", 2100, True, {"date": "2027-01-31"}],
                ["Food", None, False],
                [],
                ["Total", {"formula": "=SUM(B2:B3)"}],
            ],
        ),
        Sheet(name="Empty", rows=[]),
    ]
    assert BOOKS.read(BOOKS.write(sheets)) == sheets


def test_a_cell_far_from_the_corner_stays_where_it_was():
    sheets = [Sheet(name="S", rows=[[], [], [None, None, "here"]])]
    assert BOOKS.read(BOOKS.write(sheets)) == sheets


@pytest.mark.parametrize("text", ["=1+1", '=HYPERLINK("http://x")', "#N/A", "  padded  "])
def test_text_stays_text_whatever_it_looks_like(text):
    data = BOOKS.write([Sheet(name="S", rows=[[text]])])
    cell = load_workbook(BytesIO(data))["S"]["A1"]
    assert (cell.data_type, cell.value) == ("s", text)
    assert BOOKS.read(data)[0]["rows"] == [[text]]


def test_the_first_row_is_bold_and_the_others_are_not():
    book = load_workbook(BytesIO(BOOKS.write([Sheet(name="S", rows=[["a"], ["b"]])])))
    assert (book["S"]["A1"].font.bold, book["S"]["A2"].font.bold) == (True, False)


def test_a_formula_is_split_into_its_parts():
    parts = [(p.type, p.subtype, p.value) for p in BOOKS.formula_parts("=SUM(A1,2)")]
    assert parts == [
        ("FUNC", "OPEN", "SUM("),
        ("OPERAND", "RANGE", "A1"),
        ("SEP", "ARG", ","),
        ("OPERAND", "NUMBER", "2"),
        ("FUNC", "CLOSE", ")"),
    ]


@pytest.mark.parametrize("formula", ['="open', "=SUM(A1))", "='Sheet!A1", "=[1"])
def test_a_formula_that_cannot_be_split_is_a_value_error(formula):
    with pytest.raises(ValueError):
        BOOKS.formula_parts(formula)
