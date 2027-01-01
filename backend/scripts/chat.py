"""Talk to a deployed stack from the terminal. A developer tool, not part of the product.

Run from backend/, after `terraform apply` (see docs/cloud-agent-setup.md):

    uv run python scripts/chat.py save-key          # your DeepSeek key, typed here, never shown
    uv run python scripts/chat.py talk              # a chat: type a message, read the answer
    uv run python scripts/chat.py chats             # your chats
    uv run python scripts/chat.py history CHAT_ID    # every message in one
    uv run python scripts/chat.py interrupt CHAT_ID "new message"   # take over a running answer
    uv run python scripts/chat.py cancel RUN_ID     # stop an answer, send nothing new
    uv run python scripts/chat.py memory            # what the agent remembers about you
    uv run python scripts/chat.py forget [MEMORY_ID]  # forget one note, or all of them
    uv run python scripts/chat.py files             # the Excel files the agent made for you
    uv run python scripts/chat.py download FILE_ID  # save one in the current folder
    uv run python scripts/chat.py check             # does the stack behave? (needs your key saved)

It signs in a made-up test user with your AWS credentials (Cognito's admin calls), then talks to
the API exactly as an app would. Nothing is stored on disk but a file you download.
"""

import argparse
import getpass
import json
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

INFRA = Path(__file__).resolve().parent.parent / "infra"
USERS = {"tester": "tester@example.com", "tester2": "tester2@example.com"}  # made up
HTTP_SECONDS = 30
POLL_SECONDS = 2
WAIT_SECONDS = 900  # a summary of a very long chat can take minutes
MEMORY_WAIT_SECONDS = 90  # what is learned is written after the answer, not before


