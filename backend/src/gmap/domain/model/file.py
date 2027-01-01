"""Excel files the agent makes: their shapes, limits and checks. Pure: no storage and no workbook
library. The model wrote everything that is checked here, so none of it is trusted.

A cell holds a plain value (text, number, true, false or nothing), a formula or a date:
    "Rent"   2100   True   None   {"formula": "=SUM(B2:B5)"}   {"date": "2027-01-31"}
Text that starts with "=" stays text, so a formula is never made by accident.
"""

import math
import re
from collections.abc import Callable
from datetime import date
from typing import Any, NamedTuple, NotRequired, TypedDict

MAX_SHEETS = 20
MAX_ROWS = 5_000  # in one sheet
MAX_COLUMNS = 50  # in one sheet
MAX_CELLS = 50_000  # holding something, in one file
MAX_READ_CELLS = 2_000  # in one read
MAX_TEXT_CHARS = 32_767  # Excel's limit for one cell
MAX_FORMULA_CHARS = 8_192  # Excel's limit too
MAX_SHEET_NAME_CHARS = 31  # Excel's limit too
MAX_NAME_CHARS = 100  # of a file name, ".xlsx" included
MAX_FILE_BYTES = 5_000_000
LISTED_FILES = 50

# Each function a formula may use, with the fewest and the most arguments Excel takes. Excel
# refuses to open a file with a formula that breaks this.
FUNCTIONS = {
    "SUM": (1, 255),
    "AVERAGE": (1, 255),
    "MIN": (1, 255),
    "MAX": (1, 255),
    "COUNT": (1, 255),
    "COUNTA": (1, 255),
    "IF": (2, 3),
    "ROUND": (2, 2),
}

_OPERATORS = frozenset({"+", "-", "*", "/", "^", "&", "=", "<>", "<", ">", "<=", ">="})
FILE_ID = re.compile(r"f-[0-9a-f]{22}-[0-9]{10}-[0-9]{2,}")
# What an .xlsx file cannot hold: most control characters, half an emoji, two non-characters.
_UNSTORABLE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_FIRST_DATE = date(1900, 3, 1)  # Excel counts 1900 as a leap year, so earlier days shift
_ADDRESS = re.compile(r"\$?([A-Za-z]{1,3})\$?([1-9][0-9]{0,6})")
_CELL = r"\$?[A-Za-z]{1,3}\$?[0-9]{1,7}"
_COLUMN = r"\$?[A-Za-z]{1,3}"
_ROW = r"\$?[0-9]{1,7}"
_SHEET = r"(?:'(?P<quoted>(?:[^']|'')+)'|(?P<bare>[^'!\[\]:*?/\\|=<>()&^%+,;\s\"{}-]+))!"
# A cell, a range, whole columns or whole rows, on a sheet of this file.
_REFERENCE = re.compile(rf"(?:{_SHEET})?(?:{_CELL}(?::{_CELL})?|{_COLUMN}:{_COLUMN}|{_ROW}:{_ROW})")


class Formula(TypedDict):
    formula: str


class Day(TypedDict):
    date: str  # YYYY-MM-DD


type CellValue = str | int | float | bool | Formula | Day | None


class Sheet(TypedDict):
    name: str
    rows: list[list[CellValue]]  # from A1; a row can be shorter than the others


class FileRecord(TypedDict):
    file_id: str
    name: str  # what the user sees and downloads it as; never part of a storage key
    size: int  # bytes
    created_at: str  # ISO 8601, UTC
    edited_from: NotRequired[str]  # the file_id this one was made from


class FormulaPart(NamedTuple):
    """One piece of a formula, as openpyxl's tokenizer names them."""

    type: str  # "FUNC", "OPERAND", "SEP", "PAREN", "OPERATOR-INFIX" ...
    subtype: str  # "OPEN", "CLOSE", "RANGE", "NUMBER", "ARG" ...
    value: str


type Parts = Callable[[str], list[FormulaPart]]  # Workbooks.formula_parts


class FileProblem(ValueError):
    """What was asked for cannot be done. The message is written for the model to read."""


# --- ids and names ---------------------------------------------------------------------------


def run_prefix(run_id: str) -> str:
    """How the id of every file a run makes begins."""
    return f"f-{run_id.removeprefix('r-')}-"


def file_id_for(run_id: str, seq: int, index: int) -> str:
    """The file made by call number `index` of reply `seq`. The same call gives the same id, so a
    step that runs twice leaves one file. Ids sort by when their run started."""
    return f"{run_prefix(run_id)}{seq:010d}-{index:02d}"


def is_file_id(value: object) -> bool:
    return isinstance(value, str) and FILE_ID.fullmatch(value) is not None


