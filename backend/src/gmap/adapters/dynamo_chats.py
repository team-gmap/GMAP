"""Chats, messages, summaries and runs in one DynamoDB table.

The owner is part of the partition key, so a lookup can only ever find the owner's own items:

    pk = USER#<sub>#SPACE#<space>        sk
         the chat                        CHAT#<chat_id>
         one message                     MSG#<chat_id>#<seq, 10 digits>
         what one of its tools returned  MSG#<chat_id>#<seq>#<which call, 2 digits>
         a summary                       SUM#<chat_id>#<covers up to seq>
         a run                           RUN#<run_id>
         a note about the user           MEM#<memory_id>          (shared by all the owner's chats)
         a file the agent made           FILE#<file_id>           (see stored_files.py)

Model keys live in the same table, under pk = USER#<sub> (see secrets.py).

The chat item holds the lock: `active_run_id` names the one run allowed to write, and it must
renew within `lease_until`. Writes that touch several items are transactions, and each one is
conditioned on the run still holding the chat, so a run that lost the chat changes nothing.

A new message may take the chat from a run that is still working (an interrupt). It does so in
one transaction: the message, the new run, the new holder and the old run's "interrupted" status
all change together or not at all. From then on every write the old run attempts is refused by
its own fence, wherever it has got to, so interrupting is safe while the old run is writing.
"""

import inspect
import random
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import ClientError, ConnectionError, HTTPClientError

from gmap.domain.exceptions.agent_exceptions import StoreUnavailable, Superseded
from gmap.domain.exceptions.chat_exceptions import ChatBusy, ChatNotFound
from gmap.domain.model.chat import Chat, Message, MessagePage, NewReply, RunStatus, Summary
from gmap.domain.model.context import message_tokens
from gmap.domain.model.ids import new_id
from gmap.domain.model.memory import MAX_MEMORIES, Learned, Memory, memory_id_for
from gmap.domain.model.run import RUN_LEASE_SECONDS, Failure, Outcome, Run, WorkspaceKind
from gmap.domain.model.tool import ToolResult

DEFAULT_TITLE = "New chat"
TITLE_CHARS = 60
TAKE_OVER_TRIES = 3  # an interrupt that keeps losing a race to other writers gives up
# Why DynamoDB may refuse a transaction although its conditions hold: trying again can work.
PASSING_REASONS = {"TransactionConflict", "ThrottlingError", "ProvisionedThroughputExceeded"}
# Errors of a single read or write that may well be gone a moment later.
PASSING_ERRORS = {
    "InternalServerError",
    "ServiceUnavailable",
    "ThrottlingException",
    "ProvisionedThroughputExceededException",
    "RequestLimitExceeded",
    "TransactionConflictException",  # a plain write met a transaction on the same item
    "TransactionInProgressException",
}
TRANSACT_TRIES = 3
TRANSACT_WAIT_SECONDS = 0.05  # doubled after each try; short, as API calls have 15 seconds
SHORT_WAITS = (0.05, 0.1)  # seconds between tries of a plain write an API call waits for
# About 25 seconds, for saving what the model was paid to write: it is not asked twice.
SAVE_WAITS = (0.5, 1, 2, 4, 8, 8)
FILTERED_PAGE = 200  # items to look at in one go when some will be left out
MAX_PAGES = 20  # a page is at most 1 MB: far more than a chat can hold after compaction
SEQ_DIGITS = 10
LAST_SEQ = "9" * SEQ_DIGITS
# Put only if nothing is stored under this key yet: what makes a write safe to repeat.
NOT_EXISTS: dict[str, Any] = {
    "ConditionExpression": "attribute_not_exists(#pk)",
    "ExpressionAttributeNames": {"#pk": "pk"},
}


def owner_key(user_id: str, space_id: str) -> str:
    return f"USER#{user_id}#SPACE#{space_id}"


def chat_sk(chat_id: str) -> str:
    return f"CHAT#{chat_id}"


def message_sk(chat_id: str, seq: int) -> str:
    return f"MSG#{chat_id}#{seq:0{SEQ_DIGITS}d}"


def tool_result_sk(chat_id: str, seq: int, index: int) -> str:
    """Sorts right after the reply that asked for the tool, and before the next message."""
    return f"{message_sk(chat_id, seq)}#{index:02d}"