class Api:
    """The deployed REST API. `token` is a Cognito ID token, or None to call without one."""

    def __init__(self, base_url: str, token: str | None) -> None:
        self.base_url, self.token = base_url.rstrip("/"), token

    def call(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        data = None if body is None else json.dumps(body).encode()
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = self.token
        request = urllib.request.Request(
            self.base_url + path, data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=HTTP_SECONDS) as response:
                status, raw = response.status, response.read()
        except urllib.error.HTTPError as error:
            status, raw = error.code, error.read()
        return status, (json.loads(raw) if raw else None)


def problem_text(body: Any) -> str:
    """One line from an error body (RFC 9457 Problem Details plus a code)."""
    body = body or {}
    detail = body.get("detail") or body.get("message") or body.get("title") or ""
    return f"{body['code']}: {detail}" if body.get("code") else str(detail)


def converse(
    api: Api,
    chat_id: str | None,
    text: str,
    say: Callable[[str], None] = print,
    *,
    sleep: Callable[[float], None] = time.sleep,
    interrupt: bool = False,
    show_files: bool = False,
) -> tuple[str | None, str | None]:
    """Send a message, wait for the run, return (the answer, the chat id).

    The answer is None if the run did not produce one. With no chat id a new chat is started.
    With `interrupt`, a run still answering the chat is cut off and this message takes over.
    With `show_files`, the files the run made are named, answer or not.
    """
    body: dict[str, Any] = {"prompt": text}
    if chat_id:
        body["chat_id"] = chat_id
    if interrupt:
        body["interrupt"] = True
    status, started = api.call("POST", "/v1/runs", body)
    if status != 202:
        say(f"! {status} {problem_text(started)}")
        return None, chat_id
    run_id, chat_id = started["run_id"], started["chat_id"]
    if "interrupted_run_id" in started:
        say(f"(run {started['interrupted_run_id']} was interrupted; nothing it said is lost)")
    waited = 0
    while True:
        status, run = api.call("GET", f"/v1/runs/{run_id}")
        if status != 200:
            say(f"! could not read run {run_id}: {status}")
            return None, chat_id
        if run["status"] != "running":
            break
        if waited >= WAIT_SECONDS:
            say(f"! still running after {WAIT_SECONDS} s: check the agent's logs (run {run_id})")
            return None, chat_id
        sleep(POLL_SECONDS)
        waited += POLL_SECONDS
    if show_files:
        status, made = api.call("GET", f"/v1/files?run_id={run_id}")
        for f in made["files"] if status == 200 else []:
            say(
                f"(file {f['file_id']}: {f['name']}, {f['size']:,} bytes. "
                f"To save it: download {f['file_id']})"
            )
    if run["status"] == "failed":
        say(f"! the run failed ({run.get('error')}): {run.get('message', '')}")
        return None, chat_id
    if run["status"] != "done":  # interrupted or cancelled
        by = f" by {run['interrupted_by']}" if "interrupted_by" in run else ""
        say(f"! the run was {run['status']}{by}: {run.get('message', '')}")
        return None, chat_id
    # Replies that ask for tools can come before the answer, so go straight to it.
    before = run["reply_seq"] - 1
    _, page = api.call("GET", f"/v1/chats/{chat_id}/messages?after={before}&limit=1")
    return page["messages"][0]["content"], chat_id


def history(api: Api, chat_id: str, say: Callable[[str], None] = print) -> None:
    after, summarised = 0, 0
    while True:
        status, page = api.call("GET", f"/v1/chats/{chat_id}/messages?after={after}&limit=200")
        if status != 200:
            say(f"! {status}")
            return
        summarised = page["summarised_up_to"]
        for m in page["messages"]:
            mark = "  (summarised for the model)" if m["seq"] <= summarised else ""
            tools = f"  (used {', '.join(m['tools_used'])})" if "tools_used" in m else ""
            say(f"[{m['seq']}] {m['role']}{mark}{tools}: {m['content']}")
            after = m["seq"]
        if not page["has_more"]:
            return


# --- the deployed stack, and signing in --------------------------------------------------


def stack_outputs() -> dict[str, Any]:
    command = ["terraform", f"-chdir={INFRA}", "output", "-json"]
    done = subprocess.run(command, capture_output=True, text=True, check=True, timeout=60)
    out = {name: entry["value"] for name, entry in json.loads(done.stdout).items()}
    if not out:
        raise SystemExit("Terraform has no outputs: run `terraform apply` first.")
    return out


def sign_in(out: dict[str, Any], who: str) -> str:
    """An ID token for a made-up user, created if needed. A new password each time: none stored."""
    import boto3
    from botocore.config import Config

    cognito = boto3.client(
        "cognito-idp",
        region_name=out["region"],
        config=Config(connect_timeout=5, read_timeout=20),
    )
    email, pool = USERS[who], out["user_pool_id"]
    try:
        cognito.admin_create_user(
            UserPoolId=pool,
            Username=email,
            MessageAction="SUPPRESS",  # no email is sent to the made-up address
            UserAttributes=[
                {"Name": "email", "Value": email},
                {"Name": "email_verified", "Value": "true"},
            ],
        )
    except cognito.exceptions.UsernameExistsException:
        pass
    password = secrets.token_urlsafe(24) + "aA1!"  # meets the default password policy
    cognito.admin_set_user_password(
        UserPoolId=pool, Username=email, Password=password, Permanent=True
    )
    signed_in = cognito.admin_initiate_auth(
        UserPoolId=pool,
        ClientId=out["user_pool_client_id"],
        AuthFlow="ADMIN_USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": email, "PASSWORD": password},
    )
    return signed_in["AuthenticationResult"]["IdToken"]


# --- commands ----------------------------------------------------------------------------


def save_key(api: Api) -> int:
    key = getpass.getpass("DeepSeek API key (typing is hidden): ").strip()
    if not key:
        print("Nothing entered.")
        return 1
    status, body = api.call("PUT", "/v1/settings/model-key", {"provider": "deepseek", "key": key})
    print(
        "Saved, encrypted with your KMS key."
        if status == 204
        else f"! {status} {problem_text(body)}"
    )
    return 0 if status == 204 else 1


def talk(api: Api, chat_id: str | None) -> int:
    print("Type a message. Ctrl-D or an empty line ends.")
    while True:
        try:
            text = input("you> ").strip()
        except EOFError:
            return 0
        if not text:
            return 0
        reply, chat_id = converse(api, chat_id, text, show_files=True)
        if chat_id and reply is not None:
            print(f"agent> {reply}   [chat {chat_id}]")


def interrupt(api: Api, chat_id: str, text: str) -> int:
    reply, _ = converse(api, chat_id, text, interrupt=True, show_files=True)
    if reply is not None:
        print(f"agent> {reply}")
    return 0 if reply is not None else 1


def cancel(api: Api, run_id: str) -> int:
    status, body = api.call("POST", f"/v1/runs/{run_id}/cancel")
    print(
        f"run {run_id}: {body['status']}" if status == 200 else f"! {status} {problem_text(body)}"
    )
    return 0 if status == 200 else 1


def show_memory(api: Api, say: Callable[[str], None] = print) -> int:
    status, body = api.call("GET", "/v1/memory")
    if status != 200:
        say(f"! {status} {problem_text(body)}")
        return 1
    for note in body["memories"]:
        say(f"{note['memory_id']}  [{note['kind']}]  {note['text']}")
    if not body["memories"]:
        say("Nothing remembered yet.")
    return 0


