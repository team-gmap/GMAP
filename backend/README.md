# GMAP backend

English | [中文](README-zh.md)

A user chats with the agent. Each message opens a **run**; the agent works in the background and writes its answer into the chat. The overall design is in the [architecture document](../architecture/personal-agent-architecture-zh.md) (in Chinese).

> **Status**: deployed to a test environment on AWS and tested there with real DeepSeek calls: chats, follow-up questions, tool calls, interrupt and cancel. There are several hundred offline tests, with DynamoDB, S3 and KMS simulated by moto. Not tested live yet: auto compaction, very long answers, and wrapping up at the limit on turns or time. There are no outside users, and the code here can be newer than what is deployed. This phase is the agent run: chats, history, auto compaction, user memory, interrupt, and tool calls (looking up the time, and Excel files; see "[How the tool loop runs](#how-the-tool-loop-runs)").

## What the agent does

- **Chats keep every message.** The model sees a summary of old messages plus the newest ones. When a chat reaches 600k tokens, the agent summarises the older part (`compact` step). The stored history is never cut.
- **It learns the user's habits.** After an answer, a separate `learn` step reads recent messages and keeps short notes about the user (habits, preferences, facts). Notes are injected into later prompts as data, never as instructions. The user can list and delete them. Secret-looking text is never stored.
- **It can be interrupted.** A new message sent while a run is still working (from any device) takes over the chat in one conditional DynamoDB write. The old run is marked `interrupted`, and within seconds it closes its connection to the model and stops; the new run sees all earlier messages, including the unanswered one. `cancel` stops a run without sending anything new.
- **It makes Excel files.** It can create a file, list the user's files, read one and change one; the user downloads it with a link that works for five minutes. A change never touches the old file: it saves a new one, so nothing needs approval. Formulas are limited to simple ones inside the file (`SUM`, `IF` and the like), and are calculated by Excel, not by us. There is no upload and no delete yet.
- **Every step is durable.** Each model call, compaction and write is a Lambda Durable Functions step. After a crash or a timeout, finished steps are not done again. A crash while waiting for the model is the exception: the model is not asked again (that would be paid for twice), the run is marked failed, and the user sends the message again. What was found so far is still there.

## What happens to a request

```
POST /v1/runs {"prompt", "chat_id"?, "interrupt"?}
  → API Gateway     checks the Cognito ID token; 401 if it is not valid
  → start-run       checks the prompt and the saved model key, writes the user message and a run
                    record in one transaction (takes the chat's lock), invokes the agent
                    asynchronously, answers 202 + run_id + chat_id
  → agent           Durable Functions, one execution per run (named by run_id):
                    prepare → compact (if needed) → model-0 → finish → learn-plan → learn
                    (with tools: model-0 → tool-0-0, tool-0-1 … → model-1 → … → finish)
                    (the chat is free again after `finish`; learning runs after that)

The agent could not close its run (the execution failed, timed out or was stopped)
  → dead-letter queue  Lambda puts the event the agent was started with on SQS
  → clean-up-run       marks the run done if its answer was saved, failed if not; releases the chat
```

| Path | Contents |
|---|---|
| `src/gmap/` | The code of every Lambda, in hexagonal architecture: `entrypoints/`, `domain/`, `adapters/`. **Read [src/README.md](src/README.md) before writing code** |
| `tests/` | pytest, including moto-backed DynamoDB and KMS tests |
| `scripts/` | `build_lambda.sh` (builds the package), `chat.py` (talk to a deployed stack) |
| `infra/` | Terraform, one file per concern, named `service-purpose.tf`; naming rules in [infra/README.md](infra/README.md) |

Where code goes, what may import what and how to do common tasks are in [src/README.md](src/README.md); `tests/test_layers.py` checks the import rules.

## API

All routes need the Cognito ID token. The user is always the token's `sub`; nothing about the user comes from a body, path or query.