def check_name(value: object) -> str:
    """The file name, ending in .xlsx."""
    wanted = "`name` has to be a file name such as Budget 2027.xlsx"
    if not isinstance(value, str):
        raise FileProblem(f"{wanted}.")
    name = value.strip()
    stem = name[:-5] if name.lower().endswith(".xlsx") else name
    if not stem.strip():
        raise FileProblem(f"{wanted}.")
    full = f"{stem}.xlsx"
    if len(full) > MAX_NAME_CHARS:
        raise FileProblem(f"{wanted}, at most {MAX_NAME_CHARS} characters long.")
    if _UNSTORABLE.search(full) or any(c in "/\\" or ord(c) < 32 for c in full):
        raise FileProblem(f"{wanted}, without slashes or control characters.")
    return full


# --- values and formulas ---------------------------------------------------------------------


def _check_reference(text: str, sheet_names: set[str]) -> None:
    found = _REFERENCE.fullmatch(text)
    if not found:
        raise FileProblem(
            "A formula may only refer to cells of this file, such as A1, B2:B9, A:A or "
            "'My Sheet'!C3."
        )
    sheet = found["quoted"].replace("''", "'") if found["quoted"] else found["bare"]
    if sheet and sheet.casefold() not in sheet_names:
        raise FileProblem("A formula refers to a sheet that this file does not have.")


def _check_formula(formula: str, sheet_names: set[str], parts: Parts) -> None:
    """Only what is listed passes: the functions above, arithmetic, constants and references
    inside the file. A formula can reach outside the file (a link, a web call, another workbook,
    a command), and one that is merely broken stops Excel from opening it."""
    if len(formula) > MAX_FORMULA_CHARS:
        raise FileProblem(f"A formula is at most {MAX_FORMULA_CHARS:,} characters.")
    broken = FileProblem("That formula cannot be read. Write it as Excel would, such as =A1+B1.")
    if not formula.startswith("=") or _UNSTORABLE.search(formula):
        raise FileProblem('A formula starts with "=", such as =SUM(B2:B5).')
    try:
        found = parts(formula)
    except ValueError:
        raise broken from None
    open_calls: list[list[Any]] = []  # [function name or None for brackets, arguments so far]
    wants_value = True  # whether a value, rather than an operator, has to come next
    previous = ""
    for part in found:
        kind, subtype = part.type, part.subtype
        if kind == "WHITE-SPACE":
            continue
        opening = kind in ("FUNC", "PAREN") and subtype == "OPEN"
        closing = kind in ("FUNC", "PAREN") and subtype == "CLOSE"
        if opening and wants_value:
            name = part.value[:-1].upper() if kind == "FUNC" else None
            if name is not None and name not in FUNCTIONS:
                raise FileProblem(
                    f"The formula function {name[:40]} is not allowed. Use only "
                    f"{', '.join(FUNCTIONS)}, arithmetic and references inside this file."
                )
            open_calls.append([name, 1])
        elif closing and open_calls:
            name, count = open_calls.pop()
            # An empty last argument is fine, as in =IF(A1,1,). No argument at all is not.
            if wants_value and previous != "SEP":
                raise broken
            if name and not FUNCTIONS[name][0] <= count <= FUNCTIONS[name][1]:
                raise FileProblem(f"The formula function {name} got the wrong number of values.")
            wants_value = False
        elif (
            kind == "OPERAND" and wants_value and subtype in ("RANGE", "NUMBER", "TEXT", "LOGICAL")
        ):
            if subtype == "RANGE":
                _check_reference(part.value, sheet_names)
            wants_value = False
        elif kind == "OPERATOR-PREFIX" and wants_value:
            pass
        elif kind == "OPERATOR-INFIX" and part.value in _OPERATORS and not wants_value:
            wants_value = True
        elif kind == "OPERATOR-POSTFIX" and not wants_value:
            pass
        elif kind == "SEP" and subtype == "ARG" and open_calls and open_calls[-1][0]:
            open_calls[-1][1] += 1
            wants_value = True
        else:
            raise broken
        previous = kind
    if wants_value or open_calls:
        raise broken


def _check_text(text: str) -> str:
    if len(text) > MAX_TEXT_CHARS:
        raise FileProblem(f"A cell holds at most {MAX_TEXT_CHARS:,} characters.")
    if _UNSTORABLE.search(text):
        raise FileProblem("A cell holds a character that Excel cannot store. Remove it.")
    return text