def forget(api: Api, memory_id: str | None, say: Callable[[str], None] = print) -> int:
    path = f"/v1/memory/{memory_id}" if memory_id else "/v1/memory"
    status, body = api.call("DELETE", path)
    if status in (200, 204):
        say("Forgotten." if memory_id else f"Forgot {body['deleted']} notes.")
        return 0
    say(f"! {status} {problem_text(body)}")
    return 1


def show_files(api: Api, say: Callable[[str], None] = print) -> int:
    status, body = api.call("GET", "/v1/files")
    if status != 200:
        say(f"! {status} {problem_text(body)}")
        return 1
    for f in body["files"]:
        say(f"{f['file_id']}  {f['created_at']}  {f['name']}  ({f['size']:,} bytes)")
    if not body["files"]:
        say("No files yet.")
    return 0


def _fetch(url: str) -> tuple[bytes, str | None]:
    """The file behind a download link, and its Content-Disposition. The link needs no token."""
    with urllib.request.urlopen(url, timeout=HTTP_SECONDS) as response:
        return response.read(), response.headers.get("Content-Disposition")


def _saved_name(disposition: str | None, file_id: str) -> str:
    """The name the server gave, cut to a bare file name: it never chooses the folder."""
    _, marker, encoded = (disposition or "").partition("filename*=UTF-8''")
    name = Path(urllib.parse.unquote(encoded.split(";")[0])).name if marker else ""
    return name if name not in ("", "..") else f"{file_id}.xlsx"


def download(
    api: Api,
    file_id: str,
    folder: Path,
    say: Callable[[str], None] = print,
    *,
    fetch: Callable[[str], tuple[bytes, str | None]] = _fetch,
) -> int:
    status, body = api.call("GET", f"/v1/files/{file_id}/download")
    if status != 200:
        say(f"! {status} {problem_text(body)}")
        return 1
    data, disposition = fetch(body["url"])
    target = folder / _saved_name(disposition, file_id)
    try:
        with target.open("xb") as out:
            out.write(data)
    except FileExistsError:
        say(f"! {target} is there already: move it first.")
        return 1
    say(f"Saved {target}")
    return 0