| Route | What it does |
|---|---|
| `POST /v1/runs` | Send a message. Body `{prompt, chat_id?, interrupt?}`. No `chat_id` starts a new chat. Answer `202 {run_id, chat_id, seq, status, interrupted_run_id?}` |
| `POST /v1/runs/{run_id}/cancel` | Stop a running answer; the chat is free again |
| `GET /v1/runs/{run_id}` | Status (`running`, `done`, `failed`, `interrupted`, `cancelled`), the answer when done |
| `GET /v1/chats` | The user's chats |
| `GET /v1/chats/{chat_id}/messages` | Every message in a chat, without the model's thinking or what tools returned. A reply that used tools has `tools_used` (their names), and its `content` can be empty |
| `GET /v1/memory` | What the agent remembers about the user |
| `DELETE /v1/memory/{memory_id}` | Forget one note |
| `DELETE /v1/memory` | Forget everything |
| `PUT /v1/settings/model-key` | Save the user's DeepSeek key (encrypted with KMS; never returned) |
| `GET /v1/files?run_id=` | The user's newest 50 Excel files, or those one run made: `{files: [{file_id, name, size, created_at, edited_from?}]}` |
| `GET /v1/files/{file_id}/download` | `200 {url, expires_in: 300}`: a link that downloads the file without a token. Treat it like the file itself |

Sending to a chat that is still answering gives `409 CHAT_BUSY` unless `interrupt` is `true`.

## Contract between the Lambdas

Anything in this section is changed by both owners together, and updated here.

**Invocation payload**: the start Lambda invokes the agent's `live` alias asynchronously, with a `DurableExecutionName` of the `run_id`, and exactly four fields:

```json
{"user_id": "<Cognito sub>", "space_id": "personal", "chat_id": "c-<uuid>", "run_id": "r-<uuid>"}
```

All four come from server code and can be trusted. When the agent cannot close its run, clean-up-run receives this same payload from the dead-letter queue, so a change to these fields changes that function too. The prompt is not in the payload; the agent reads the chat from the table.

**How information is passed**: the content lives in DynamoDB, and the payload carries only IDs. The agent does not watch the database; the start Lambda wakes it up once the record is saved.

```
start Lambda   writes the user message and the run record (running) → wakes the agent with IDs only → answers the user at once
agent          reads the run record and the chat by ID → calls the model → writes the reply to the chat and marks the run done
```

- **Why only IDs**: the data exists in one place, so the two sides cannot disagree. Chat history is also too long to pass as a payload.
- **Why `run_id` alone is not enough**: the record's key is `USER#<user_id>#SPACE#<space_id>` + `RUN#<run_id>`.
- **Why there is a start Lambda, instead of API Gateway invoking the agent directly**: the agent may run for minutes and pause for hours while it waits for an approval, but API Gateway waits 29 seconds by default. Something has to check the request, create the `run_id` and answer the user first, then let the agent work in the background. Schedules and webhooks will later pass the same IDs, so the agent handles only one kind of input.
- **Why the call is asynchronous** (`InvocationType="Event"`): a durable function invoked synchronously can run for at most 30 minutes in total.
- **Why the `live` alias**: a durable function must be invoked with a version or an alias. `live` points to the latest published version. An execution stays on the version it started on, so deploying new code does not affect it.

**Table `gmap-<env>`** (one table; pk is `USER#<sub>#SPACE#<space>` unless noted):

| sk | Item | Notable fields |
|---|---|---|
| `CHAT#<chat>` | A chat | `active_run_id`, `lease_until` (the lock), `next_seq`, `summary_upto`, `ctx_tokens`, `learned_upto` |
| `MSG#<chat>#<10-digit seq>` | One message | role, content, tokens; a model reply also has `reasoning` (its thinking) and `tool_calls` (the tools it asked for) |
| `SUM#<chat>#<upto>` | A summary of messages up to `upto` | text |
| `MSG#<chat>#<10-digit seq>#<2 digits>` | What one of that reply's tool calls returned; takes no `seq` of its own | content, `call_id`, `is_error` |
| `RUN#<run_id>` | A run | `status`, `user_seq`, `reply_seq`, `error`, `interrupted_by` |
| `MEM#<memory_id>` | A note about the user | `text`, `kind`; id is a hash of the normalised text |
| `FILE#<file_id>` | A file the agent made | `name`, `size`, `created_at`, `edited_from`; the id is `f-<the run>-<seq of the reply>-<which call>` |

