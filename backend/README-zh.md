# GMAP 后端

[English](README.md) | 中文

用户发一句话，后端开一个 **run**，在后台跑 agent，结果写回数据库。整体设计见[架构设计](../architecture/personal-agent-architecture-zh.md)。

> **现状**：主干已经跑通并部署（悉尼，`dev` 环境）。两个 Lambda 都是 mock：agent 只返回一句假回复，还不调用 LLM。

## 一次请求怎么走

```
POST /v1/runs
  → API Gateway        检查 Cognito ID token，不对就 401
  → 启动 Lambda         检查 prompt，建 run 记录（running），异步调用 agent，马上返回 202 + run_id
  → 主 agent Lambda     Durable Functions：读 run 记录 → 跑 agent → 写回结果（done）
```

| 目录 / 文件 | 内容 | 负责人 |
|---|---|---|
| `functions/start_run/` | 启动 Lambda | Yijiang |
| `functions/agent/` | 主 agent Lambda | David |
| `tests/` | pytest，目前只覆盖启动 Lambda | |
| `infra/` | Terraform，一个文件管一类资源，按「服务-用途.tf」命名 | |

## 两个 Lambda 之间的约定

改这一节的任何内容，两个人要一起改，并更新这里。

**调用参数**：启动 Lambda 异步调用 agent 的 `live` 别名，只传两个字段：

```json
{"user_id": "<Cognito sub>", "run_id": "r-<uuid>"}
```

两个值都来自服务端，可以信任。prompt 不在参数里，agent 自己从 run 记录读。

**run 记录**（DynamoDB 表 `gmap-dev`）：

| 字段 | 谁写 | 值 |
|---|---|---|
| `pk` / `sk` | 启动 Lambda | `USER#<user_id>` / `RUN#<run_id>` |
| `run_id` | 启动 Lambda | `r-<uuid>` |
| `trigger` | 启动 Lambda | `user`（以后还有 `schedule`、`webhook`） |
| `prompt` | 启动 Lambda | 用户的输入，最长 20000 字符 |
| `status` | 两边 | `running` → `done` 或 `failed`（以后还有 `waiting_approval`） |
| `result` | agent | 最终回复 |
| `error` | 两边 | 失败原因 |
| `created_at` / `updated_at` | 两边 | ISO 8601，UTC |

## 设计基准：agent 循环按 Claude 的做法来

agent 怎么设计拿不准时，先看 Claude 官方文档怎么做，照着靠拢。

**循环**：把对话发给模型。只要它回复“我要用工具”（`stop_reason` 是 `tool_use`），就执行工具，再把**原来的对话加上工具结果**重新发过去，直到它不再要工具。

```
messages = [用户的话]
重复：
    把 messages 发给模型
    模型要用工具   → 执行工具，把模型的回复和工具结果都加进 messages，再来一轮
    模型给出答案   → 结束，把答案写回 run 记录
```

Claude Code 也是这个循环，区别是在哪里跑：

| | Claude Code（默认） | GMAP |
|---|---|---|
| 循环在哪跑 | 用户的电脑上 | 云端的 agent Lambda |
| 工具 | 读写本机文件、跑命令 | 日历、Excel、Notion 等 |
| 对话存在哪 | 本机的一个文件 | DynamoDB（多轮对话还没做） |
| 怎么显示 | 在同一个程序里直接显示 | 从云端推送到手机（WebSocket 还没做） |

两处和 Claude Code 不同，是我们自己的要求：

- **支持多个模型厂商**：`stop_reason`、`tool_use` 是 Claude API 的叫法，别家的名字和格式不一样。照的是循环的做法，各家的差别由模型适配层处理。
- **每次调模型、调工具都放进 Durable 的 step**：中断后能接着跑。

