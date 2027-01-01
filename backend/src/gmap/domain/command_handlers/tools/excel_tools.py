"""The tools for Excel files: make one, list them, read one, change one.

Each is safe to run twice, as a tool has to be: a new file is named after the call that made it,
so a repeat writes the same file again. An edit never touches its source: it saves a new file,
which is why it needs no approval. Whose files these are comes from the run, never from the model.
"""

import json
from collections.abc import Callable
from datetime import datetime
from typing import Any

from gmap.domain.command_handlers.tools.toolbox import Tool, ToolContext
from gmap.domain.exceptions.agent_exceptions import ToolFailed
from gmap.domain.model.file import (
    FUNCTIONS,
    LISTED_FILES,
    MAX_CELLS,
    MAX_COLUMNS,
    MAX_FILE_BYTES,
    MAX_ROWS,
    MAX_SHEETS,
    FileProblem,
    FileRecord,
    Sheet,
    apply_edit,
    check_name,
    file_id_for,
    find_sheet,
    is_file_id,
    new_sheets,
    read_range,
    size_of,
)
from gmap.domain.model.tool import ToolSpec
from gmap.domain.ports.file_ports import FileStore, Workbooks

NO_SUCH_FILE = "There is no file with that id. list_files shows the files there are."


def _sizes(sheets: list[Sheet]) -> list[dict[str, str]]:
    found = []
    for sheet in sheets:
        rows, columns = size_of(sheet)
        found.append({"name": sheet["name"], "size": f"{rows} rows x {columns} columns"})
    return found


def _describe(sheets: list[Sheet]) -> str:
    return "; ".join(f"{s['name']} ({s['size']})" for s in _sizes(sheets))


class _Files:
    def __init__(self, files: FileStore, books: Workbooks, now: Callable[[], datetime]) -> None:
        self._files, self._books, self._now = files, books, now

    def _save(
        self, context: ToolContext, name: str, sheets: list[Sheet], source: str | None = None
    ) -> FileRecord:
        data = self._books.write(sheets)
        if len(data) > MAX_FILE_BYTES:
            raise ToolFailed("The file would be too large. Put less in it, or make two files.")
        run = context.run
        record = FileRecord(
            file_id=file_id_for(run["run_id"], context.seq, context.index),
            name=name,
            size=len(data),
            created_at=self._now().isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        )
        if source:
            record["edited_from"] = source
        self._files.save(run["user_id"], run["space_id"], record, data)
        return record

    def _open(self, context: ToolContext, file_id: object) -> tuple[FileRecord, list[Sheet]]:
        if not is_file_id(file_id):
            raise ToolFailed(NO_SUCH_FILE)
        assert isinstance(file_id, str)
        try:
            record, data = self._files.load(
                context.run["user_id"], context.run["space_id"], file_id
            )
        except LookupError:
            raise ToolFailed(NO_SUCH_FILE) from None
        return record, self._books.read(data)

    def create(self, arguments: dict[str, Any], context: ToolContext) -> str:
        name = check_name(arguments.get("name"))
        sheets = new_sheets(arguments.get("sheets"), self._books.formula_parts)
        record = self._save(context, name, sheets)
        return f"Saved {name} as file {record['file_id']}. Sheets: {_describe(sheets)}."

    def list_files(self, arguments: dict[str, Any], context: ToolContext) -> str:
        run = context.run
        found = self._files.newest(run["user_id"], run["space_id"], LISTED_FILES)
        if not found:
            return "There are no files yet."
        lines = []
        for record in found:
            came = f", edited from {record['edited_from']}" if "edited_from" in record else ""
            lines.append(
                f"{record['file_id']}: {record['name']}, made {record['created_at']}{came}"
            )
        return "\n".join(lines)

    def read(self, arguments: dict[str, Any], context: ToolContext) -> str:
        record, sheets = self._open(context, arguments.get("file_id"))
        wanted = arguments.get("sheet")
        sheet = sheets[0] if wanted is None else find_sheet(sheets, wanted)
        asked = arguments.get("range")
        area, values = read_range(sheet, asked)
        result: dict[str, Any] = {
            "file_id": record["file_id"],
            "name": record["name"],
            "sheets": _sizes(sheets),
            "sheet": sheet["name"],
            "range": area,
            "rows": values,
        }
        rows, _ = size_of(sheet)
        if asked is None and len(values) < rows:
            result["more"] = f"The sheet has {rows} rows. Ask for another range to see the rest."
        return json.dumps(result, ensure_ascii=False, separators=(",", ":"))

    def edit(self, arguments: dict[str, Any], context: ToolContext) -> str:
        wanted = ("name", "changes", "append", "add_sheets")
        if not any(arguments.get(key) for key in wanted):
            raise ToolFailed(
                "Say what to change: give `changes`, `append`, `add_sheets` or `name`."
            )
        source, sheets = self._open(context, arguments.get("file_id"))
        edited, done = apply_edit(sheets, arguments, self._books.formula_parts)
        name = source["name"]
        if arguments.get("name"):
            name = check_name(arguments["name"])
            if name != source["name"]:
                done.append(f"renamed to {name}")
        record = self._save(context, name, edited, source["file_id"])
        return (
            f"Saved as a new file {record['file_id']} ({name}), edited from {source['file_id']}, "
            f"which is unchanged. Use the new id from now on. Done: {', '.join(done) or 'a copy'}. "
            f"Sheets: {_describe(edited)}."
        )


