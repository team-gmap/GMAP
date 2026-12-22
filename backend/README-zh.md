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

**信息怎么传**：内容都放在 DynamoDB，调用参数只带 ID。agent 不用盯着数据库，是启动 Lambda 存好之后叫醒它的。

```
启动 Lambda   写 run 记录（prompt，running） → 叫醒 agent，只传两个 ID → 马上回复用户
agent         用两个 ID 读 run 记录 → 跑循环 → 把 result 和 done 写回 run 记录
```

- **为什么只传 ID**：数据只存一份，两边不会对不上；以后加上聊天历史，内容太长，也不适合当参数传。
- **为什么两个 ID 都要**：记录的键是 `USER#<user_id>` + `RUN#<run_id>`，只有 `run_id` 查不到。
- **为什么要有启动 Lambda，不让 API Gateway 直接调 agent**：agent 可能跑几分钟，等审批时会停几小时，而 API Gateway 默认最多等 29 秒。所以要有人先检查请求、生成 `run_id`、当场回复用户，再让 agent 在后台跑。以后定时任务和 webhook 也传同样的两个 ID，agent 只用处理一种输入。
- **为什么用异步调用**（`InvocationType="Event"`）：同步调用 Durable 函数，整个执行最长只有 30 分钟。
- **为什么调 `live` 别名**：Durable 函数必须带版本号或别名才能调。`live` 指向最新发布的版本，已经开始的执行会一直用它开始时的版本，部署新代码不影响它。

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

分两层看：

- **run**：用户发一次消息，agent 从开始干活到给出答案。
- **轮（turn）**：一个 run 里面调一次模型。用了几次工具，就会多调几次模型，全都在同一个 agent 执行里完成，不会再经过启动 Lambda。

**模型自己不记事**，所以每一轮都要把到目前为止的全部内容重新发一遍。例如“把今天的日程做成表格”：

| 轮 | 发给模型的内容 | 模型的回复 |
|---|---|---|
| 1 | 用户的话 | 要用工具：查日历 |
| 2 | 用户的话、查日历、3 条日程 | 要用工具：生成表格 |
| 3 | 上面全部、生成表格、文件链接 | 答案：做好了 |

内容会越来越长。重复发送的费用以后用 prompt caching 降，太长时像 Claude Code 那样压缩成摘要，两样都还没做。

Claude Code 也是这个循环，区别是在哪里跑：

| | Claude Code（默认） | GMAP |
|---|---|---|
| 循环在哪跑 | 用户的电脑上 | 云端的 agent Lambda |
| 工具 | 读写本机文件、跑命令 | 日历、Excel、Notion 等 |
| 对话存在哪 | 本机的一个文件，一行一条 | DynamoDB，一条消息一条记录（还没做） |
| 怎么显示 | 在同一个程序里直接显示 | 从云端推送到手机（WebSocket 还没做） |

两处和 Claude Code 不同，是我们自己的要求：

- **支持多个模型厂商**：`stop_reason`、`tool_use` 是 Claude API 的叫法，别家的名字和格式不一样。照的是循环的做法，各家的差别由模型适配层处理。
- **每次调模型、调工具都放进 Durable 的 step**：中断后能接着跑。