def check(out: dict[str, Any]) -> int:
    """Behaviour that only a deployed stack can show. Costs a few cents of DeepSeek at most."""
    results: list[tuple[str, bool, str]] = []

    def record(name: str, passed: bool, detail: str = "") -> None:
        results.append((name, passed, detail))
        print(f"{'PASS' if passed else 'FAIL'}  {name}{('  ' + detail) if detail else ''}")

    def quiet(line: str) -> None:
        print("      " + line)

    anonymous = Api(out["api_url"], None)
    record("no token: API Gateway answers 401", anonymous.call("GET", "/v1/chats")[0] == 401)

    alice = Api(out["api_url"], sign_in(out, "tester"))
    bob = Api(out["api_url"], sign_in(out, "tester2"))

    answer, chat_id = converse(alice, None, "Reply with the single word: pong", quiet)
    record("a prompt starts a chat and gets an answer", answer is not None, (answer or "")[:60])
    if answer is None or chat_id is None:
        return 1
    _, page = alice.call("GET", f"/v1/chats/{chat_id}/messages")
    roles = [m["role"] for m in page["messages"]]
    record("history holds both messages in order", roles == ["user", "assistant"], str(roles))
    record(
        "the chat is listed",
        chat_id in [c["chat_id"] for c in alice.call("GET", "/v1/chats")[1]["chats"]],
    )

    record(
        "another user cannot read it (404)",
        bob.call("GET", f"/v1/chats/{chat_id}/messages")[0] == 404,
    )
    write = bob.call("POST", "/v1/runs", {"prompt": "hi", "chat_id": chat_id})[0]
    if write == 409:  # the second user has no key, so the key check answers before the chat is read
        print("SKIP  another user cannot write to it: the second test user has no saved key")
    else:
        record("another user cannot write to it (404)", write == 404, f"got {write}")
    record(
        "another user's list is empty",
        chat_id not in [c["chat_id"] for c in bob.call("GET", "/v1/chats")[1]["chats"]],
    )

    # Tools: the model cannot know the time by itself, so it has to look.
    question = "What time is it right now in Tokyo, and in Sydney?"
    answer, tools_chat = converse(alice, None, question, quiet)
    _, page = alice.call("GET", f"/v1/chats/{tools_chat}/messages")
    used = [name for m in page["messages"] for name in m.get("tools_used", [])]
    record("a question about the time is answered", answer is not None, (answer or "")[:100])
    record("it was looked up with a tool", "get_current_time" in used, str(used))
    record(
        "the history shows neither thinking nor tool results",
        all(m["role"] != "tool" and "reasoning" not in m for m in page["messages"]),
    )
    answer, _ = converse(alice, tools_chat, "Which two cities did I ask about?", quiet)
    named = answer is not None and "Tokyo" in answer and "Sydney" in answer
    record("the chat carries on after using tools", named, (answer or "")[:60])

    # Interrupting: start a long answer, then change course before it is written.
    status, long_run = alice.call(
        "POST",
        "/v1/runs",
        {"prompt": "Write a story of about 600 words about a lighthouse.", "chat_id": chat_id},
    )
    record("a long answer starts", status == 202, f"got {status}")
    if status == 202:
        answer, _ = converse(
            alice, chat_id, "Never mind. Reply with the single word: done", quiet, interrupt=True
        )
        record("an interrupt gets its own answer", answer is not None, (answer or "")[:60])
        first = alice.call("GET", f"/v1/runs/{long_run['run_id']}")[1]
        _, page = alice.call("GET", f"/v1/chats/{chat_id}/messages")
        texts = [m["content"] for m in page["messages"]]
        if first["status"] == "interrupted":
            record(
                "the cut-off answer was not written, and both messages are kept",
                sum("lighthouse" in t for t in texts) == 1
                and any("Never mind" in t for t in texts),
                f"{len(texts)} messages",
            )
        else:
            print(f"SKIP  the long answer finished ({first['status']}) before it could be cut off")

    # Remembering: said once, learned after the answer, deletable.
    converse(alice, None, "Remember that my favourite drink is tea", quiet)
    notes: list[Any] = []
    for _ in range(MEMORY_WAIT_SECONDS // POLL_SECONDS):
        notes = alice.call("GET", "/v1/memory")[1]["memories"]
        if notes:
            break
        time.sleep(POLL_SECONDS)
    record(
        "what the user asked to remember is remembered",
        bool(notes),
        notes[0]["text"] if notes else "",
    )
    status, wiped = alice.call("DELETE", "/v1/memory")
    record(
        "the user can forget it all",
        status == 200 and alice.call("GET", "/v1/memory")[1] == {"memories": []},
    )

    failed = [name for name, passed, _ in results if not passed]
    print(f"\n{len(results) - len(failed)} of {len(results)} checks passed.")
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Talk to a deployed stack.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("save-key", help="store your DeepSeek key, encrypted")
    commands.add_parser("chats", help="list your chats")
    commands.add_parser("check", help="check the deployed stack behaves")
    commands.add_parser("memory", help="what the agent remembers about you")
    talking = commands.add_parser("talk", help="chat from the terminal")
    talking.add_argument("--chat", help="carry on an existing chat")
    commands.add_parser("history", help="print a chat").add_argument("chat_id")
    interrupting = commands.add_parser("interrupt", help="take over a chat that is still answering")
    interrupting.add_argument("chat_id")
    interrupting.add_argument("text")
    commands.add_parser("cancel", help="stop an answer").add_argument("run_id")
    commands.add_parser("forget", help="forget one note, or all").add_argument(
        "memory_id", nargs="?"
    )
    commands.add_parser("files", help="list the files the agent made")
    commands.add_parser("download", help="save one of them here").add_argument("file_id")
    args = parser.parse_args(argv)

    out = stack_outputs()
    if args.command == "check":
        return check(out)
    api = Api(out["api_url"], sign_in(out, "tester"))
    match args.command:
        case "save-key":
            return save_key(api)
        case "talk":
            return talk(api, args.chat)
        case "history":
            history(api, args.chat_id)
            return 0
        case "interrupt":
            return interrupt(api, args.chat_id, args.text)
        case "cancel":
            return cancel(api, args.run_id)
        case "memory":
            return show_memory(api)
        case "forget":
            return forget(api, args.memory_id)
        case "files":
            return show_files(api)
        case "download":
            return download(api, args.file_id, Path.cwd())
    status, body = api.call("GET", "/v1/chats")
    for chat in body["chats"] if status == 200 else []:
        print(f"{chat['chat_id']}  {chat['updated_at']}  {chat['title']}")
    return 0 if status == 200 else 1


if __name__ == "__main__":
    sys.exit(main())
