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

Claude Code runs the same loop. The difference is where:

| | Claude Code (default) | GMAP |
|---|---|---|
| Where the loop runs | On the user's computer | In the agent Lambda, in the cloud |
| Tools | Local files and shell commands | Calendar, Excel, Notion and so on |
| Where the conversation is stored | A local file | DynamoDB (multi-turn conversations are not built yet) |
| How output is shown | Directly, in the same program | Pushed from the cloud to the phone (the WebSocket is not built yet) |

Two things differ from Claude Code because of our own requirements:

- **Several model providers**: `stop_reason` and `tool_use` are Claude API terms, and other providers use different names and formats. We follow how the loop works; the model adapter layer handles the differences.
- **Every model call and tool call goes inside a durable step**, so an interrupted run can continue.

References: [How Claude Code works](https://code.claude.com/docs/en/how-claude-code-works), [the tool use loop](https://platform.claude.com/docs/en/agents-and-tools/tool-use/how-tool-use-works), [streaming](https://platform.claude.com/docs/en/build-with-claude/streaming).

## Writing the real agent

Start from `functions/agent/app.py` and replace `mock_llm` with the real loop. Read [section 3](../architecture/personal-agent-architecture-zh.md#3-统一的-agent-循环) and [section 6](../architecture/personal-agent-architecture-zh.md#6-多租户与用户隔离) of the architecture document first. The easiest things to get wrong:

- **LLM calls, tool calls, database access, the current time and random values all go inside a step.** A resumed execution replays from the top, and anything outside a step runs again.
- **Step return values are stored.** Never return an API key or token; put large results in S3 and return a reference.
- **Do not rename or reorder steps casually.** Paused executions would fail to resume.
- **Keep nothing about a user in module-level variables or `/tmp`.** The next invocation may be another user.
- **Write `status = failed` back on failure.** The mock does not do this yet: if the agent raises an error now, the run stays `running` forever.
- **Permissions and dependencies are not automatic**:
  - The agent's role can only read and update this table. Add new permissions in `infra/lambda-agent.tf`.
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

Every endpoint follows the same rule: the caller's identity comes only from `claims["sub"]` in the token, data is looked up only under `USER#<sub>`, and anything not found is a 404.
