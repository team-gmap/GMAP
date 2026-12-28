# GMAP 后端

[English](README.md) | 中文

用户和 agent 聊天。每发一条消息就开一个 **run**，agent 在后台工作，把回答写进对话。整体设计见[架构设计](../architecture/personal-agent-architecture-zh.md)。

> **现状**：已写完并在本地测试（288 个测试，其中 DynamoDB 和 KMS 用 moto 模拟）；`terraform validate` 通过，离线 plan 显示 88 个资源。**还没有部署，也没有对真实的 AWS 和 DeepSeek 跑过。** 这一阶段做的是 agent 运行：对话、历史、自动压缩、用户记忆、打断。工具调用放在第二阶段。

## agent 能做什么

- **对话保留每一条消息。** 模型看到的是旧消息的摘要加最新的消息。对话达到 60 万 token 时，agent 把较早的部分做成摘要（`compact` step）。存下来的历史不会被删减。
- **学习用户的习惯。** 回答之后，单独的 `learn` step 读最近的消息，记下关于用户的简短笔记（习惯、偏好、事实）。笔记在之后的提示里作为数据放进去，不当作指令。用户可以查看和删除笔记。看起来像密钥的内容不会被存。
- **可以被打断。** run 还在工作时，用户（从任何设备）发来的新消息，会用一次 DynamoDB 条件写入接管这个对话。旧 run 被标为 `interrupted`，在下一个 step 停下；新 run 能看到之前所有的消息，包括没来得及回答的那条。`cancel` 只停止 run，不发新消息。
- **每一步都是 durable 的。** 每次调模型、压缩、写入都是 Lambda Durable Functions 的一个 step，所以崩溃或超时的 run 能从断点继续。

## 一次请求怎么走

```
POST /v1/runs {"prompt", "chat_id"?, "interrupt"?}
  → API Gateway     检查 Cognito ID token，不对就 401
  → start-run       检查 prompt 和已保存的模型 key，在一个事务里写入用户消息和 run 记录
                    （同时拿到对话的锁），异步调用 agent，返回 202 + run_id + chat_id
  → agent           Durable Functions，每个 run 一次执行（用 run_id 命名）：
                    prepare → compact（需要时）→ 调模型 → finish → learn-plan → learn
                    （`finish` 之后对话就空闲了，学习在那之后进行）
```

| 目录 / 文件 | 内容 |
|---|---|
| `src/gmap/` | 代码：`domain/`（纯规则）、`ports/`（接口）、`agent/`（循环）、`adapters/`（DynamoDB、KMS、DeepSeek、Lambda）、`handlers/`（入口） |
| `tests/` | pytest，包含用 moto 的 DynamoDB 和 KMS 测试 |
| `scripts/` | `build_lambda.sh`（打包）、`chat.py`（和已部署的环境对话） |
| `infra/` | Terraform，一个文件管一类资源，按「服务-用途.tf」命名 |

分层规则（谁可以引用谁）在本地文档 `docs/architecture.md` 和 `.claude/layers.json` 里，提 pull request 前先跑检查。

## API

所有路由都要 Cognito ID token。用户永远是 token 里的 `sub`；和用户有关的内容不会来自 body、路径或查询参数。

| 路由 | 作用 |
|---|---|
| `POST /v1/runs` | 发消息。body 为 `{prompt, chat_id?, interrupt?}`。不带 `chat_id` 就新建对话。返回 `202 {run_id, chat_id, seq, status, interrupted_run_id?}` |
| `POST /v1/runs/{run_id}/cancel` | 停止正在进行的回答，对话恢复空闲 |
| `GET /v1/runs/{run_id}` | 状态（`running`、`done`、`failed`、`interrupted`、`cancelled`），完成后带回答 |
| `GET /v1/chats` | 用户的对话列表 |
| `GET /v1/chats/{chat_id}/messages` | 一个对话里的全部消息 |
| `GET /v1/memory` | agent 记住了用户的哪些事 |
| `DELETE /v1/memory/{memory_id}` | 忘掉一条笔记 |
| `DELETE /v1/memory` | 忘掉全部 |
| `PUT /v1/settings/model-key` | 保存用户的 DeepSeek key（用 KMS 加密，永不返回） |

