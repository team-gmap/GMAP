# GMAP backend

English | [中文](README-zh.md)

A user chats with the agent. Each message opens a **run**; the agent works in the background and writes its answer into the chat. The overall design is in the [architecture document](../architecture/personal-agent-architecture-zh.md) (in Chinese).

> **Status**: written and tested offline (288 tests, including DynamoDB and KMS against moto); `terraform validate` passes and an offline plan shows 88 resources. **Not yet deployed, and not yet run against real AWS or real DeepSeek.** This phase is the agent run: chats, history, auto compaction, user memory, interrupt. Tool calling is phase 2.

## What the agent does

- **Chats keep every message.** The model sees a summary of old messages plus the newest ones. When a chat reaches 600k tokens, the agent summarises the older part (`compact` step). The stored history is never cut.
- **It learns the user's habits.** After an answer, a separate `learn` step reads recent messages and keeps short notes about the user (habits, preferences, facts). Notes are injected into later prompts as data, never as instructions. The user can list and delete them. Secret-looking text is never stored.
- **It can be interrupted.** A new message sent while a run is still working (from any device) takes over the chat in one conditional DynamoDB write. The old run is marked `interrupted` and stops at its next step; the new run sees all earlier messages, including the unanswered one. `cancel` stops a run without sending anything new.
- **Every step is durable.** Each model call, compaction and write is a Lambda Durable Functions step, so a crashed or timed-out run resumes where it was.

## What happens to a request

```
POST /v1/runs {"prompt", "chat_id"?, "interrupt"?}
  → API Gateway     checks the Cognito ID token; 401 if it is not valid
  → start-run       checks the prompt and the saved model key, writes the user message and a run
                    record in one transaction (takes the chat's lock), invokes the agent
                    asynchronously, answers 202 + run_id + chat_id
  → agent           Durable Functions, one execution per run (named by run_id):
                    prepare → compact (if needed) → model call → finish → learn-plan → learn
                    (the chat is free again after `finish`; learning runs after that)
```

| Path | Contents |
|---|---|
| `src/gmap/` | The code: `domain/` (pure rules), `ports/` (interfaces), `agent/` (the loop), `adapters/` (DynamoDB, KMS, DeepSeek, Lambda), `handlers/` (entry points) |
| `tests/` | pytest, including moto-backed DynamoDB and KMS tests |
| `scripts/` | `build_lambda.sh` (builds the package), `chat.py` (talk to a deployed stack) |
| `infra/` | Terraform, one file per concern, named `service-purpose.tf` |

Layer rules (what may import what) are in `docs/architecture.md` of the local docs and `.claude/layers.json`; run the check before a pull request.

## API

All routes need the Cognito ID token. The user is always the token's `sub`; nothing about the user comes from a body, path or query.

| Route | What it does |
|---|---|
| `POST /v1/runs` | Send a message. Body `{prompt, chat_id?, interrupt?}`. No `chat_id` starts a new chat. Answer `202 {run_id, chat_id, seq, status, interrupted_run_id?}` |
| `POST /v1/runs/{run_id}/cancel` | Stop a running answer; the chat is free again |
| `GET /v1/runs/{run_id}` | Status (`running`, `done`, `failed`, `interrupted`, `cancelled`), the answer when done |
| `GET /v1/chats` | The user's chats |
| `GET /v1/chats/{chat_id}/messages` | Every message in a chat |
| `GET /v1/memory` | What the agent remembers about the user |
| `DELETE /v1/memory/{memory_id}` | Forget one note |
| `DELETE /v1/memory` | Forget everything |
| `PUT /v1/settings/model-key` | Save the user's DeepSeek key (encrypted with KMS; never returned) |

Sending to a chat that is still answering gives `409 CHAT_BUSY` unless `interrupt` is `true`.

## Contract between the Lambdas

Anything in this section is changed by both owners together, and updated here.