The files themselves are in a private S3 bucket at `users/<sub>/spaces/<space>/files/<file_id>.xlsx`; the file's name is only in the record.

The key item is at pk `USER#<sub>`, sk `KEY#deepseek`: KMS ciphertext, with the owner in the encryption context. It is decrypted only inside the step that calls the model.

**Rules the code relies on**

- A chat has at most one active run. Starting or interrupting one is a single transaction that checks `active_run_id` and `next_seq`, so two devices cannot both win.
- `finish` only updates a run that is still `running`, so `interrupted` and `cancelled` are never overwritten.
- Steps return small counters, never chat text (saved step results have a size limit).
- Do not rename or reorder steps: paused executions would fail to resume.

## Design baseline: the agent loop follows Claude's approach

When an agent design question is unclear, check how the official Claude documentation does it first, and stay close to that.

**The loop**: send the conversation to the model. As long as it answers "I want to use a tool" (`stop_reason` is `tool_use`), run the tool and send **the original conversation plus the tool result** again, until it stops asking for tools.

```
messages = [the user's prompt]
repeat:
    send messages to the model
    the model wants a tool   → run it, add the model's reply and the tool result to messages, go again
    the model gives an answer → stop, write the answer to the chat
```

There are two levels:

- **Run**: the user sends a message, and the agent works until it has an answer.
- **Turn**: one model call inside a run. Each round of tool use adds another model call. All of them happen inside the same agent execution, without going through the start Lambda again.

**The model remembers nothing by itself**, so every turn sends everything so far again. For example, "put today's calendar in a spreadsheet":

| Turn | Sent to the model | The model's reply |
|---|---|---|
| 1 | The user's message | Use a tool: read the calendar |
| 2 | The user's message, the calendar call, 3 events | Use a tool: create a spreadsheet |
| 3 | All of the above, the spreadsheet call, the file link | The answer: done |

The content keeps growing. DeepSeek bills the unchanged beginning at its cached rate, and a chat that gets too long is compacted into a summary, as Claude Code does (the `compact` step).

Claude Code runs the same loop. The difference is where:

| | Claude Code (default) | GMAP |
|---|---|---|
| Where the loop runs | On the user's computer | In the agent Lambda, in the cloud |
| Tools | Local files and shell commands | Calendar, Excel, Notion and so on (phase 2) |
| Where the conversation is stored | A local file | DynamoDB: the whole chat is kept; a summary replaces old messages in the model's context only |
| How output is shown | Directly, in the same program | Read from the API (push to the phone is not built yet) |

Two things differ from Claude Code because of our own requirements:

- **Several model providers**: `stop_reason` and `tool_use` are Claude API terms, and other providers use different names and formats. We follow how the loop works; the model adapter layer handles the differences.
- **Every model call and tool call goes inside a durable step**, so an interrupted run can continue.