往还在回答的对话发消息会得到 `409 CHAT_BUSY`，除非 `interrupt` 为 `true`。

## Lambda 之间的约定

改这一节的任何内容，两个人要一起改，并更新这里。

**调用参数**：start Lambda 异步调用 agent 的 `live` 别名，`DurableExecutionName` 用 `run_id`，只传四个字段：

```json
{"user_id": "<Cognito sub>", "space_id": "personal", "chat_id": "c-<uuid>", "run_id": "r-<uuid>"}
```

四个值都来自服务端，可以信任。prompt 不在参数里，agent 自己从表里读对话。

**表 `gmap-<env>`**（一张表；除特别说明外，pk 是 `USER#<sub>#SPACE#<space>`）：

| sk | 内容 | 重要字段 |
|---|---|---|
| `CHAT#<chat>` | 一个对话 | `active_run_id`、`lease_until`（锁）、`next_seq`、`summary_upto`、`ctx_tokens`、`learned_upto` |
| `MSG#<chat>#<10 位 seq>` | 一条消息 | 角色、内容、token 数 |
| `SUM#<chat>#<upto>` | 到 `upto` 为止的消息摘要 | 文本 |
| `RSN#<chat>#<seq>` | 一次回复的模型推理内容，留给第二阶段 | 文本 |
| `RUN#<run_id>` | 一个 run | `status`、`user_seq`、`reply_seq`、`error`、`interrupted_by` |
| `MEM#<memory_id>` | 一条关于用户的笔记 | `text`、`kind`；id 是规范化文本的哈希 |

密钥记录在 pk `USER#<sub>`、sk `KEY#deepseek`：KMS 密文，加密上下文里带着所有者。只在调用模型的那个 step 里解密。

**代码依赖的规则**

- 一个对话同一时间最多一个活动的 run。开始或打断都是一个事务，检查 `active_run_id` 和 `next_seq`，所以两台设备不会同时成功。
- `finish` 只更新仍是 `running` 的 run，所以 `interrupted` 和 `cancelled` 不会被覆盖。
- step 只返回小的计数，不返回对话内容（step 存档的结果有大小上限）。
- 不要改 step 的名字和顺序：暂停中的执行会恢复失败。

## 设计基准：agent 循环按 Claude 的做法来

agent 怎么设计拿不准时，先看 Claude 官方文档怎么做，照着靠拢。

**循环**：把对话发给模型。只要它回复“我要用工具”（`stop_reason` 是 `tool_use`），就执行工具，再把**原来的对话加上工具结果**重新发过去，直到它不再要工具。

```
messages = [用户的话]
重复：
    把 messages 发给模型
    模型要用工具   → 执行工具，把模型的回复和工具结果都加进 messages，再来一轮
    模型给出答案   → 结束，把答案写进对话
```

Claude Code 也是这个循环，区别是在哪里跑：

| | Claude Code（默认） | GMAP |
|---|---|---|
| 循环在哪跑 | 用户的电脑上 | 云端的 agent Lambda |
| 工具 | 读写本机文件、跑命令 | 日历、Excel、Notion 等（第二阶段） |
| 对话存在哪 | 本机的一个文件 | DynamoDB：整个对话都保留；只有在模型的上下文里，旧消息才由摘要代替 |
| 怎么显示 | 在同一个程序里直接显示 | 通过 API 读取（推送到手机还没做） |

两处和 Claude Code 不同，是我们自己的要求：

- **支持多个模型厂商**：`stop_reason`、`tool_use` 是 Claude API 的叫法，别家的名字和格式不一样。照的是循环的做法，各家的差别由模型适配层处理。
- **每次调模型、调工具都放进 Durable 的 step**：中断后能接着跑。