def _cell_value(value: object, sheet_names: set[str], parts: Parts) -> CellValue:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        if (isinstance(value, float) and not math.isfinite(value)) or abs(value) > 1e307:
            raise FileProblem("A number is too large for Excel, or is not a number.")
        return value
    if isinstance(value, str):
        return _check_text(value)
    if isinstance(value, dict) and len(value) == 1:
        formula, day = value.get("formula"), value.get("date")
        if isinstance(formula, str):
            _check_formula(formula, sheet_names, parts)
            return Formula(formula=formula)
        if isinstance(day, str):
            wanted = FileProblem('A date is {"date": "YYYY-MM-DD"}, from 1900-03-01 on.')
            if not _DATE.fullmatch(day):
                raise wanted
            try:
                if date.fromisoformat(day) < _FIRST_DATE:
                    raise wanted
            except ValueError:
                raise wanted from None
            return Day(date=day)
    raise FileProblem(
        'A cell value is text, a number, true, false, null, {"formula": "=SUM(A1:A3)"} or '
        '{"date": "2027-01-31"}.'
    )


# --- sheets ----------------------------------------------------------------------------------


def _list(value: object, what: str) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise FileProblem(f"`{what}` has to be a list.")
    return value


def _objects(value: object, what: str) -> list[dict[str, Any]]:
    found = _list(value, what)
    if not all(isinstance(item, dict) for item in found):
        raise FileProblem(f"Each entry of `{what}` has to be an object.")
    return found


def _sheet_name(value: object, taken: set[str]) -> str:
    rules = (
        f"A sheet name has 1 to {MAX_SHEET_NAME_CHARS} characters, none of [ ] : * ? / \\, no "
        "apostrophe at either end, and is not History."
    )
    if not isinstance(value, str) or not 0 < len(value) <= MAX_SHEET_NAME_CHARS:
        raise FileProblem(rules)
    bad = any(c in "[]:*?/\\" or ord(c) < 32 for c in value) or _UNSTORABLE.search(value)
    if bad or value.startswith("'") or value.endswith("'") or value.casefold() == "history":
        raise FileProblem(rules)
    if value.casefold() in taken:
        raise FileProblem("Each sheet needs a name of its own (capitals do not count).")
    return value


def _rows(value: object, sheet_names: set[str], parts: Parts) -> list[list[CellValue]]:
    rows = _list(value, "rows")
    if len(rows) > MAX_ROWS:
        raise FileProblem(f"A sheet holds at most {MAX_ROWS:,} rows.")
    for row in rows:
        if not isinstance(row, list):
            raise FileProblem("`rows` is a list of rows, and each row is a list of cell values.")
        if len(row) > MAX_COLUMNS:
            raise FileProblem(f"A sheet holds at most {MAX_COLUMNS} columns.")
    return [[_cell_value(cell, sheet_names, parts) for cell in row] for row in rows]


def _trimmed(rows: list[list[CellValue]]) -> list[list[CellValue]]:
    """Without the empty cells at the end of each row and the empty rows at the end."""
    result: list[list[CellValue]] = []
    for row in rows:
        kept = list(row)
        while kept and kept[-1] is None:
            kept.pop()
        result.append(kept)
    while result and not result[-1]:
        result.pop()
    return result


def _check_size(sheets: list[Sheet]) -> None:
    if len(sheets) > MAX_SHEETS:
        raise FileProblem(f"A file holds at most {MAX_SHEETS} sheets.")
    if any(len(sheet["rows"]) > MAX_ROWS for sheet in sheets):
        raise FileProblem(f"A sheet holds at most {MAX_ROWS:,} rows.")
    filled = sum(cell is not None for sheet in sheets for row in sheet["rows"] for cell in row)
    if filled > MAX_CELLS:
        raise FileProblem(f"A file holds at most {MAX_CELLS:,} cells.")


def _added(
    raw: list[dict[str, Any]], existing: list[Sheet], parts: Parts
) -> tuple[list[Sheet], set[str]]:
    """New sheets, and every sheet name the file has with them. The names come first, so that a
    formula can refer to a sheet that is listed after it."""
    if len(existing) + len(raw) > MAX_SHEETS:
        raise FileProblem(f"A file holds at most {MAX_SHEETS} sheets.")
    taken = {sheet["name"].casefold() for sheet in existing}
    names: list[str] = []
    for item in raw:
        names.append(_sheet_name(item.get("name"), taken))
        taken.add(names[-1].casefold())
    sheets: list[Sheet] = []
    for name, item in zip(names, raw, strict=True):
        if "rows" not in item:
            raise FileProblem("Each sheet needs `rows`, which can be an empty list.")
        sheets.append(Sheet(name=name, rows=_trimmed(_rows(item["rows"], taken, parts))))
    return sheets, taken


def new_sheets(value: object, parts: Parts) -> list[Sheet]:
    """The sheets of a new file, checked."""
    raw = _objects(value, "sheets")
    if not raw:
        raise FileProblem("`sheets` is required: a list of {name, rows}.")
    sheets, _ = _added(raw, [], parts)
    _check_size(sheets)
    return sheets


