"""What the business code needs for the Excel files the agent makes.

Every call about a stored file takes the owner's id and workspace, which come from the run or the
verified token and from nowhere else. A file of another owner, or of another workspace of the same
owner, does not exist here.
"""

from typing import Protocol

from gmap.domain.model.file import FileRecord, FormulaPart, Sheet


class Workbooks(Protocol):
    """Between sheets of values and the bytes of an .xlsx file."""

    def write(self, sheets: list[Sheet]) -> bytes:
        """The values must have passed the checks in domain/model/file.py."""
        ...

    def read(self, data: bytes) -> list[Sheet]:
        """Only files that `write` made."""
        ...

    def formula_parts(self, formula: str) -> list[FormulaPart]:
        """Raises ValueError for a formula that cannot be split."""
        ...


class FileStore(Protocol):
    """What a run needs. Any method may raise StoreUnavailable: it failed for the moment."""

    def save(self, user_id: str, space_id: str, record: FileRecord, data: bytes) -> None:
        """Safe to repeat: the same file_id is written over."""
        ...

    def find(self, user_id: str, space_id: str, file_id: str) -> FileRecord:
        """Raises LookupError if the owner has no such file in this workspace."""
        ...

    def load(self, user_id: str, space_id: str, file_id: str) -> tuple[FileRecord, bytes]:
        """Raises LookupError like `find`."""
        ...

    def newest(
        self, user_id: str, space_id: str, limit: int, run_id: str | None = None
    ) -> list[FileRecord]:
        """Newest first. With `run_id`, only the files that run made."""
        ...


class FileApi(Protocol):
    """What the request handlers need. Any method may raise StoreUnavailable."""

    def find(self, user_id: str, space_id: str, file_id: str) -> FileRecord:
        """Raises LookupError if the owner has no such file in this workspace."""
        ...

    def newest(
        self, user_id: str, space_id: str, limit: int, run_id: str | None = None
    ) -> list[FileRecord]: ...

    def download_url(self, user_id: str, space_id: str, file_id: str, seconds: int) -> str:
        """A link that downloads the file under its name and stops working after `seconds`.
        Raises LookupError like `find`."""
        ...