def summary_sk(chat_id: str, upto: int) -> str:
    return f"SUM#{chat_id}#{upto:0{SEQ_DIGITS}d}"


def run_sk(run_id: str) -> str:
    return f"RUN#{run_id}"


def memory_sk(memory_id: str) -> str:
    return f"MEM#{memory_id}"


def title_from(content: str) -> str:
    words = " ".join(content.split())
    return words if len(words) <= TITLE_CHARS else words[: TITLE_CHARS - 1].rstrip() + "…"


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


class _Cancelled(Exception):
    """A transaction was refused because one of its conditions did not hold."""


@contextmanager
def _passing_errors() -> Iterator[None]:
    """Say which failures are worth a retry: the caller's step only retries those."""
    try:
        yield
    except ClientError as error:
        if error.response["Error"]["Code"] not in PASSING_ERRORS:
            raise
        raise StoreUnavailable(error.response["Error"]["Code"]) from None
    except (ConnectionError, HTTPClientError) as error:  # no connection, or no reply in time
        raise StoreUnavailable(type(error).__name__) from None


def _retrying[T](call: Callable[[], T], waits: tuple[float, ...]) -> T:
    """Call again after each wait for as long as the failure is one that may pass."""
    for wait in waits:
        try:
            with _passing_errors():
                return call()
        except StoreUnavailable:
            time.sleep(wait)
    with _passing_errors():
        return call()


def _translated[T](cls: type[T]) -> type[T]:
    """Give every public method the same translation, so that a new one cannot miss it."""
    for name, method in list(vars(cls).items()):
        if not name.startswith("_") and inspect.isfunction(method):
            setattr(cls, name, _passing_errors()(method))
    return cls


def _chat_from(item: Mapping[str, Any]) -> Chat:
    chat = Chat(
        chat_id=item["chat_id"],
        title=item["title"],
        next_seq=int(item["next_seq"]),
        summary_upto=int(item["summary_upto"]),
        learned_upto=int(item.get("learned_upto", 0)),
        ctx_tokens=int(item["ctx_tokens"]),
        ctx_messages=int(item["ctx_messages"]),
        created_at=item["created_at"],
        updated_at=item["updated_at"],
    )
    if "active_run_id" in item:
        chat["active_run_id"] = item["active_run_id"]
        chat["lease_until"] = int(item["lease_until"])
    return chat


def _message_from(item: Mapping[str, Any]) -> Message:
    message = Message(
        seq=int(item["seq"]),
        role=item["role"],
        content=item["content"],
        tokens=int(item["tokens"]),
        created_at=item["created_at"],
        run_id=item["run_id"],
    )
    if item.get("truncated"):
        message["truncated"] = True
    if "reasoning" in item:
        message["reasoning"] = item["reasoning"]
    if "tool_calls" in item:
        message["tool_calls"] = item["tool_calls"]
    if "call_id" in item:
        message["call_id"] = item["call_id"]
        message["is_error"] = item["is_error"]
    return message


def _is_answer(item: Mapping[str, Any] | None, run_id: str) -> bool:
    """Is this message the run's answer? Not if it only asks for tools, and not if another run
    wrote it: one that took the chat over before this one answered."""
    if not item or item["role"] != "assistant" or item["run_id"] != run_id:
        return False
    return "tool_calls" not in item