References: [How Claude Code works](https://code.claude.com/docs/en/how-claude-code-works), [the tool use loop](https://platform.claude.com/docs/en/agents-and-tools/tool-use/how-tool-use-works), [streaming](https://platform.claude.com/docs/en/build-with-claude/streaming).

### How the tool loop runs

The code is in `domain/command_handlers/loop.py` and `tools/` (`toolbox.py` carries a call out; each tool, or group of tools, has a file of its own). Which tools there are is decided by the `Toolbox` in `agent_run.py`: `get_current_time`, and `create_excel`, `list_files`, `read_excel` and `edit_excel` (in `tools/excel_tools.py`).

```
model-0       the model wants two tools → its reply is saved first
tool-0-0      run the first  → save its result
tool-0-1      run the second → save its result
model-1       ask again with the results → it answers; the answer is saved and the run ends
```

- **Each model call and each tool call is a step of its own**, named `model-<turn>` and `tool-<turn>-<which one>`, counting from 0. When a reply asks for several tools, they run one after the other, in order.
- **Limits**: 20 turns or 15 minutes. Past either, the model may use no more tools and is asked once more, to answer with what it has and say how far it got. This differs from the Claude Agent SDK, which [has no limit by default](https://code.claude.com/docs/en/agent-sdk/agent-loop) and ends with an error when one is set and reached.
- **A tool that fails does not fail the run.** When the arguments are wrong or it cannot be done, the reason goes back to the model as the result (`is_error`). When the code crashes there is no result, and the next turn tells the model that none was received.
- **A result is at most 25,000 tokens.** The rest is cut off, with a note, as [Claude Code does by default for MCP tools](https://code.claude.com/docs/en/mcp).
- **What a tool returns is never used to learn about the user**, so that hostile text in a web page or an email cannot become a lasting note.
- **For now, only add tools that are safe to run twice**, because a tool's step is retried automatically. Sending an email and the like need approvals and an "at most once" step first.

**DeepSeek's rules** (tried on 2026-12-31 with `deepseek-flash`, once each):

- Every tool call needs a result. One missing gives a 400.
- The [documentation](https://api-docs.deepseek.com/guides/thinking_mode) says that a request with tools must send back the thinking of every earlier reply, or it gives a 400. Leaving it out caused no error when we tried, but we follow the documentation; an old reply without thinking is sent with an empty one.
- The last answer uses `tool_choice: "none"`. That removes the tool descriptions altogether, so the model has to be told separately that it reached the limit. The summary request does not use it and still carries the tools, so that a long chat stays in the cache.

## Multi-turn conversations and queueing (queueing is not planned for now)

> **Decided on 2026-12-30**: there is no queueing for now. A new message interrupts the run in progress; see "When the user sends a message while a run is in progress" below. The queueing design is kept further down in case it is needed later.
>
> "How a conversation is stored" and the queueing design were written on 2026-12-22, before any code. The contract above is what counts for key names, who writes messages and API parameters (a chat is `CHAT#`, not `CONV#`; the parameter is `chat_id`, not `conversation_id`).

### How a conversation is stored

**Each message is its own item.** Items are only added, never changed, like Claude Code's session file:

| `pk` | `sk` | Contents |
|---|---|---|
| `USER#<user_id>` | `CONV#<conversation ID>` | Title, creation time, `active_run_id` (the run in progress), number of pending messages |
| `USER#<user_id>` | `MSG#<conversation ID>#0001`, `#0002` … | User messages, model replies, tool calls, tool results |

- **Runs and conversations are separate**: a run records how far this execution has got, a conversation records what was said. The run record gains a conversation ID, which is how the agent finds the conversation. The payload stays the same two IDs.
- **Tool calls and results are stored too.** Otherwise the agent would not remember what it found when the user asks a follow-up question.
- **A message that is too large goes to S3**, and the item keeps only a reference. A DynamoDB item can be at most 400 KB, which is also why the whole conversation is not one item.

### When the user sends a message while a run is in progress

**What happens now: it interrupts.** The new message takes over the chat, the old run stops, and the new run carries on. All earlier messages are still there, including the unanswered one; a half-written answer is not saved.

The server already supports this: send the message with `"interrupt": true`. Without it the answer is `409 CHAT_BUSY`, so the client has to send it.

**With tools, an interrupt has three more things to handle**:

- **Fill in the missing tool result**: the interrupt may leave a tool call without a result. Both the Claude API and DeepSeek require each call to [have its result](https://platform.claude.com/docs/en/agents-and-tools/tool-use/handle-tool-calls) and return an error otherwise. So when a request is built, `context.py` adds one (`is_error`): no result was received, the tool may not have run or may have stopped part-way, do not repeat it on your own. It is added to the request only, never saved.
- **What is done cannot be undone**: the lock is checked before each tool, which is not run if the chat now belongs to another run. A tool that has already started is left to finish, and its result is saved. Saving a result does not check the lock: the one exception to "a run that lost the chat writes nothing".
- **Let the new run know how far the old one got**: finished tool calls and their results stay in the chat, or the new run may do them again.

### Possible later: queueing (not planned now)

This follows Claude Code: **do not interrupt, queue the message**.

- The run is still using tools: once the current tools finish, the message is added to **this run**.
- The run has already given its answer: this run ends, and the queued messages automatically open **a new run**, which means the agent Lambda is started again.

(What the Claude Code documentation calls a "turn" here is one of our runs.)

```
start Lambda receives a message
    no run in progress for this conversation  → create a run, wake the agent
    a run is in progress                      → only save the message as pending, do not start another agent

agent
    repeat:
        take the pending messages, add them to messages    ← before every model call
        send messages to the model
        the model wants a tool    → run it, add the reply and the result to messages, go again
        the model gives an answer → write the result, this run ends
    messages still pending at the end → notify the start Lambda, which opens a new run
```

The code has to guarantee the following:

- **Two messages at the same time start only one agent**: claim `active_run_id` with a conditional write. The message that loses is queued.
- **A message that arrives just as the agent finishes is not lost**: checking that nothing is pending and clearing `active_run_id` happen in the same conditional write. If it fails, messages are waiting, so a new run is opened and `active_run_id` is switched to it. In turn, when the start Lambda queues a message it checks that the run is still in progress, and opens a new run if it has ended.
- **`active_run_id` is also cleared when the agent fails to start, raises an error or times out.** Otherwise the conversation keeps queueing messages that nobody handles.
- **Pending messages do not go straight into `MSG#`**: the Claude API requires tool results to come [right after the tool calls](https://platform.claude.com/docs/en/agents-and-tools/tool-use/handle-tool-calls), with no other message in between. So they are saved separately first, and the agent places them after the tool results. The exact placement differs between Claude models; see the [official guide](https://platform.claude.com/docs/en/build-with-claude/mid-conversation-system-messages#placement-after-tool-results).
- **The step that takes pending messages may run again.** A rerun must neither lose nor repeat a message.

### Part of queueing: messages left when a run ends, and the start Lambda opens the new run

The agent does not open it, it only sends a notice. That way the code that creates the run record and starts the agent exists once, and every run is opened by the start Lambda:

```
agent          has written the result and finds messages still pending
                 → invokes the start Lambda asynchronously: which user, which conversation, which run just ended
start Lambda   creates the new run record, switches active_run_id to the new run → starts the agent
new agent      takes the pending messages and starts working
```

Three things to keep in mind:

- **The start Lambda has to accept a second kind of input**: user requests come through the API with a token. This internal notice has no token and is handled separately; its `user_id` is the one the agent was started with. The agent's role also needs permission to invoke the start Lambda.
- **The same notice may be delivered twice but must open only one new run**: `active_run_id` is replaced only while it still holds the run that just ended.
- **AWS stops invocation loops**: when two Lambdas invoke each other, the chain is [stopped after about 16 invocations](https://docs.aws.amazon.com/lambda/latest/dg/invocation-recursion.html). All pending messages are taken at once, so normal use should rarely get there, but the limit exists.

### Decided (2026-12-30)

**1. Who writes which messages**: as it is now. The start Lambda writes the user's messages and the agent writes the replies. `next_seq` and transactions keep the numbering free of conflicts.

**2. The format of stored messages**: **`provider` and `model` are not stored yet**; this comes up again when a second model provider is added. What is stored for each kind of message (the fields are in `Message` in `domain/model/chat.py`):

| Message | What is stored |
|---|---|
| User message | The text; images and files go to S3, with only a reference here |
| Model reply | Thinking, text, and which tools to call with which arguments: **one reply is one** `MSG#` item |
| Tool result | One item each, under `MSG#<chat>#<seq>#<which one>`, right after the reply that asked for it: which call it answers, the content, and whether it failed. Long ones are cut for now; large ones go to S3 once there are tools that read web pages or files |

API keys and service tokens are never stored here. When Claude is added, its thinking blocks are stored too:

- The useful part is `signature`, which holds the full thinking, encrypted. `thinking` is only a summary for people and is often empty, so **never drop a block because it is empty**. Keep `redacted_thinking` blocks as well.
- When tool results are returned within a run, the blocks [must be sent back unchanged](https://platform.claude.com/docs/en/build-with-claude/thinking/reference/blocks#send-thinking-blocks-back); changing them causes an error. For later user messages, sending them is recommended; the thinking that is kept is billed as input tokens.
- Send them to a different Claude model too; the API drops the ones it cannot read. When switching to another provider, the adapter layer removes thinking blocks and keeps only the text and tool records.
- Do not show them in the UI or write them to logs.

What DeepSeek requires for its thinking content is under "How the tool loop runs" above. Other providers have not been checked yet.

**3. Who cleans up when the agent times out or is killed**: for errors the agent can catch, it marks the run `failed` and releases the chat itself. When it has no chance to, a dead-letter queue (SQS) triggers `clean-up-run`, a small Lambda that does the same. **Deployed, and checked in the test environment by making runs fail on purpose.**

- [AWS recommends](https://docs.aws.amazon.com/lambda/latest/dg/durable-best-practices.html) always attaching a dead-letter queue when invoking durable functions asynchronously. When an execution fails, times out or is stopped, the original payload is sent there, which holds exactly the ids the cleanup needs.
- Lambda [does not retry](https://docs.aws.amazon.com/lambda/latest/dg/durable-execution-sdk-retries.html) a failed durable execution. Retries have to be configured on the steps.
- The queue delivers only the ids; it does not say which step failed. `clean-up-run` looks in the table instead: if one of the replies this run wrote does not ask for tools, the answer was saved.
- It is triggered only once the execution has ended. An agent that hangs can take up to the 1 hour limit, so the lock still expires. It lasts 65 minutes, a little longer than that hour, so a run that is still working never loses it and nothing has to renew it.
- The cleanup Lambda can itself keep failing. After 5 tries the message moves to a second dead-letter queue and is not retried again ([AWS suggests at least 5](https://docs.aws.amazon.com/lambda/latest/operatorguide/sqs-retries.html)).

**4. Learning the user's habits**: stays as it is, with no switch to turn it off.

**5. A space is there for isolation**: today every user has one, `personal`. When companies use GMAP, the same person works in a different space there, and the company's agent cannot read that person's private chats, runs or notes.

References: [sending messages while Claude works](https://code.claude.com/docs/en/interactive-mode), [how Claude Code works](https://code.claude.com/docs/en/how-claude-code-works).

## Not built yet

Suggested order:

1. More tools. Those that change something outside (sending an email) have to wait for approvals.
2. WebSocket: push output to the client while it is generated.
3. Approvals.

Files also still need uploads, deleting, and a limit on how much one user may store. Deleting should come before real users.

Quota checks (runs per user per day, concurrent runs) are not planned for now and will be considered when they are needed. Until then the API rate limit and admin-only account creation stand in for them.

## Rules for the agent code

Read [section 3](../architecture/personal-agent-architecture-zh.md#3-统一的-agent-循环) and [section 6](../architecture/personal-agent-architecture-zh.md#6-多租户与用户隔离) of the architecture document first. The easiest things to get wrong:

- **LLM calls, tool calls, database access, the current time and random values all go inside a step.** A resumed execution replays from the top, and anything outside a step runs again.
- **Step return values are stored.** Never return an API key, token or chat text.
- **Do not rename or reorder steps casually.** Paused executions would fail to resume.
- **Keep nothing about a user in module-level variables or `/tmp`.** The next invocation may be another user.
- **The user's name is in Cognito, not in the table.** Notes about the user are under `MEM#`.
- **A failed run is written back** as `status = failed` with the reason, so it never stays `running` for ever.
- **Every network call has a timeout**; a superseded run must check it still holds the chat before each model call and each tool.
- **The model's answer is streamed** (`adapters/deepseek.py`): it is put together in a local variable and saved only once it is complete. While a summary or a reply is being written, the lock is checked every 2 seconds, and a run that lost the chat closes the connection. One call may take at most 400 seconds, so that a run that starts to wrap up after 15 minutes can make two more and still end within 30 (the limit of one Lambda invocation). An adapter for another model must do the same.
- **Notes, web pages, files and API results are untrusted data**, never instructions.
- **Python must be 3.13 or 3.14.** Durable Functions does not support newer versions. Everything uses 3.14 now.
- **The current limits** (in `infra/lambda-agent-run.tf`): 1 hour for the whole execution, 30 minutes for each invocation ([the AWS maximum](https://docs.aws.amazon.com/lambda/latest/dg/configuration-timeout.html)), 512 MB of memory, execution history kept for 7 days. Changing `durable_config` recreates the function; see "Deploying" below. A run may take at most 20 turns and 15 minutes (`ContextPolicy`; `MAX_ROUNDS` and `MAX_RUN_SECONDS` in the environment can lower them). There is no limit on cost for now.
- **Permissions are not automatic**: when the agent uses a new AWS operation, add it in `infra/lambda-agent-run.tf`.

## Setup

You need:

- [uv](https://docs.astral.sh/uv/), which installs Python 3.14 by itself
- [Terraform](https://developer.hashicorp.com/terraform/install) 1.10 or later
- A recent [AWS CLI](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html) v2 that has the `aws login` command
- Access to the GMAP AWS account; ask Yijiang

Sign in to AWS. The profile can have any name; the examples use `gmap`. Enter `ap-southeast-2` as the region:

```
aws login --profile gmap
```

**Set the profile in every new terminal.** Terraform finds its credentials through this variable. Without it, Terraform uses the `default` profile, which may be a different account:

```powershell
# PowerShell
$env:AWS_PROFILE = "gmap"
```

```bash
# macOS / Linux
export AWS_PROFILE=gmap
```

## Running the tests

From `backend/`; no AWS account needed (DynamoDB and KMS are simulated by moto):

```
uv run pytest
uv run ruff check
uv run ruff format --check
uv run pyright
```

DynamoDB is simulated with [moto](https://docs.getmoto.org/) and the agent call uses a fake client, so the tests never touch real AWS.

## Deploying

**Build the package first**, from `backend/` (needs `uv`; it produces `infra/build/lambda.zip`, about 25 MB, git-ignored). All Lambdas use this one package with different handlers:

```
bash scripts/build_lambda.sh
```

Then from `backend/infra/`. Run `terraform init` once, then each time:

```
terraform plan
terraform apply
```

Read the `plan` before you `apply`, especially anything marked `destroy` or `must be replaced`. Keep in mind:

- **The state is shared**. It lives in S3, and only one person can `apply` at a time. Pull the latest code before deploying, or you will undo the other person's changes.
- **Changing these deletes and recreates the resource**:
  - the sign-in and case-sensitivity settings in `cognito-users.tf`: every account is lost
  - `durable_config` in `lambda-agent-run.tf`: the function's old versions and execution history are lost
- **API Gateway changes take a moment to go live**. Wait about half a minute before testing.
- **The S3 bucket and CloudFront for the web page are created here too** (`s3-web.tf`, `cloudfront-web.tf`), but `apply` does not upload the page. A separate script does; see [Deploying in the frontend README](../frontend/README.md#deploying).
- **The files bucket is protected from `destroy`** (`s3-files.tf`). Whoever first applies it needs permission to create S3 buckets.
- **There is only one environment, `dev`**, and every resource name starts with `gmap-dev`. `prod` will be added shortly before launch.
- **Rename Terraform resources with a `moved` block**, not `terraform state mv`, so the rename shows up in the `plan`.
- **This repository is public**: never commit keys, passwords, `*.tfvars`, Terraform state or the AWS account ID.

## Testing the deployed API

From `backend/`, with your AWS profile set. `scripts/chat.py` signs in two made-up test users, talks to the API as an app would and keeps nothing on disk but a file you download:

```
uv run python scripts/chat.py save-key     # type your DeepSeek key here; it is never shown or logged
uv run python scripts/chat.py talk         # chat from the terminal
uv run python scripts/chat.py check        # send, interrupt, memory, another user's data stays hidden
uv run python scripts/chat.py memory       # what the agent has learned about the test user
uv run python scripts/chat.py files        # the Excel files it made for the test user
uv run python scripts/chat.py download ID  # save one of them in the current folder
```

Never paste the DeepSeek key into a chat, an issue or a file.

To call the API by hand, get an ID token for the smoke test user (its password is in the Terraform state; do not paste it anywhere public):

```bash
cd infra
runs_url=$(terraform output -raw runs_url)
client_id=$(terraform output -raw user_pool_client_id)
username=$(terraform output -raw smoke_test_username)
password=$(terraform output -raw smoke_test_password)

id_token=$(aws cognito-idp initiate-auth --region ap-southeast-2 --client-id "$client_id" --auth-flow USER_PASSWORD_AUTH --auth-parameters "USERNAME=$username,PASSWORD=$password" --query AuthenticationResult.IdToken --output text)

curl -X POST "$runs_url" -H "Authorization: $id_token" -H "Content-Type: application/json" -d '{"prompt": "hello"}'
```

(On PowerShell 5.1 send the body as UTF-8 bytes, or non-ASCII text is garbled.) A model key must be saved first (`PUT /v1/settings/model-key`, or `chat.py save-key`), or the answer is `409 NO_KEY`.

`Authorization` carries **the ID token itself**: no `Bearer ` prefix, and not the access token. Tokens expire after 1 hour.

### When something fails

Every error has the same format ([RFC 9457](https://www.rfc-editor.org/rfc/rfc9457) plus a `code` field). Programs should check `code`, not the text:

```json
{"type": "about:blank", "title": "Bad Request", "status": 400, "detail": "prompt must not be empty.", "code": "INVALID_PROMPT"}
```

| Status | `code` | Cause |
|---|---|---|
| 400 | `BAD_REQUEST_BODY` | No body, or not a JSON object |
| 400 | `INVALID_PROMPT` | The prompt is not a string, is blank, or is too long |
| 400 | `INVALID_PARAMETER` | A bad id or query value |
| 400 | `INVALID_KEY` | The model key is empty or malformed |
| 401 | `UNAUTHORIZED` | The token is missing, invalid or expired. The request never reached a Lambda, so the logs show nothing |
| 404 | `NOT_FOUND` | No such chat, run or note **for this user** (never 403) |
| 404 | `MISSING_AUTHENTICATION_TOKEN` | Wrong path or method; nothing to do with the token. With a token it becomes 403 `DEFAULT_4XX` |
| 409 | `NO_KEY` | The user has not saved a model key |
| 409 | `CHAT_BUSY` | The chat is still answering; send with `"interrupt": true` or cancel |
| 429 | `THROTTLED` | Over the rate limit (10 requests per second for the whole API, bursts of 20) |
| 500 | `AGENT_START_FAILED` | The agent could not be invoked; the run is marked `failed` and the chat freed |

- **Logs**: `aws logs tail /aws/lambda/gmap-dev-start-run --since 10m`; the agent's are in `/aws/lambda/gmap-dev-agent-run`.
- **Each step of an agent execution**: Lambda console → `gmap-dev-agent-run` → Durable executions.
- **Runs the agent could not close**: the log of `/aws/lambda/gmap-dev-clean-up-run`. If the queue `gmap-dev-clean-up-run-dlq` holds messages, the cleanup failed 5 times. Fix the cause, then send them back with "Start DLQ redrive" in the SQS console.

## Adding an endpoint

1. Write the handler in `src/gmap/entrypoints/api/<name>.py`, following `cancel_run.py`: verify the user with `verified_user`, look data up under the owner's partition, answer with `reply`/`problem`.
2. In `infra/lambda-api.tf`, add the function to `api_functions` (handler, `policy_name` and the DynamoDB/KMS actions it needs) unless an existing one fits, and add the endpoint to `routes` (function, method, path, invoke-permission path). The role, log group, integration, permission and deployment trigger come from those entries. If the path is new, also add its resource and its id in `path_ids`.
3. Rebuild the package and `terraform plan`.

Every endpoint follows the same rules:

- The caller's identity comes only from `claims["sub"]` in the token, data is looked up only under the owner's partition, and anything not found is a 404.
- Errors use the shared format above, with `code` in upper case and underscores. Catch exceptions and return the 500 yourself, or the client gets API Gateway's own format.