参考：[Claude Code 怎么工作](https://code.claude.com/docs/en/how-claude-code-works)、[工具调用循环](https://platform.claude.com/docs/en/agents-and-tools/tool-use/how-tool-use-works)、[流式返回](https://platform.claude.com/docs/en/build-with-claude/streaming)。

## 多轮对话和排队（设计，还没写代码）

> 存法和“要排队”已经定了。标着“待商量”的，写代码前 Yijiang 和 David 一起定。

### 对话怎么存

**每条消息存一条记录**，只往后加，不改旧的，和 Claude Code 的会话文件一样：

| `pk` | `sk` | 内容 |
|---|---|---|
| `USER#<user_id>` | `CONV#<对话 ID>` | 标题、创建时间、`active_run_id`（正在跑的 run）、待处理消息数 |
| `USER#<user_id>` | `MSG#<对话 ID>#0001`、`#0002` … | 用户的话、模型回复、工具调用、工具结果 |

- **run 和对话分开存**：run 记“这次执行跑到哪了”，对话记“聊过什么”。run 记录会多一个对话 ID，agent 靠它找到对话。调用参数不变，仍然只有两个 ID。
- **工具调用和结果也要存**，不然下一次用户追问时，agent 不记得查到过什么。
- **单条太大就存 S3**，记录里只放引用。DynamoDB 一条最多 400 KB，所以也没有把整个对话存成一条。

### run 没跑完时用户又发消息

照 Claude Code 的做法，**不打断，先排队**：

- run 还在用工具：等手上的工具跑完，把消息加进**这个 run**。
- run 已经给出答案：结束这个 run，自动用排队的消息开**一个新的 run**，也就是再启动一次 agent Lambda。

（Claude Code 文档在这里说的“一轮 turn”，对应我们的一个 run。）

```
启动 Lambda 收到消息
    这个对话没有 run 在跑  → 建 run，叫醒 agent
    有 run 在跑           → 只把消息存成待处理，不再启动 agent

agent
    重复：
        取出待处理的消息，加进 messages        ← 每次调模型之前
        把 messages 发给模型
        模型要用工具   → 执行工具，把回复和结果加进 messages，再来一轮
        模型给出答案   → 写回结果，这个 run 结束
    结束时还有待处理的消息  → 开一个新的 run 来处理
```

写的时候要保证这几点：

- **两条消息同时到，只能启动一个 agent**：用条件写入抢 `active_run_id`，没抢到的那条去排队。
- **agent 刚要结束时来了消息，不能漏**：“没有待处理的消息”和“清掉 `active_run_id`”要在同一次条件写入里完成。写入失败说明有消息在排队，就把 `active_run_id` 换成新的 run，再启动它。反过来，启动 Lambda 排队时也要确认那个 run 还在跑，已经结束了就开新的 run。
- **agent 没启动成功、出错或超时，也要清掉 `active_run_id`**，否则这个对话会一直排队，没人处理。
- **待处理的消息不能直接插进 `MSG#`**：Claude API 要求工具结果[紧跟在工具调用后面](https://platform.claude.com/docs/en/agents-and-tools/tool-use/handle-tool-calls)，中间不能有别的消息。所以要先单独存，由 agent 取出来，放到工具结果后面。Claude 不同型号的放法不一样，见[官方说明](https://platform.claude.com/docs/en/build-with-claude/mid-conversation-system-messages#placement-after-tool-results)。
- **取消息的 step 可能会重跑**，重跑时不能漏，也不能重复。

### 待商量

- **谁来开新的 run**（上一个 run 结束时还有消息在排队）。建议：agent 在最后一个 step 里建 run 记录，再异步调用自己的 `live` 别名，这样要给它的角色加调用自己的权限。另一种是交给启动 Lambda。
- **谁写哪些消息**。建议：启动 Lambda 只写待处理的消息，`MSG#` 全部由 agent 写，这样顺序和编号不会冲突。
- **`messages` 存成什么格式**：要支持多个模型厂商，存统一格式还是各家的原始格式。
- **接口怎么改**。建议：`POST /v1/runs` 加一个可选的 `conversation_id`，不传就开新对话，不是自己的就返回 404；排队时返回正在跑的那个 `run_id`。
- **agent 超时或被强制结束时，谁来清掉 `active_run_id`**：这时 agent 自己的代码已经跑不了了。
- **run 失败或者在等审批时**，排队的消息怎么处理。

参考：[运行中发消息](https://code.claude.com/docs/en/interactive-mode)、[Claude Code 怎么工作](https://code.claude.com/docs/en/how-claude-code-works)。

## 还没做的

建议的顺序：

1. `GET /v1/runs/{run_id}`：查一次 run 的状态和结果。
2. 多轮对话和排队（上一节）。最好在写真正的循环之前定下来。
3. WebSocket：边生成边推送给客户端。
4. 审批，以及打断正在跑的 run（相当于 Claude Code 的 Esc）。

额度检查（每个用户每天几次、同时几个）以后再做。现在靠 API 限流，以及只有管理员能建账号。

## 写真正的 agent

从 `functions/agent/app.py` 开始，把 `mock_llm` 换成真正的循环。动手前先读架构设计的[第 3 节](../architecture/personal-agent-architecture-zh.md#3-统一的-agent-循环)和[第 6 节](../architecture/personal-agent-architecture-zh.md#6-多租户与用户隔离)。最容易出错的几点：

- **调 LLM、调工具、读写数据库、取时间、生成随机数，都要放进 step。** 执行恢复时会从头重放，放在 step 外面的会再执行一遍。
- **step 的返回值会被存档**，不能含 API key 或 token；大的结果存 S3，只返回引用。
- **不要随便改 step 的名字和顺序**，暂停中的执行会恢复失败。
- **和用户有关的东西不放模块级变量或 `/tmp`**，下一次调用可能是另一个用户。
- **用户的名字在 Cognito，不在表里**。以后的偏好、默认模型、长期记忆放 `USER#<user_id>` / `PROFILE`。
- **失败要写回 `status = failed`。** mock 还没做这件事：agent 现在如果报错，run 会一直停在 `running`。
- **Python 只能用 3.13 或 3.14**，Durable Functions 不支持更新的版本。现在统一用 3.14。
- **现在的上限是 mock 用的，可以按需要改**（在 `infra/lambda-agent.tf`）：整次执行 1 小时，单次运行 5 分钟，内存 256 MB，执行记录保留 7 天。改 `durable_config` 会重建函数，见下面的“部署”。循环里还要自己加最大轮次和最大花费。
- **权限和依赖要自己加**：
  - agent 的角色现在只能按键读、改这张表里的记录（`GetItem`、`UpdateItem`）。存对话还要加 `Query` 和 `PutItem`，写在 `infra/lambda-agent.tf`。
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

DynamoDB 用 [moto](https://docs.getmoto.org/) 模拟，调用 agent 用假的 client，不会碰到真的 AWS。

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
- **现在只有一套 `dev` 环境**，资源名都以 `gmap-dev` 开头。快正式上线时再加 `prod`。
- **给 Terraform 资源改名用 `moved` 块**，不用 `terraform state mv`，这样在 `plan` 里就能看到。
- **这是公开仓库**：key、密码、`*.tfvars`、Terraform state、AWS 账号 ID 都不要提交。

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

每个接口都要遵守：

- 用户身份只从 token 的 `claims["sub"]` 取，数据只在 `USER#<sub>` 下查，查不到就返回 404。
- 错误用上面的统一格式，`code` 全大写加下划线。自己捕获异常并返回 500，不然客户端收到的是 API Gateway 的格式。