参考：[Claude Code 怎么工作](https://code.claude.com/docs/en/how-claude-code-works)、[工具调用循环](https://platform.claude.com/docs/en/agents-and-tools/tool-use/how-tool-use-works)、[流式返回](https://platform.claude.com/docs/en/build-with-claude/streaming)。

## 写真正的 agent

从 `functions/agent/app.py` 开始，把 `mock_llm` 换成真正的循环。动手前先读架构设计的[第 3 节](../architecture/personal-agent-architecture-zh.md#3-统一的-agent-循环)和[第 6 节](../architecture/personal-agent-architecture-zh.md#6-多租户与用户隔离)。最容易出错的几点：

- **调 LLM、调工具、读写数据库、取时间、生成随机数，都要放进 step。** 执行恢复时会从头重放，放在 step 外面的会再执行一遍。
- **step 的返回值会被存档**，不能含 API key 或 token；大的结果存 S3，只返回引用。
- **不要随便改 step 的名字和顺序**，暂停中的执行会恢复失败。
- **和用户有关的东西不放模块级变量或 `/tmp`**，下一次调用可能是另一个用户。
- **失败要写回 `status = failed`。** mock 还没做这件事：agent 现在如果报错，run 会一直停在 `running`。
- **权限和依赖要自己加**：
  - agent 的角色现在只能读、改这张表，新权限加在 `infra/lambda-agent.tf`。
  - 打包时只会压缩 `functions/agent/` 里的文件，**不会安装依赖**。用到 LLM SDK 时，要先加上安装依赖的步骤。正式上线前，Durable SDK 也要固定版本、一起打包。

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

在 `backend/` 下，不需要 AWS 账号：

```
uv run pytest
```

## 部署

在 `backend/infra/` 下。第一次先跑 `terraform init`，之后每次：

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

在 `backend/infra/` 下，用 smoke test 账号。密码在 Terraform state 里，不要贴到公开的地方。

PowerShell：

```powershell
$runsUrl  = terraform output -raw runs_url
$clientId = terraform output -raw user_pool_client_id
$username = terraform output -raw smoke_test_username
$password = terraform output -raw smoke_test_password

$idToken = aws cognito-idp initiate-auth --region ap-southeast-2 --client-id $clientId --auth-flow USER_PASSWORD_AUTH --auth-parameters "USERNAME=$username,PASSWORD=$password" --query AuthenticationResult.IdToken --output text

# 转成 UTF-8：PowerShell 5.1 直接传字符串，中文会乱码
$body = [System.Text.Encoding]::UTF8.GetBytes('{"prompt": "hello"}')
Invoke-RestMethod -Method Post -Uri $runsUrl -Headers @{ Authorization = $idToken } -ContentType "application/json" -Body $body
```

macOS / Linux：

```bash
runs_url=$(terraform output -raw runs_url)
client_id=$(terraform output -raw user_pool_client_id)
username=$(terraform output -raw smoke_test_username)
password=$(terraform output -raw smoke_test_password)

id_token=$(aws cognito-idp initiate-auth --region ap-southeast-2 --client-id "$client_id" --auth-flow USER_PASSWORD_AUTH --auth-parameters "USERNAME=$username,PASSWORD=$password" --query AuthenticationResult.IdToken --output text)

curl -X POST "$runs_url" -H "Authorization: $id_token" -H "Content-Type: application/json" -d '{"prompt": "hello"}'
```

会返回 `run_id` 和 `"status": "running"`。几秒后查这条记录（换成你的 run_id），`status` 应该是 `done`：

```
aws dynamodb scan --region ap-southeast-2 --table-name gmap-dev --filter-expression "run_id = :r" --expression-attribute-values ":r={S=r-xxxx}"
```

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
| 401 | `UNAUTHORIZED` | 没带 token，或 token 无效、过期。请求没有到 Lambda，日志里看不到 |
| 404 | `MISSING_AUTHENTICATION_TOKEN` | 路径或方法写错了，和 token 无关。带着 token 时会变成 403 `DEFAULT_4XX` |
| 429 | `THROTTLED` | 超过限流（整个 API 每秒 10 次、突发 20 次） |
| 500 | `RUN_CREATE_FAILED` | 写 run 记录失败 |
| 500 | `AGENT_START_FAILED` | 调用 agent 失败 |

- **看日志**：`aws logs tail /aws/lambda/gmap-dev-start-run --since 10m`，agent 的是 `/aws/lambda/gmap-dev-agent`。
- **看 agent 每一步的执行**：Lambda 控制台 → `gmap-dev-agent` → Durable executions。

## 加一个接口

1. 在 `functions/<名字>/app.py` 写代码。每个 Lambda 单独打包，不共用模块。
2. 新建 `infra/lambda-<名字>.tf`，函数、它自己的角色、日志组、路由都写在里面，可以照着 `lambda-start-run.tf` 写。
3. 在 `infra/api-gateway-rest.tf` 的 deployment `triggers` 里，加上新文件的 `filesha1` 和路由资源的 `id`。**漏了这一步，新接口不会上线。**

每个接口都要遵守：用户身份只从 token 的 `claims["sub"]` 取，数据只在 `USER#<sub>` 下查，查不到就返回 404。
