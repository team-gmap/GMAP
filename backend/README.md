# GMAP backend

English | [中文](README-zh.md)

A user sends a prompt, the backend opens a **run**, the agent works in the background, and the result is written back to the database. The overall design is in the [architecture document](../architecture/personal-agent-architecture-zh.md) (in Chinese).

> **Status**: the backbone works end to end and is deployed (Sydney, `dev` environment). Both Lambdas are mocks: the agent returns a canned reply and does not call an LLM yet.

## What happens to a request

```
POST /v1/runs
  → API Gateway       checks the Cognito ID token; 401 if it is not valid
  → start Lambda      checks the prompt, writes the run record (running), invokes the agent
                      asynchronously, answers 202 + run_id at once
  → agent Lambda      Durable Functions: reads the run record → runs the agent → writes the result (done)
```

| Path | Contents | Owner |
|---|---|---|
| `functions/start_run/` | Start Lambda | Yijiang |
| `functions/agent/` | Main agent Lambda | David |
| `tests/` | pytest; covers the start Lambda only for now | |
| `infra/` | Terraform, one file per concern, named `service-purpose.tf` | |

## Contract between the two Lambdas

Anything in this section is changed by both owners together, and updated here.

**Invocation payload**: the start Lambda invokes the agent's `live` alias asynchronously with exactly two fields:

```json
{"user_id": "<Cognito sub>", "run_id": "r-<uuid>"}
```

Both come from server code and can be trusted. The prompt is not in the payload; the agent reads it from the run record.

**How information is passed**: the content lives in DynamoDB, and the payload carries only IDs. The agent does not watch the database; the start Lambda wakes it up once the record is saved.

```
start Lambda   writes the run record (prompt, running) → wakes the agent with the two IDs → answers the user at once
agent          reads the run record with the two IDs → runs the loop → writes result and done to the run record
```

- **Why only IDs**: the data exists in one place, so the two sides cannot disagree. Chat history will also be too long to pass as a payload.
- **Why both IDs**: the record's key is `USER#<user_id>` + `RUN#<run_id>`, so `run_id` alone cannot find it.
- **Why there is a start Lambda, instead of API Gateway invoking the agent directly**: the agent may run for minutes and pause for hours while it waits for an approval, but API Gateway waits 29 seconds by default. Something has to check the request, create the `run_id` and answer the user first, then let the agent work in the background. Schedules and webhooks will later pass the same two IDs, so the agent handles only one kind of input.
- **Why the call is asynchronous** (`InvocationType="Event"`): a durable function invoked synchronously can run for at most 30 minutes in total.
- **Why the `live` alias**: a durable function must be invoked with a version or an alias. `live` points to the latest published version. An execution stays on the version it started on, so deploying new code does not affect it.

**Run record** (DynamoDB table `gmap-dev`):

| Field | Written by | Value |
|---|---|---|
| `pk` / `sk` | start Lambda | `USER#<user_id>` / `RUN#<run_id>` |
| `run_id` | start Lambda | `r-<uuid>` |
| `trigger` | start Lambda | `user` (later also `schedule`, `webhook`) |
| `prompt` | start Lambda | The user's input, at most 20000 characters |
| `status` | both | `running` → `done` or `failed` (later also `waiting_approval`) |
| `result` | agent | The final reply |
| `error` | both | Why it failed |
| `created_at` / `updated_at` | both | ISO 8601, UTC |

## Design baseline: the agent loop follows Claude's approach

When an agent design question is unclear, check how the official Claude documentation does it first, and stay close to that.

**The loop**: send the conversation to the model. As long as it answers "I want to use a tool" (`stop_reason` is `tool_use`), run the tool and send **the original conversation plus the tool result** again, until it stops asking for tools.

```
messages = [the user's prompt]
repeat:
    send messages to the model
    the model wants a tool   → run it, add the model's reply and the tool result to messages, go again
    the model gives an answer → stop, write the answer to the run record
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

The content keeps growing. Later, prompt caching will cut the cost of resending it, and conversations that get too long will be compacted into a summary, as Claude Code does. Neither is built yet.

Claude Code runs the same loop. The difference is where:

| | Claude Code (default) | GMAP |
|---|---|---|
| Where the loop runs | On the user's computer | In the agent Lambda, in the cloud |
| Tools | Local files and shell commands | Calendar, Excel, Notion and so on |
| Where the conversation is stored | A local file, one line per message | DynamoDB, one item per message (not built yet) |
| How output is shown | Directly, in the same program | Pushed from the cloud to the phone (the WebSocket is not built yet) |

Two things differ from Claude Code because of our own requirements:

- **Several model providers**: `stop_reason` and `tool_use` are Claude API terms, and other providers use different names and formats. We follow how the loop works; the model adapter layer handles the differences.
- **Every model call and tool call goes inside a durable step**, so an interrupted run can continue.

References: [How Claude Code works](https://code.claude.com/docs/en/how-claude-code-works), [the tool use loop](https://platform.claude.com/docs/en/agents-and-tools/tool-use/how-tool-use-works), [streaming](https://platform.claude.com/docs/en/build-with-claude/streaming).

## Multi-turn conversations and queueing (design only, no code yet)

> How messages are stored, that new messages are queued, and who opens the next run are decided. The five items in the last part are recommendations, **waiting for David to confirm** before any code is written.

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

### Messages still queued when a run ends: the start Lambda opens the new run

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

### Recommendations (waiting for David to confirm)

**1. Who writes which messages**: the start Lambda writes only pending messages, including the first one; the agent writes everything under `MSG#`. With a single writer, order and numbering cannot conflict.