@_translated
class DynamoChatStore:
    """Every public method raises StoreUnavailable for a failure that may pass."""

    def __init__(self, table: Any, clock: Callable[[], datetime] = _utc_now) -> None:
        self._table = table
        self._client = table.meta.client  # the same client accepts plain Python values
        self._name: str = table.name
        self._clock = clock

    # --- small helpers ---------------------------------------------------------------

    def _get(self, pk: str, sk: str) -> Mapping[str, Any] | None:
        return self._table.get_item(Key={"pk": pk, "sk": sk}, ConsistentRead=True).get("Item")

    def _transact(self, items: list[dict[str, Any]]) -> None:
        for attempt in range(TRANSACT_TRIES):
            try:
                self._client.transact_write_items(TransactItems=items)
                return
            except ClientError as error:
                if error.response["Error"]["Code"] != "TransactionCanceledException":
                    raise
                reasons = {r.get("Code") for r in error.response.get("CancellationReasons", [])}
                if "ConditionalCheckFailed" in reasons:
                    raise _Cancelled from None
                if not reasons & PASSING_REASONS:
                    raise  # not _Cancelled: no condition failed, so the chat may well still be ours
                if attempt == TRANSACT_TRIES - 1:
                    raise StoreUnavailable("the transaction kept being refused") from None
            time.sleep(random.uniform(0.5, 1.0) * TRANSACT_WAIT_SECONDS * 2**attempt)

    def _query(
        self,
        pk: str,
        low: str,
        high: str,
        *,
        limit: int | None = None,
        tool_results: bool = True,
    ) -> list[Any]:
        """Items with low <= sk <= high, in key order, following pages up to MAX_PAGES.
        With tool_results=False, what tools returned is left out and does not count."""
        params: dict[str, Any] = {
            "KeyConditionExpression": "#pk = :pk AND #sk BETWEEN :lo AND :hi",
            "ExpressionAttributeNames": {"#pk": "pk", "#sk": "sk"},
            "ExpressionAttributeValues": {":pk": pk, ":lo": low, ":hi": high},
            "ConsistentRead": True,
        }
        if limit is not None:
            params["Limit"] = limit
        if not tool_results:
            params["FilterExpression"] = "#role <> :tool"
            params["ExpressionAttributeNames"]["#role"] = "role"
            params["ExpressionAttributeValues"][":tool"] = "tool"
            # DynamoDB counts its limit before the filter: a small one could fill up with results.
            params["Limit"] = max(limit or 0, FILTERED_PAGE)
        found: list[Any] = []
        for _ in range(MAX_PAGES):
            page = self._table.query(**params)
            found.extend(page["Items"])
            if limit is not None and len(found) >= limit or "LastEvaluatedKey" not in page:
                return found
            params["ExclusiveStartKey"] = page["LastEvaluatedKey"]
        raise RuntimeError("the chat is too large to read")

    @staticmethod
    def _conditional(write: Callable[[], Any]) -> bool:
        """Run a write that has a condition. False if the condition did not hold."""
        try:
            write()
        except ClientError as error:
            if error.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            return False
        return True

    def _memories(self, owner: str) -> list[Memory]:
        items = self._query(owner, "MEM#", "MEM#~")[: 2 * MAX_MEMORIES]  # a bound, not a quota
        notes = [
            Memory(
                memory_id=i["memory_id"],
                kind=i["kind"],
                text=i["text"],
                created_at=i["created_at"],
                updated_at=i["updated_at"],
            )
            for i in items
        ]
        return sorted(notes, key=lambda m: (m["updated_at"], m["memory_id"]), reverse=True)

    def _chat_item(self, run: Run) -> Mapping[str, Any] | None:
        return self._get(owner_key(run["user_id"], run["space_id"]), chat_sk(run["chat_id"]))

    # --- ChatStore: what a run reads and writes --------------------------------------

    def load_run(self, user_id: str, space_id: str, run_id: str) -> Run:
        item = self._get(owner_key(user_id, space_id), run_sk(run_id))
        if not item:
            raise LookupError("no such run")
        return Run(
            user_id=item["user_id"],
            space_id=item["space_id"],
            space_kind=WorkspaceKind(item["space_kind"]),
            run_id=item["run_id"],
            chat_id=item["chat_id"],
            user_seq=int(item["user_seq"]),
            trigger=item["trigger"],
        )

    def load_chat(self, run: Run) -> Chat:
        item = self._chat_item(run)
        if not item:
            raise LookupError("no such chat")
        return _chat_from(item)

    def load_summary(self, run: Run, chat: Chat) -> Summary | None:
        if chat["summary_upto"] == 0:
            return None
        owner = owner_key(run["user_id"], run["space_id"])
        item = self._get(owner, summary_sk(chat["chat_id"], chat["summary_upto"]))
        if not item:
            raise LookupError("the chat points at a summary that is missing")
        return Summary(upto=int(item["upto"]), text=item["text"], tokens=int(item["tokens"]))

    def load_messages(self, run: Run, chat: Chat) -> list[Message]:
        owner = owner_key(run["user_id"], run["space_id"])
        first = message_sk(chat["chat_id"], chat["summary_upto"] + 1)
        last = message_sk(chat["chat_id"], int(LAST_SEQ))
        return [_message_from(item) for item in self._query(owner, first, last)]

    def save_summary(self, run: Run, summary: Summary, ctx_tokens: int, ctx_messages: int) -> None:
        owner = owner_key(run["user_id"], run["space_id"])
        now = self._clock()
        names = {"#a": "active_run_id", "#su": "summary_upto"}
        items: list[dict[str, Any]] = [
            {
                "Put": {
                    "TableName": self._name,
                    "Item": {
                        "pk": owner,
                        "sk": summary_sk(run["chat_id"], summary["upto"]),
                        "upto": summary["upto"],
                        "text": summary["text"],
                        "tokens": summary["tokens"],
                        "run_id": run["run_id"],
                        "created_at": _iso(now),
                    },
                    **NOT_EXISTS,
                }
            },
            {
                "Update": {
                    "TableName": self._name,
                    "Key": {"pk": owner, "sk": chat_sk(run["chat_id"])},
                    "UpdateExpression": "SET #su = :upto, #ct = :ctx, #cm = :n, #ua = :now",
                    "ConditionExpression": "#a = :run AND #su < :upto",
                    "ExpressionAttributeNames": {
                        **names,
                        "#ct": "ctx_tokens",
                        "#cm": "ctx_messages",
                        "#ua": "updated_at",
                    },
                    "ExpressionAttributeValues": {
                        ":upto": summary["upto"],
                        ":ctx": ctx_tokens,
                        ":n": ctx_messages,
                        ":now": _iso(now),
                        ":run": run["run_id"],
                    },
                }
            },
        ]
        try:
            _retrying(lambda: self._transact(items), SAVE_WAITS)
        except _Cancelled:
            chat = self._chat_item(run)
            if not chat or chat.get("active_run_id") != run["run_id"]:
                raise Superseded from None
            if int(chat["summary_upto"]) >= summary["upto"]:
                return  # an earlier try of this same step already saved it
            raise

    def commit_reply(self, run: Run, seq: int, reply: NewReply) -> Message:
        owner = owner_key(run["user_id"], run["space_id"])
        now = self._clock()
        message = Message(
            seq=seq,
            role="assistant",
            content=reply["content"],
            reasoning=reply["reasoning"],
            tokens=reply["tokens"],
            created_at=_iso(now),
            run_id=run["run_id"],
        )
        if "tool_calls" in reply:
            message["tool_calls"] = reply["tool_calls"]
        if reply["truncated"]:
            message["truncated"] = True
        items: list[dict[str, Any]] = [
            {
                "Put": {
                    "TableName": self._name,
                    "Item": {"pk": owner, "sk": message_sk(run["chat_id"], seq), **message},
                    **NOT_EXISTS,
                }
            },
            {
                "Update": {
                    "TableName": self._name,
                    "Key": {"pk": owner, "sk": chat_sk(run["chat_id"])},
                    "UpdateExpression": "SET #ns = :next, #ct = :ctx, #cm = #cm + :one, #ua = :now",
                    "ConditionExpression": "#a = :run AND #ns = :seq",
                    "ExpressionAttributeNames": {
                        "#a": "active_run_id",
                        "#ns": "next_seq",
                        "#ct": "ctx_tokens",
                        "#cm": "ctx_messages",
                        "#ua": "updated_at",
                    },
                    "ExpressionAttributeValues": {
                        ":next": seq + 1,
                        ":seq": seq,
                        ":ctx": reply["ctx_tokens"],
                        ":one": 1,
                        ":now": _iso(now),
                        ":run": run["run_id"],
                    },
                }
            },
        ]
        try:  # the answer is paid for and only held here: wait much longer than for other writes
            _retrying(lambda: self._transact(items), SAVE_WAITS)
        except _Cancelled:
            key = message_sk(run["chat_id"], seq)
            existing = _retrying(lambda: self._get(owner, key), SAVE_WAITS)
            if existing and existing["run_id"] == run["run_id"]:
                return _message_from(existing)  # an earlier try of this same step saved it
            raise Superseded from None
        return message

    def find_reply(self, run: Run) -> int | None:
        """A run's replies follow the user's message one after the other: first those that ask
        for tools, then the answer."""
        owner = owner_key(run["user_id"], run["space_id"])
        seq = run["user_seq"] + 1
        item = self._get(owner, message_sk(run["chat_id"], seq))
        while item and item["run_id"] == run["run_id"]:
            if _is_answer(item, run["run_id"]):
                return seq
            seq += 1
            item = self._get(owner, message_sk(run["chat_id"], seq))
        return None

    def finish_run(self, run: Run, outcome: Outcome) -> None:
        owner = owner_key(run["user_id"], run["space_id"])
        now = self._clock()
        try:  # let go of the chat first: it matters most that the user can write again
            self._table.update_item(
                Key={"pk": owner, "sk": chat_sk(run["chat_id"])},
                UpdateExpression="REMOVE #a, #l SET #ua = :now",
                ConditionExpression="#a = :run",
                ExpressionAttributeNames={
                    "#a": "active_run_id",
                    "#l": "lease_until",
                    "#ua": "updated_at",
                },
                ExpressionAttributeValues={":run": run["run_id"], ":now": _iso(now)},
            )
        except ClientError as error:
            if error.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise  # otherwise another run holds the chat now: not ours to release

        names = {"#s": "status", "#f": "finished_at", "#c": "compacted"}
        values: dict[str, Any] = {
            ":s": outcome["status"],
            ":f": _iso(now),
            ":c": outcome["compacted"],
            ":running": "running",
        }
        sets = ["#s = :s", "#f = :f", "#c = :c"]
        for field in ("error", "reply_seq", "usage", "stopped_at"):
            if field in outcome:
                names[f"#{field}"] = field
                values[f":{field}"] = outcome[field]  # type: ignore[literal-required]
                sets.append(f"#{field} = :{field}")
        try:
            self._table.update_item(
                Key={"pk": owner, "sk": run_sk(run["run_id"])},
                UpdateExpression="SET " + ", ".join(sets),
                # Only a run still marked running ends here. One that was interrupted or
                # cancelled keeps that status, and finishing twice changes nothing.
                ConditionExpression="#s = :running",
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
            )
        except ClientError as error:
            if error.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise

    def load_memories(self, run: Run) -> list[Memory]:
        return self._memories(owner_key(run["user_id"], run["space_id"]))

    def apply_learned(self, run: Run, learned: Learned, upto: int) -> None:
        _retrying(lambda: self._write_learned(run, learned, upto), SAVE_WAITS)

    def _write_learned(self, run: Run, learned: Learned, upto: int) -> None:
        """Every write here is safe to repeat, so a step that runs twice does no harm. Notes are
        written one by one: the same note arriving from two chats at once is one note."""
        owner = owner_key(run["user_id"], run["space_id"])
        now = _iso(self._clock())
        for note in learned["add"]:
            self._conditional(
                lambda note=note: self._table.put_item(
                    Item={
                        "pk": owner,
                        "sk": memory_sk(memory_id_for(note["text"])),
                        "memory_id": memory_id_for(note["text"]),
                        "kind": note["kind"],
                        "text": note["text"],
                        "created_at": now,
                        "updated_at": now,
                    },
                    **NOT_EXISTS,
                )
            )
        for change in learned["update"]:
            self._conditional(
                lambda change=change: self._table.update_item(
                    Key={"pk": owner, "sk": memory_sk(change["memory_id"])},
                    UpdateExpression="SET #t = :t, #ua = :now",
                    ConditionExpression="attribute_exists(#pk)",  # never brings a deleted note back
                    ExpressionAttributeNames={"#t": "text", "#ua": "updated_at", "#pk": "pk"},
                    ExpressionAttributeValues={":t": change["text"], ":now": now},
                )
            )
        for memory_id in learned["forget"]:
            self._table.delete_item(Key={"pk": owner, "sk": memory_sk(memory_id)})
        self._conditional(
            lambda: self._table.update_item(
                Key={"pk": owner, "sk": chat_sk(run["chat_id"])},
                UpdateExpression="SET #lu = :upto",
                ConditionExpression=(
                    "attribute_exists(#pk) AND (attribute_not_exists(#lu) OR #lu < :upto)"
                ),
                ExpressionAttributeNames={"#lu": "learned_upto", "#pk": "pk"},
                ExpressionAttributeValues={":upto": upto},
            )
        )

    # --- ToolStore: tool calls and their results ---------------------------------------

    def load_round(self, run: Run, seq: int) -> list[Message]:
        owner = owner_key(run["user_id"], run["space_id"])
        first = message_sk(run["chat_id"], seq)
        items = self._query(owner, first, f"{first}#~")
        if not items or items[0]["role"] != "assistant" or items[0]["run_id"] != run["run_id"]:
            raise LookupError("this run saved no such reply")
        return [_message_from(item) for item in items]

    def save_tool_result(self, run: Run, seq: int, index: int, result: ToolResult) -> None:
        message = Message(
            seq=seq,
            role="tool",
            content=result["content"],
            tokens=result["tokens"],
            created_at=_iso(self._clock()),
            run_id=run["run_id"],
            call_id=result["call_id"],
            is_error=result["is_error"],
        )
        item = {
            "pk": owner_key(run["user_id"], run["space_id"]),
            "sk": tool_result_sk(run["chat_id"], seq, index),
            **message,
        }
        # The tool has done its work, so its result is worth waiting for. The chat's lock is not
        # checked: see the port.
        _retrying(
            lambda: self._conditional(lambda: self._table.put_item(Item=item, **NOT_EXISTS)),
            SAVE_WAITS,
        )

    # --- ChatApi: what the request handlers need -------------------------------------

    def create_chat(self, user_id: str, space_id: str) -> Chat:
        now = _iso(self._clock())
        chat = Chat(
            chat_id=new_id("c"),
            title=DEFAULT_TITLE,
            next_seq=1,
            summary_upto=0,
            learned_upto=0,
            ctx_tokens=0,
            ctx_messages=0,
            created_at=now,
            updated_at=now,
        )
        self._table.put_item(
            Item={"pk": owner_key(user_id, space_id), "sk": chat_sk(chat["chat_id"]), **chat},
            ConditionExpression="attribute_not_exists(pk)",
        )
        return chat

    def list_chats(self, user_id: str, space_id: str, before: str | None, limit: int) -> list[Chat]:
        owner = owner_key(user_id, space_id)
        params: dict[str, Any] = {
            "KeyConditionExpression": "#pk = :pk AND #sk BETWEEN :lo AND :hi",
            "ExpressionAttributeNames": {"#pk": "pk", "#sk": "sk"},
            "ExpressionAttributeValues": {
                ":pk": owner,
                ":lo": "CHAT#",
                ":hi": chat_sk(before) if before else "CHAT#~",
            },
            "ScanIndexForward": False,
            "Limit": limit + 1,  # BETWEEN includes `before` itself, which is dropped below
        }
        items = self._table.query(**params)["Items"]
        chats = [_chat_from(i) for i in items if i["chat_id"] != before]
        return chats[:limit]

    def read_messages(
        self, user_id: str, space_id: str, chat_id: str, after: int, limit: int
    ) -> MessagePage:
        owner = owner_key(user_id, space_id)
        chat = self._get(owner, chat_sk(chat_id))
        if not chat:
            raise ChatNotFound(chat_id)
        found = self._query(
            owner,
            message_sk(chat_id, after + 1),
            message_sk(chat_id, int(LAST_SEQ)),
            limit=limit + 1,
            tool_results=False,
        )
        return MessagePage(
            messages=[_message_from(i) for i in found[:limit]],
            has_more=len(found) > limit,
            summary_upto=int(chat["summary_upto"]),
        )

    def start_turn(
        self, user_id: str, space_id: str, chat_id: str, run_id: str, content: str
    ) -> int:
        return self._begin_turn(user_id, space_id, chat_id, run_id, content, interrupt=False)[0]

    def take_over_turn(
        self, user_id: str, space_id: str, chat_id: str, run_id: str, content: str
    ) -> tuple[int, str | None]:
        return self._begin_turn(user_id, space_id, chat_id, run_id, content, interrupt=True)

    def _begin_turn(
        self,
        user_id: str,
        space_id: str,
        chat_id: str,
        run_id: str,
        content: str,
        *,
        interrupt: bool,
    ) -> tuple[int, str | None]:
        owner = owner_key(user_id, space_id)
        for _ in range(TAKE_OVER_TRIES if interrupt else 1):
            item = self._get(owner, chat_sk(chat_id))
            if not item:
                raise ChatNotFound(chat_id)
            chat = _chat_from(item)
            now = self._clock()
            now_ts = int(now.timestamp())
            live = chat.get("lease_until", 0) > now_ts
            holder = chat.get("active_run_id") if live else None
            if holder and not interrupt:
                raise ChatBusy(chat_id)
            cut_off = self._unfinished(owner, holder, chat) if holder else None

            seq = chat["next_seq"]
            title = title_from(content) if chat["title"] == DEFAULT_TITLE else chat["title"]
            tokens = message_tokens(content)
            free = "attribute_not_exists(#a) OR #l < :nowts"
            items: list[dict[str, Any]] = [
                {
                    "Update": {
                        "TableName": self._name,
                        "Key": {"pk": owner, "sk": chat_sk(chat_id)},
                        "UpdateExpression": (
                            "SET #ns = :next, #ct = #ct + :t, #cm = #cm + :one, "
                            "#a = :run, #l = :lease, #ua = :now, #ti = :title"
                        ),
                        # The seq must still be the one we read, and nobody holds the chat
                        # (or, for an interrupt, the holder is still the one we saw).
                        "ConditionExpression": f"#ns = :seq AND ({free}"
                        + (" OR #a = :holder)" if holder else ")"),
                        "ExpressionAttributeNames": {
                            "#ns": "next_seq",
                            "#ct": "ctx_tokens",
                            "#cm": "ctx_messages",
                            "#a": "active_run_id",
                            "#l": "lease_until",
                            "#ua": "updated_at",
                            "#ti": "title",
                        },
                        "ExpressionAttributeValues": {
                            ":next": seq + 1,
                            ":seq": seq,
                            ":t": tokens,
                            ":one": 1,
                            ":run": run_id,
                            ":lease": now_ts + RUN_LEASE_SECONDS,
                            ":nowts": now_ts,
                            ":now": _iso(now),
                            ":title": title,
                            **({":holder": holder} if holder else {}),
                        },
                    }
                },
                {
                    "Put": {
                        "TableName": self._name,
                        "Item": {
                            "pk": owner,
                            "sk": message_sk(chat_id, seq),
                            **Message(
                                seq=seq,
                                role="user",
                                content=content,
                                tokens=tokens,
                                created_at=_iso(now),
                                run_id=run_id,
                            ),
                        },
                        **NOT_EXISTS,
                    }
                },
                {
                    "Put": {
                        "TableName": self._name,
                        "Item": {
                            "pk": owner,
                            "sk": run_sk(run_id),
                            "run_id": run_id,
                            "user_id": user_id,
                            "space_id": space_id,
                            "space_kind": WorkspaceKind.INDIVIDUAL.value,
                            "chat_id": chat_id,
                            "user_seq": seq,
                            "trigger": "user",
                            "status": "running",
                            "created_at": _iso(now),
                            "expires_at": now_ts + RUN_LEASE_SECONDS,
                        },
                        **NOT_EXISTS,
                    }
                },
            ]
            if cut_off:
                items.append(
                    {
                        "Update": {
                            "TableName": self._name,
                            "Key": {"pk": owner, "sk": run_sk(cut_off)},
                            "UpdateExpression": "SET #s = :interrupted, #by = :run, #f = :now",
                            "ConditionExpression": "#s = :running",
                            "ExpressionAttributeNames": {
                                "#s": "status",
                                "#by": "interrupted_by",
                                "#f": "finished_at",
                            },
                            "ExpressionAttributeValues": {
                                ":interrupted": "interrupted",
                                ":running": "running",
                                ":run": run_id,
                                ":now": _iso(now),
                            },
                        }
                    }
                )
            try:
                self._transact(items)
            except _Cancelled, StoreUnavailable:
                # Somebody else wrote first, or the writes kept colliding: read again and decide
                # again. A lost connection is not caught here: _transact does not translate it.
                continue
            return seq, cut_off
        raise ChatBusy(chat_id)

    def _unfinished(self, owner: str, holder: str, chat: Chat) -> str | None:
        """The holder, if it is still working on its answer. None when the answer is already
        saved: it only has to finish up, and there is nothing to cut off."""
        run = self._get(owner, run_sk(holder))
        if not run or run["status"] != "running":
            return None
        # While a run holds the chat only that run adds to it, so its answer would be the last one.
        last = self._get(owner, message_sk(chat["chat_id"], chat["next_seq"] - 1))
        return None if _is_answer(last, holder) else holder

    def cancel_run(self, user_id: str, space_id: str, run_id: str) -> bool:
        """Stop a run without sending anything new. True if this call stopped it."""
        owner = owner_key(user_id, space_id)
        item = self._get(owner, run_sk(run_id))
        if not item:
            raise LookupError("no such run")
        if item["status"] != "running":
            return False
        now = _iso(self._clock())
        stop: dict[str, Any] = {
            "Update": {
                "TableName": self._name,
                "Key": {"pk": owner, "sk": run_sk(run_id)},
                "UpdateExpression": "SET #s = :cancelled, #f = :now",
                "ConditionExpression": "#s = :running",
                "ExpressionAttributeNames": {"#s": "status", "#f": "finished_at"},
                "ExpressionAttributeValues": {
                    ":cancelled": "cancelled",
                    ":running": "running",
                    ":now": now,
                },
            }
        }
        release: dict[str, Any] = {
            "Update": {
                "TableName": self._name,
                "Key": {"pk": owner, "sk": chat_sk(item["chat_id"])},
                "UpdateExpression": "REMOVE #a, #l SET #ua = :now",
                "ConditionExpression": "#a = :run",
                "ExpressionAttributeNames": {
                    "#a": "active_run_id",
                    "#l": "lease_until",
                    "#ua": "updated_at",
                },
                "ExpressionAttributeValues": {":run": run_id, ":now": now},
            }
        }
        try:
            self._transact([stop, release])
            return True
        except _Cancelled:
            # The chat is no longer this run's (its lease ran out), or the run just finished:
            # mark the run alone, if it is still running.
            alone = {k: v for k, v in stop["Update"].items() if k != "TableName"}
            return _retrying(
                lambda: self._conditional(lambda: self._table.update_item(**alone)), SHORT_WAITS
            )

    # --- the notes about the user, for the user to see and delete --------------------------

    def list_memories(self, user_id: str, space_id: str) -> list[Memory]:
        return self._memories(owner_key(user_id, space_id))

    def forget_memory(self, user_id: str, space_id: str, memory_id: str) -> None:
        deleted = self._conditional(
            lambda: self._table.delete_item(
                Key={"pk": owner_key(user_id, space_id), "sk": memory_sk(memory_id)},
                ConditionExpression="attribute_exists(#pk)",
                ExpressionAttributeNames={"#pk": "pk"},
            )
        )
        if not deleted:
            raise LookupError("no such note")

    def forget_all(self, user_id: str, space_id: str) -> int:
        owner = owner_key(user_id, space_id)
        notes = self._memories(owner)
        with self._table.batch_writer() as batch:
            for note in notes:
                batch.delete_item(Key={"pk": owner, "sk": memory_sk(note["memory_id"])})
        return len(notes)

    def abort_turn(self, user_id: str, space_id: str, chat_id: str, run_id: str) -> None:
        run = Run(
            user_id=user_id,
            space_id=space_id,
            space_kind=WorkspaceKind.INDIVIDUAL,
            run_id=run_id,
            chat_id=chat_id,
            user_seq=0,
            trigger="user",
        )
        self.finish_run(run, Outcome(status="failed", compacted=False, error=Failure.INTERNAL))

    def get_run(self, user_id: str, space_id: str, run_id: str) -> RunStatus:
        item = self._get(owner_key(user_id, space_id), run_sk(run_id))
        if not item:
            raise LookupError("no such run")
        status, error = item["status"], item.get("error")
        if status == "running" and int(item["expires_at"]) < int(self._clock().timestamp()):
            status, error = "failed", Failure.TIMED_OUT.value  # the run went quiet
        found = RunStatus(
            run_id=item["run_id"],
            chat_id=item["chat_id"],
            user_seq=int(item["user_seq"]),
            status=status,
        )
        if error:
            found["error"] = error
        if "reply_seq" in item:
            found["reply_seq"] = int(item["reply_seq"])
        if "interrupted_by" in item:
            found["interrupted_by"] = item["interrupted_by"]
        return found