def _telling_the_model(
    run: Callable[[dict[str, Any], ToolContext], str],
) -> Callable[[dict[str, Any], ToolContext], str]:
    def call(arguments: dict[str, Any], context: ToolContext) -> str:
        try:
            return run(arguments, context)
        except FileProblem as problem:
            raise ToolFailed(str(problem)) from None

    return call


# --- what the model is told ------------------------------------------------------------------

_CELLS = (
    'A cell value is text, a number, true, false, null, {"formula": "=SUM(B2:B5)"} or '
    '{"date": "2027-01-31"}. Text that starts with = stays text. Write long numbers such as ids '
    "or phone numbers as text. Formulas may use only "
    f"{', '.join(FUNCTIONS)}, arithmetic and references inside the same file."
)
_TELL = (
    "Formulas are not calculated here, so never state what a formula comes to unless you worked "
    "it out yourself. The user downloads files from the app: never write a link or a web address "
    "for a file."
)
_ROWS = {"type": "array", "items": {"type": "array"}, "description": "Rows of cell values."}
_SHEETS = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {"name": {"type": "string"}, "rows": _ROWS},
        "required": ["name", "rows"],
    },
}
_FILE_ID = {"type": "string", "description": "The id of the file, such as f-0198...-00."}


def _spec(name: str, description: str, required: list[str], properties: dict[str, Any]) -> ToolSpec:
    return ToolSpec(
        name=name,
        description=description,
        parameters={"type": "object", "properties": properties, "required": required},
    )


def excel_tools(
    files: FileStore, books: Workbooks, now: Callable[[], datetime]
) -> tuple[Tool, ...]:
    tools = _Files(files, books, now)
    create = _spec(
        "create_excel",
        "Make a new Excel file (.xlsx) and keep it for the user. Give every sheet with its rows "
        f"from cell A1 down; the first row is shown bold, so put headings there. {_CELLS} A file "
        f"holds at most {MAX_SHEETS} sheets and {MAX_CELLS:,} cells, a sheet {MAX_ROWS:,} rows "
        f"and {MAX_COLUMNS} columns. For a large table, make the file with the first rows and "
        f"add the rest with edit_excel `append`. {_TELL}",
        ["name", "sheets"],
        {
            "name": {"type": "string", "description": "File name, such as Budget 2027.xlsx."},
            "sheets": _SHEETS,
        },
    )
    listing = _spec(
        "list_files",
        f"The user's newest {LISTED_FILES} files made here, with their ids, newest first. Use it "
        "to find a file from earlier, for example one from another chat.",
        [],
        {},
    )
    read = _spec(
        "read_excel",
        "Read the cells of a file made here. Returns the sheet names and sizes and the values of "
        "one sheet. Formulas are shown as written, not what they come to. Without `range` it "
        "reads from A1 as many rows as one read holds.",
        ["file_id"],
        {
            "file_id": _FILE_ID,
            "sheet": {"type": "string", "description": "Sheet name; the first sheet if left out."},
            "range": {"type": "string", "description": "Cells to read, such as A1:D20."},
        },
    )
    edit = _spec(
        "edit_excel",
        "Change a file made here. The old file stays as it is: you get a new file id for the "
        "changed one. Give any of `changes`, `append`, `add_sheets` and `name`; they are applied "
        f"in this order: add_sheets, changes, append. {_CELLS} {_TELL}",
        ["file_id"],
        {
            "file_id": _FILE_ID,
            "name": {"type": "string", "description": "A new file name, to rename it."},
            "changes": {
                "type": "array",
                "description": "Single cells to set; a value of null empties the cell.",
                "items": {
                    "type": "object",
                    "properties": {
                        "sheet": {"type": "string"},
                        "cell": {"type": "string", "description": "Such as B12."},
                        "value": {},
                    },
                    "required": ["sheet", "cell", "value"],
                },
            },
            "append": {
                "type": "array",
                "description": "Rows to add after the last row of a sheet.",
                "items": {
                    "type": "object",
                    "properties": {"sheet": {"type": "string"}, "rows": _ROWS},
                    "required": ["sheet", "rows"],
                },
            },
            "add_sheets": _SHEETS,
        },
    )
    return (
        Tool(create, _telling_the_model(tools.create)),
        Tool(listing, _telling_the_model(tools.list_files)),
        Tool(read, _telling_the_model(tools.read)),
        Tool(edit, _telling_the_model(tools.edit)),
    )