**2. The format of stored messages**: user messages and tool results use our own format. **Model replies are stored exactly as received**, and the model adapter layer converts them when the provider changes.

| Message | What is stored |
|---|---|
| User message | The text; images and files go to S3, with only a reference here |
| Model reply | Thinking blocks, text, and which tool to call with which arguments, all exactly as received |
| Tool result | Which call it answers, the content, and whether it failed; large results go to S3, with only a reference here |

Every message also has the same common fields: `role`, `provider`, `model`, `run_id`, time and token usage. API keys and service tokens are never stored here.

**Thinking blocks are stored too**, as they are in Claude Code's session files:

- The useful part is `signature`, which holds the full thinking, encrypted. `thinking` is only a summary for people and is often empty, so **never drop a block because it is empty**. Keep `redacted_thinking` blocks as well.
- When tool results are returned within a run, the blocks [must be sent back unchanged](https://platform.claude.com/docs/en/build-with-claude/thinking/reference/blocks#send-thinking-blocks-back); changing them causes an error. For later user messages, sending them is recommended; the thinking that is kept is billed as input tokens.
- Send them to a different Claude model too; the API drops the ones it cannot read. When switching to another provider, the adapter layer removes thinking blocks and keeps only the text and tool records.
- Do not show them in the UI or write them to logs.

What the other providers require for their own thinking content has not been checked yet.

**3. The API change**: `POST /v1/runs` takes an optional `conversation_id`.

- Without it a new conversation starts; one that is not the caller's gives a 404.
- The answer is 202 with `run_id`, `conversation_id` and `status` (`running` or `queued`). When queued, `run_id` is the run in progress.
- A queued message may be answered by the next run, so the client should follow the conversation, not only the returned `run_id`.

**4. Who cleans up when the agent times out or is killed**: for errors the agent can catch, it marks the run `failed` and releases the conversation itself. When it has no chance to, a dead-letter queue (SQS) triggers a small new Lambda that does the same.

- [AWS recommends](https://docs.aws.amazon.com/lambda/latest/dg/durable-best-practices.html) always attaching a dead-letter queue when invoking durable functions asynchronously. When an execution fails, times out or is stopped, the original payload is sent there, which is exactly `user_id` and `run_id`.
- Lambda [does not retry](https://docs.aws.amazon.com/lambda/latest/dg/durable-execution-sdk-retries.html) a failed durable execution. Retries have to be configured on the steps.

**5. Queued messages when a run fails or waits for an approval**:

- **Failure**: open a new run for them. If the failed run had not taken any message, only release the conversation and wait for the user's next message, so it cannot keep failing and restarting.
- **Missing tool results after a failure**: if the conversation ends with a tool call that has no result, the next run first adds an error result for it, or the Claude API returns an error.
- **Waiting for an approval**: messages stay queued until the user approves or rejects. The approve and reject endpoints can take a short note, such as "don't send it, make it tomorrow".

References: [sending messages while Claude works](https://code.claude.com/docs/en/interactive-mode), [how Claude Code works](https://code.claude.com/docs/en/how-claude-code-works).

## Not built yet

Suggested order:

1. `GET /v1/runs/{run_id}`: read the status and result of a run.
2. Multi-turn conversations and queueing (the section above). Best settled before the real loop is written.
3. WebSocket: push output to the client while it is generated.
4. Approvals, and interrupting a run in progress (like Esc in Claude Code).

Quota checks (runs per user per day, concurrent runs) are not planned for now and will be considered when they are needed. Until then the API rate limit and admin-only account creation stand in for them.

## Writing the real agent

Start from `functions/agent/app.py` and replace `mock_llm` with the real loop. Read [section 3](../architecture/personal-agent-architecture-zh.md#3-统一的-agent-循环) and [section 6](../architecture/personal-agent-architecture-zh.md#6-多租户与用户隔离) of the architecture document first. The easiest things to get wrong:

- **LLM calls, tool calls, database access, the current time and random values all go inside a step.** A resumed execution replays from the top, and anything outside a step runs again.
- **Step return values are stored.** Never return an API key or token; put large results in S3 and return a reference.
- **Do not rename or reorder steps casually.** Paused executions would fail to resume.
- **Keep nothing about a user in module-level variables or `/tmp`.** The next invocation may be another user.
- **The user's name is in Cognito, not in the table.** Preferences, the default model and long-term memory will go in `USER#<user_id>` / `PROFILE`.
- **Write `status = failed` back on failure.** The mock does not do this yet: if the agent raises an error now, the run stays `running` forever.
- **Python must be 3.13 or 3.14.** Durable Functions does not support newer versions. Everything uses 3.14 now.
- **The current limits were chosen for the mock; change them as needed** (in `infra/lambda-agent.tf`): 1 hour for the whole execution, 5 minutes for each invocation, 256 MB of memory, execution history kept for 7 days. Changing `durable_config` recreates the function; see "Deploying" below. The loop also needs its own limits on turns and cost.
- **Permissions and dependencies are not automatic**:
  - The agent's role can only read and update items in this table by key (`GetItem`, `UpdateItem`). Storing conversations also needs `Query` and `PutItem`; add them in `infra/lambda-agent.tf`.
  - Packaging only zips the files in `functions/agent/`; it **does not install dependencies**. Add an install step before using an LLM SDK. Before launch, bundle a pinned version of the durable SDK too.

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

From `backend/`; no AWS account needed:

```
uv run pytest
```

DynamoDB is simulated with [moto](https://docs.getmoto.org/) and the agent call uses a fake client, so the tests never touch real AWS.

## Deploying

From `backend/infra/`. Run `terraform init` once, then each time:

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
- **There is only one environment, `dev`**, and every resource name starts with `gmap-dev`. `prod` will be added shortly before launch.
- **Rename Terraform resources with a `moved` block**, not `terraform state mv`, so the rename shows up in the `plan`.
- **This repository is public**: never commit keys, passwords, `*.tfvars`, Terraform state or the AWS account ID.

## Testing the deployed API

From `backend/infra/`, with the smoke test user. Its password is in the Terraform state; do not paste it anywhere public.

PowerShell:

```powershell
$runsUrl  = terraform output -raw runs_url
$clientId = terraform output -raw user_pool_client_id
$username = terraform output -raw smoke_test_username
$password = terraform output -raw smoke_test_password

$idToken = aws cognito-idp initiate-auth --region ap-southeast-2 --client-id $clientId --auth-flow USER_PASSWORD_AUTH --auth-parameters "USERNAME=$username,PASSWORD=$password" --query AuthenticationResult.IdToken --output text

# UTF-8 bytes: PowerShell 5.1 garbles non-ASCII text in a plain string body
$body = [System.Text.Encoding]::UTF8.GetBytes('{"prompt": "hello"}')
Invoke-RestMethod -Method Post -Uri $runsUrl -Headers @{ Authorization = $idToken } -ContentType "application/json" -Body $body
```

macOS / Linux:

```bash
runs_url=$(terraform output -raw runs_url)
client_id=$(terraform output -raw user_pool_client_id)
username=$(terraform output -raw smoke_test_username)
password=$(terraform output -raw smoke_test_password)

id_token=$(aws cognito-idp initiate-auth --region ap-southeast-2 --client-id "$client_id" --auth-flow USER_PASSWORD_AUTH --auth-parameters "USERNAME=$username,PASSWORD=$password" --query AuthenticationResult.IdToken --output text)

curl -X POST "$runs_url" -H "Authorization: $id_token" -H "Content-Type: application/json" -d '{"prompt": "hello"}'
```

The answer has a `run_id` and `"status": "running"`. A few seconds later, look the record up with your own run_id; `status` should be `done`:

```
aws dynamodb scan --region ap-southeast-2 --table-name gmap-dev --filter-expression "run_id = :r" --expression-attribute-values ":r={S=r-xxxx}"
```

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
| 401 | `UNAUTHORIZED` | The token is missing, invalid or expired. The request never reached a Lambda, so the logs show nothing |
| 404 | `MISSING_AUTHENTICATION_TOKEN` | Wrong path or method; nothing to do with the token. With a token it becomes 403 `DEFAULT_4XX` |
| 429 | `THROTTLED` | Over the rate limit (10 requests per second for the whole API, bursts of 20) |
| 500 | `RUN_CREATE_FAILED` | The run record could not be written |
| 500 | `AGENT_START_FAILED` | The agent could not be invoked |

- **Logs**: `aws logs tail /aws/lambda/gmap-dev-start-run --since 10m`; the agent's are in `/aws/lambda/gmap-dev-agent`.
- **Each step of an agent execution**: Lambda console → `gmap-dev-agent` → Durable executions.

## Adding an endpoint

1. Write the code in `functions/<name>/app.py`. Each Lambda is packaged on its own; no shared modules.
2. Create `infra/lambda-<name>.tf` with the function, its own role, its log group and its route. `lambda-start-run.tf` is a good template.
3. In `infra/api-gateway-rest.tf`, add the new file's `filesha1` and the route resources' `id`s to the deployment `triggers`. **Without this the new endpoint does not go live.**

Every endpoint follows the same rules:

- The caller's identity comes only from `claims["sub"]` in the token, data is looked up only under `USER#<sub>`, and anything not found is a 404.
- Errors use the shared format above, with `code` in upper case and underscores. Catch exceptions and return the 500 yourself, or the client gets API Gateway's own format.