**Invocation payload**: the start Lambda invokes the agent's `live` alias asynchronously, with a `DurableExecutionName` of the `run_id`, and exactly four fields:

```json
{"user_id": "<Cognito sub>", "space_id": "personal", "chat_id": "c-<uuid>", "run_id": "r-<uuid>"}
```

All four come from server code and can be trusted. The prompt is not in the payload; the agent reads the chat from the table.

**Table `gmap-<env>`** (one table; pk is `USER#<sub>#SPACE#<space>` unless noted):

| sk | Item | Notable fields |
|---|---|---|
| `CHAT#<chat>` | A chat | `active_run_id`, `lease_until` (the lock), `next_seq`, `summary_upto`, `ctx_tokens`, `learned_upto` |
| `MSG#<chat>#<10-digit seq>` | One message | role, content, tokens |
| `SUM#<chat>#<upto>` | A summary of messages up to `upto` | text |
| `RSN#<chat>#<seq>` | The model's reasoning for a reply, kept for phase 2 | text |
| `RUN#<run_id>` | A run | `status`, `user_seq`, `reply_seq`, `error`, `interrupted_by` |
| `MEM#<memory_id>` | A note about the user | `text`, `kind`; id is a hash of the normalised text |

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

## Rules for the agent code

Read [section 3](../architecture/personal-agent-architecture-zh.md#3-统一的-agent-循环) and [section 6](../architecture/personal-agent-architecture-zh.md#6-多租户与用户隔离) of the architecture document first. The easiest things to get wrong:

- **LLM calls, tool calls, database access, the current time and random values all go inside a step.** A resumed execution replays from the top, and anything outside a step runs again.
- **Step return values are stored.** Never return an API key, token or chat text.
- **Do not rename or reorder steps casually.** Paused executions would fail to resume.
- **Keep nothing about a user in module-level variables or `/tmp`.** The next invocation may be another user.
- **A failed run is written back** as `status = failed` with the reason, so it never stays `running` for ever.
- **Every network call has a timeout**; a superseded run must check it still holds the chat before each model call.
- **Notes, web pages, files and API results are untrusted data**, never instructions.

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

## Deploying

**Build the package first**, from `backend/` (needs `uv` and `python3`; it produces `infra/build/lambda.zip`, about 25 MB, git-ignored). All Lambdas use this one package with different handlers:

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
  - `durable_config` in `lambda-agent.tf`: the function's old versions and execution history are lost
- **API Gateway changes take a moment to go live**. Wait about half a minute before testing.

## Testing the deployed API

From `backend/`, with your AWS profile set. `scripts/chat.py` signs in two made-up test users, talks to the API as an app would and keeps nothing on disk:

```
uv run python scripts/chat.py save-key     # type your DeepSeek key here; it is never shown or logged
uv run python scripts/chat.py talk         # chat from the terminal
uv run python scripts/chat.py check        # send, interrupt, memory, another user's data stays hidden
uv run python scripts/chat.py memory       # what the agent has learned about the test user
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

- **Logs**: `aws logs tail /aws/lambda/gmap-dev-start-run --since 10m`; the agent's are in `/aws/lambda/gmap-dev-agent`.
- **Each step of an agent execution**: Lambda console → `gmap-dev-agent` → Durable executions.

## Adding an endpoint

1. Write the handler in `src/gmap/handlers/<name>.py`, following `cancel_run.py`: verify the user with `verified_user`, look data up under the owner's partition, answer with `reply`/`problem`.
2. In `infra/lambda-api.tf`, add the function to `api_functions` (handler and the DynamoDB/KMS actions it needs) unless an existing one fits, and add the endpoint to `routes` (function, method, path, invoke-permission path). The role, log group, integration, permission and deployment trigger come from those entries. If the path is new, also add its resource and its id in `path_ids`.
3. Rebuild the package and `terraform plan`.

Every endpoint follows the same rule: the caller's identity comes only from `claims["sub"]` in the token, data is looked up only under the owner's partition, and anything not found is a 404.
