"""Workbooks with openpyxl. Only files made here are ever read, so a value comes back as it was
written: formatting is limited to a bold first row and the look of dates."""

from datetime import date, datetime
from io import BytesIO
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.formula import Tokenizer
from openpyxl.styles import Font

from gmap.domain.model.file import CellValue, FormulaPart, Sheet

DATE_FORMAT = "yyyy-mm-dd"


def _put(cell: Any, value: CellValue) -> None:
    if isinstance(value, dict):
        if "formula" in value:
            cell.value = value["formula"]  # openpyxl takes a leading "=" to mean a formula
        else:
            cell.value = date.fromisoformat(value["date"])
            cell.number_format = DATE_FORMAT
    elif isinstance(value, str):
        cell.value = value
        cell.data_type = "s"  # or "=..." would become a formula and "#N/A" an error
    else:
        cell.value = value


def _value(cell: Any) -> CellValue:
    value = cell.value
    if value is None:
        return None
    if cell.data_type == "f":
        return {"formula": value}
    if isinstance(value, datetime):
        return {"date": value.date().isoformat()}
    return value


class ExcelWorkbooks:
    def write(self, sheets: list[Sheet]) -> bytes:
        book = Workbook()
        book.remove(book.worksheets[0])
        bold = Font(bold=True)
        for sheet in sheets:
            page = book.create_sheet(sheet["name"])
            for row_number, row in enumerate(sheet["rows"], start=1):
                for column_number, value in enumerate(row, start=1):
                    if value is None:
                        continue
                    cell = page.cell(row_number, column_number)
                    _put(cell, value)
                    if row_number == 1:
                        cell.font = bold
        out = BytesIO()
        book.save(out)
        return out.getvalue()

    def read(self, data: bytes) -> list[Sheet]:
        # Read-only mode streams the rows and keeps no object for the empty cells between values.
        book = load_workbook(BytesIO(data), read_only=True)
        try:
            sheets: list[Sheet] = []
            for page in book.worksheets:
                rows: list[list[CellValue]] = []
                for cells in page.iter_rows():
                    row = [_value(cell) for cell in cells]
                    while row and row[-1] is None:
                        row.pop()
                    rows.append(row)
                while rows and not rows[-1]:
                    rows.pop()
                sheets.append(Sheet(name=page.title, rows=rows))
            return sheets
        finally:
            book.close()

    def formula_parts(self, formula: str) -> list[FormulaPart]:
        try:
            items = Tokenizer(formula).items
        except Exception as error:  # TokenizerError, and plain errors for some broken input
            raise ValueError("the formula cannot be split") from error
        return [FormulaPart(item.type, item.subtype, item.value) for item in items]