def size_of(sheet: Sheet) -> tuple[int, int]:
    """(rows, columns) up to the last cell that holds something."""
    rows = _trimmed(sheet["rows"])
    return len(rows), max((len(row) for row in rows), default=0)


# --- editing and reading ---------------------------------------------------------------------


def _column_number(letters: str) -> int:
    number = 0
    for letter in letters.upper():
        number = number * 26 + ord(letter) - ord("A") + 1
    return number


def _column_letters(number: int) -> str:
    letters = ""
    while number:
        number, remainder = divmod(number - 1, 26)
        letters = chr(ord("A") + remainder) + letters
    return letters


def _address(value: str) -> tuple[int, int]:
    """(row, column), both from 1."""
    found = _ADDRESS.fullmatch(value)
    wanted = f"A cell is named like B12, up to column {_column_letters(MAX_COLUMNS)} and row "
    if not found:
        raise FileProblem(f"{wanted}{MAX_ROWS}.")
    row, column = int(found[2]), _column_number(found[1])
    if row > MAX_ROWS or column > MAX_COLUMNS:
        raise FileProblem(f"{wanted}{MAX_ROWS}.")
    return row, column


def find_sheet(sheets: list[Sheet], name: object) -> Sheet:
    if isinstance(name, str):
        for sheet in sheets:
            if sheet["name"].casefold() == name.casefold():
                return sheet
    names = ", ".join(sheet["name"] for sheet in sheets)
    raise FileProblem(f"There is no such sheet. The sheets are: {names}.")


def _count(number: int, what: str) -> str:
    return f"{number} {what}{'' if number == 1 else 's'}"


def apply_edit(
    source: list[Sheet], edit: dict[str, Any], parts: Parts
) -> tuple[list[Sheet], list[str]]:
    """The sheets after `add_sheets`, then `changes`, then `append`, and what was done. The source
    is left as it was."""
    sheets = [
        Sheet(name=sheet["name"], rows=[list(row) for row in sheet["rows"]]) for sheet in source
    ]
    new, names = _added(_objects(edit.get("add_sheets"), "add_sheets"), sheets, parts)
    sheets += new
    done = [f"added sheet {sheet['name']}" for sheet in new]

    changes = _objects(edit.get("changes"), "changes")
    for change in changes:
        rows = find_sheet(sheets, change.get("sheet"))["rows"]
        cell = change.get("cell")
        if not isinstance(cell, str) or "value" not in change:
            raise FileProblem("Each entry of `changes` needs `sheet`, `cell` and `value`.")
        row, column = _address(cell)
        value = _cell_value(change["value"], names, parts)
        rows.extend([] for _ in range(row - len(rows)))
        rows[row - 1].extend([None] * (column - len(rows[row - 1])))
        rows[row - 1][column - 1] = value
    if changes:
        done.append(f"changed {_count(len(changes), 'cell')}")

    for addition in _objects(edit.get("append"), "append"):
        sheet = find_sheet(sheets, addition.get("sheet"))
        more = _rows(addition.get("rows"), names, parts)
        sheet["rows"] = _trimmed(sheet["rows"]) + more
        done.append(f"appended {_count(len(more), 'row')} to {sheet['name']}")

    for sheet in sheets:
        sheet["rows"] = _trimmed(sheet["rows"])
    _check_size(sheets)
    return sheets, done


def read_range(sheet: Sheet, asked: object) -> tuple[str, list[list[CellValue]]]:
    """The range that was read, and its values row by row. Without `asked`, the sheet from A1 for
    as many whole rows as one read holds. An empty sheet gives ("", [])."""
    used_rows, used_columns = size_of(sheet)
    if asked is None:
        if not used_rows:
            return "", []
        top, left, right = 1, 1, used_columns
        bottom = min(used_rows, MAX_READ_CELLS // used_columns)
    else:
        if not isinstance(asked, str):
            raise FileProblem("`range` is text such as A1:D20.")
        first, _, last = asked.partition(":")
        top, left = _address(first)
        bottom, right = _address(last) if last else (top, left)
        if bottom < top or right < left:
            raise FileProblem("`range` goes from the top left cell to the bottom right one.")
        if (bottom - top + 1) * (right - left + 1) > MAX_READ_CELLS:
            raise FileProblem(f"One read holds at most {MAX_READ_CELLS:,} cells. Ask for less.")
    values: list[list[CellValue]] = []
    for number in range(top, bottom + 1):
        row = sheet["rows"][number - 1] if number <= len(sheet["rows"]) else []
        values.append([row[c - 1] if c <= len(row) else None for c in range(left, right + 1)])
    return f"{_column_letters(left)}{top}:{_column_letters(right)}{bottom}", values