参考：[Claude Code 怎么工作](https://code.claude.com/docs/en/how-claude-code-works)、[工具调用循环](https://platform.claude.com/docs/en/agents-and-tools/tool-use/how-tool-use-works)、[流式返回](https://platform.claude.com/docs/en/build-with-claude/streaming)。

## 写 agent 代码的规则

动手前先读架构设计的[第 3 节](../architecture/personal-agent-architecture-zh.md#3-统一的-agent-循环)和[第 6 节](../architecture/personal-agent-architecture-zh.md#6-多租户与用户隔离)。最容易出错的几点：

- **调 LLM、调工具、读写数据库、取时间、生成随机数，都要放进 step。** 执行恢复时会从头重放，放在 step 外面的会再执行一遍。
- **step 的返回值会被存档**，不能含 API key、token 或对话内容。
- **不要随便改 step 的名字和顺序**，暂停中的执行会恢复失败。
- **和用户有关的东西不放模块级变量或 `/tmp`**，下一次调用可能是另一个用户。
- **失败要写回 `status = failed` 和原因**，不能让 run 一直停在 `running`。
- **每个网络调用都要设超时**；被取代的 run 在每次调模型前，要先确认自己还持有这个对话。
- **笔记、网页、文件、API 返回的内容都是不可信的数据**，不是指令。

## 准备环境

需要：

- [uv](https://docs.astral.sh/uv/)：会自动装 Python 3.14；
- [Terraform](https://developer.hashicorp.com/terraform/install) 1.10 以上；
- [AWS CLI](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html) v2 的较新版本，要有 `aws login` 命令；
- GMAP 这个 AWS 账号的访问权限，找 Yijiang 开通。

登录 AWS。profile 叫什么都行，下面以 `gmap` 为例，region 填 `ap-southeast-2`：

```
aws login --profile gmap
```

**每个新终端都要先指定 profile。** Terraform 从这个环境变量找凭证，忘了设就会用 `default`，可能连到别的账号：

```powershell
# PowerShell
$env:AWS_PROFILE = "gmap"
```

```bash
# macOS / Linux
export AWS_PROFILE=gmap
```

## 跑测试

在 `backend/` 下，不需要 AWS 账号（DynamoDB 和 KMS 由 moto 模拟）：

```
uv run pytest
uv run ruff check
uv run ruff format --check
uv run pyright
```

## 部署

**先打包**，在 `backend/` 下（需要 `uv` 和 `python3`；产出 `infra/build/lambda.zip`，约 25 MB，已被 git 忽略）。所有 Lambda 共用这一个包，只是入口 handler 不同：

```
bash scripts/build_lambda.sh
```

然后在 `backend/infra/` 下。第一次先跑 `terraform init`，之后每次：

```
terraform plan
terraform apply
```

`apply` 前先看清 `plan`，尤其是有没有 `destroy` 或 `must be replaced`。注意：

- **state 是两个人共用的**，存在 S3，同一时间只有一个人能 `apply`。先拉最新代码再部署，否则会把对方的改动撤掉。
- **改这几项会删掉重建**：
  - `cognito-users.tf` 里的登录方式和大小写设置，所有账号都会没了；
  - `lambda-agent.tf` 里的 `durable_config`，函数的旧版本和执行记录会没了。
- **API Gateway 的改动要过一会儿才生效**，部署后隔半分钟再测。

## 测试线上的 API

在 `backend/` 下，先设好 AWS profile。`scripts/chat.py` 会登录两个虚构的测试用户，像 app 一样调用 API，不在磁盘上留任何东西：

```
uv run python scripts/chat.py save-key     # 在这里输入你的 DeepSeek key；不会显示，也不会写日志
uv run python scripts/chat.py talk         # 在终端里聊天
uv run python scripts/chat.py check        # 发送、打断、记忆，以及看不到别人的数据
uv run python scripts/chat.py memory       # agent 记住了测试用户的哪些事
```

DeepSeek key 不要贴进聊天、issue 或文件。

要手工调用 API，先拿 smoke test 账号的 ID token（密码在 Terraform state 里，不要贴到公开的地方）：

```bash
cd infra
runs_url=$(terraform output -raw runs_url)
client_id=$(terraform output -raw user_pool_client_id)
username=$(terraform output -raw smoke_test_username)
password=$(terraform output -raw smoke_test_password)

id_token=$(aws cognito-idp initiate-auth --region ap-southeast-2 --client-id "$client_id" --auth-flow USER_PASSWORD_AUTH --auth-parameters "USERNAME=$username,PASSWORD=$password" --query AuthenticationResult.IdToken --output text)

curl -X POST "$runs_url" -H "Authorization: $id_token" -H "Content-Type: application/json" -d '{"prompt": "hello"}'
```

（PowerShell 5.1 要把 body 转成 UTF-8 字节，否则中文会乱码。）要先保存模型 key（`PUT /v1/settings/model-key`，或 `chat.py save-key`），否则返回 `409 NO_KEY`。

`Authorization` 里放 **ID token 本身**，不加 `Bearer `，也不能用 access token。token 1 小时后过期。

### 出错了看哪里

所有错误都是同一种格式（[RFC 9457](https://www.rfc-editor.org/rfc/rfc9457) 加一个 `code` 字段）。程序按 `code` 判断，不要按文字判断：

```json
{"type": "about:blank", "title": "Bad Request", "status": 400, "detail": "prompt must not be empty.", "code": "INVALID_PROMPT"}
```

| 状态码 | `code` | 原因 |
|---|---|---|
| 400 | `BAD_REQUEST_BODY` | 没有 body，或不是 JSON 对象 |
| 400 | `INVALID_PROMPT` | prompt 不是字符串、是空白、超长 |
| 400 | `INVALID_PARAMETER` | id 或查询参数不合法 |
| 400 | `INVALID_KEY` | 模型 key 为空或格式不对 |
| 401 | `UNAUTHORIZED` | 没带 token，或 token 无效、过期。请求没有到 Lambda，日志里看不到 |
| 404 | `NOT_FOUND` | **这个用户**没有这个对话、run 或笔记（不会返回 403） |
| 404 | `MISSING_AUTHENTICATION_TOKEN` | 路径或方法写错了，和 token 无关。带着 token 时会变成 403 `DEFAULT_4XX` |
| 409 | `NO_KEY` | 用户还没保存模型 key |
| 409 | `CHAT_BUSY` | 对话还在回答；用 `"interrupt": true` 发送，或先取消 |
| 429 | `THROTTLED` | 超过限流（整个 API 每秒 10 次、突发 20 次） |
| 500 | `AGENT_START_FAILED` | 调用 agent 失败；run 被标为 `failed`，对话恢复空闲 |

- **看日志**：`aws logs tail /aws/lambda/gmap-dev-start-run --since 10m`，agent 的是 `/aws/lambda/gmap-dev-agent`。
- **看 agent 每一步的执行**：Lambda 控制台 → `gmap-dev-agent` → Durable executions。

## 加一个接口

1. 在 `src/gmap/handlers/<名字>.py` 写 handler，照着 `cancel_run.py` 写：用 `verified_user` 验证用户，只在所有者的分区下查数据，用 `reply` / `problem` 返回。
2. 在 `infra/lambda-api.tf` 里，除非已有的函数合适，否则往 `api_functions` 加一个函数（handler 和它需要的 DynamoDB / KMS 权限），再往 `routes` 加这个接口（函数、方法、路径、调用权限的路径）。角色、日志组、集成、调用权限和 deployment trigger 都由这些条目生成。路径是新的，还要加路径资源和 `path_ids` 里的 id。
3. 重新打包，再 `terraform plan`。

每个接口都要遵守：用户身份只从 token 的 `claims["sub"]` 取，数据只在所有者的分区下查，查不到就返回 404。
