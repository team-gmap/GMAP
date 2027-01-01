# GMAP 后端

[English](README.md) | 中文

用户和 agent 聊天。每发一条消息就开一个 **run**，agent 在后台工作，把回答写进对话。整体设计见[架构设计](../architecture/personal-agent-architecture-zh.md)。

> **现状**：已部署到 AWS 的测试环境，并用真实的 DeepSeek 测过对话、追问、工具调用、打断和取消。另有几百个离线测试，DynamoDB、S3 和 KMS 用 moto 模拟。还没在线上测过：自动压缩、很长的回答，以及到了轮次或时间上限时的收尾。还没有给外部用户用，这里的代码可能比已部署的版本新。这一阶段做的是 agent 运行：对话、历史、自动压缩、用户记忆、打断、工具调用（查时间和 Excel 文件，见“[工具循环怎么跑](#工具循环怎么跑)”）。

## agent 能做什么

- **对话保留每一条消息。** 模型看到的是旧消息的摘要加最新的消息。对话达到 60 万 token 时，agent 把较早的部分做成摘要（`compact` step）。存下来的历史不会被删减。
- **学习用户的习惯。** 回答之后，单独的 `learn` step 读最近的消息，记下关于用户的简短笔记（习惯、偏好、事实）。笔记在之后的提示里作为数据放进去，不当作指令。用户可以查看和删除笔记。看起来像密钥的内容不会被存。
- **可以被打断。** run 还在工作时，用户（从任何设备）发来的新消息，会用一次 DynamoDB 条件写入接管这个对话。旧 run 被标为 `interrupted`，几秒内断开和模型的连接、停下；新 run 能看到之前所有的消息，包括没来得及回答的那条。`cancel` 只停止 run，不发新消息。
- **能做 Excel 文件。** 可以新建、列出、读取和修改文件；用户用一个 5 分钟内有效的链接下载。修改不会动旧文件，而是另存一个新的，所以不需要审批。公式只允许文件内部的简单公式（`SUM`、`IF` 等），由 Excel 计算，我们不算。现在还不能上传，也不能删除。
- **每一步都是 durable 的。** 每次调模型、压缩、写入都是 Lambda Durable Functions 的一个 step。崩溃或超时后，做完的步骤不会重做。正在等模型回答时崩溃是例外：不会重新问（免得付两次钱），run 标成失败，用户重发即可，之前查到的结果都还在。

## 一次请求怎么走

```
POST /v1/runs {"prompt", "chat_id"?, "interrupt"?}
  → API Gateway     检查 Cognito ID token，不对就 401
  → start-run       检查 prompt 和已保存的模型 key，在一个事务里写入用户消息和 run 记录
                    （同时拿到对话的锁），异步调用 agent，返回 202 + run_id + chat_id
  → agent           Durable Functions，每个 run 一次执行（用 run_id 命名）：
                    prepare → compact（需要时）→ model-0 → finish → learn-plan → learn
                    （用工具时：model-0 → tool-0-0、tool-0-1 … → model-1 → … → finish）
                    （`finish` 之后对话就空闲了，学习在那之后进行）

agent 没能自己收尾（执行失败、超时或被停止）
  → 死信队列         Lambda 把启动 agent 时的参数放进 SQS
  → clean-up-run    回答已存就标 done，没存就标 failed，再放开对话
```

| 目录 / 文件 | 内容 |
|---|---|
| `src/gmap/` | 所有 Lambda 的代码，六边形架构：`entrypoints/`、`domain/`、`adapters/`。**写代码前先看 [src/README-zh.md](src/README-zh.md)** |
| `tests/` | pytest，包含用 moto 的 DynamoDB 和 KMS 测试 |
| `scripts/` | `build_lambda.sh`（打包）、`chat.py`（和已部署的环境对话） |
| `infra/` | Terraform，一个文件管一类资源；命名规则见 [infra/README-zh.md](infra/README-zh.md) |

代码放哪、谁可以 import 谁、常见任务怎么做，都写在 [src/README-zh.md](src/README-zh.md)；`tests/test_layers.py` 会检查 import 规则。

## API

所有路由都要 Cognito ID token。用户永远是 token 里的 `sub`；和用户有关的内容不会来自 body、路径或查询参数。

| 路由 | 作用 |
|---|---|
| `POST /v1/runs` | 发消息。body 为 `{prompt, chat_id?, interrupt?}`。不带 `chat_id` 就新建对话。返回 `202 {run_id, chat_id, seq, status, interrupted_run_id?}` |
| `POST /v1/runs/{run_id}/cancel` | 停止正在进行的回答，对话恢复空闲 |
| `GET /v1/runs/{run_id}` | 状态（`running`、`done`、`failed`、`interrupted`、`cancelled`），完成后带回答 |
| `GET /v1/chats` | 用户的对话列表 |
| `GET /v1/chats/{chat_id}/messages` | 一个对话里的全部消息。不含模型的思考和工具返回的内容；用了工具的回复带 `tools_used`（工具名），这种回复的 `content` 可能是空的 |
| `GET /v1/memory` | agent 记住了用户的哪些事 |
| `DELETE /v1/memory/{memory_id}` | 忘掉一条笔记 |
| `DELETE /v1/memory` | 忘掉全部 |
| `PUT /v1/settings/model-key` | 保存用户的 DeepSeek key（用 KMS 加密，永不返回） |
| `GET /v1/files?run_id=` | 用户最新的 50 个 Excel 文件，或某个 run 做的文件：`{files: [{file_id, name, size, created_at, edited_from?}]}` |
| `GET /v1/files/{file_id}/download` | `200 {url, expires_in: 300}`：不用 token 就能下载这个文件的链接，要当成文件本身一样保管 |

往还在回答的对话发消息会得到 `409 CHAT_BUSY`，除非 `interrupt` 为 `true`。

## Lambda 之间的约定

改这一节的任何内容，两个人要一起改，并更新这里。

**调用参数**：start Lambda 异步调用 agent 的 `live` 别名，`DurableExecutionName` 用 `run_id`，只传四个字段：

```json
{"user_id": "<Cognito sub>", "space_id": "personal", "chat_id": "c-<uuid>", "run_id": "r-<uuid>"}
```

四个值都来自服务端，可以信任。agent 没能自己收尾时，clean-up-run 从死信队列里收到的也是这份参数，所以改字段时它也要一起改。prompt 不在参数里，agent 自己从表里读对话。

**信息怎么传**：内容都放在 DynamoDB，调用参数只带 ID。agent 不用盯着数据库，是启动 Lambda 存好之后叫醒它的。

```
启动 Lambda   写用户消息和 run 记录（running） → 叫醒 agent，只传 ID → 马上回复用户
agent         用 ID 读 run 记录和对话 → 调模型 → 把回复写进对话，把 run 标成 done
```

- **为什么只传 ID**：数据只存一份，两边不会对不上；聊天历史太长，也不适合当参数传。
- **为什么不能只传 `run_id`**：记录的键是 `USER#<user_id>#SPACE#<space_id>` + `RUN#<run_id>`，只有 `run_id` 查不到。
- **为什么要有启动 Lambda，不让 API Gateway 直接调 agent**：agent 可能跑几分钟，等审批时会停几小时，而 API Gateway 默认最多等 29 秒。所以要有人先检查请求、生成 `run_id`、当场回复用户，再让 agent 在后台跑。以后定时任务和 webhook 也传同样的四个 ID，agent 只用处理一种输入。
- **为什么用异步调用**（`InvocationType="Event"`）：同步调用 Durable 函数，整个执行最长只有 30 分钟。
- **为什么调 `live` 别名**：Durable 函数必须带版本号或别名才能调。`live` 指向最新发布的版本，已经开始的执行会一直用它开始时的版本，部署新代码不影响它。

**表 `gmap-<env>`**（一张表；除特别说明外，pk 是 `USER#<sub>#SPACE#<space>`）：

| sk | 内容 | 重要字段 |
|---|---|---|
| `CHAT#<chat>` | 一个对话 | `active_run_id`、`lease_until`（锁）、`next_seq`、`summary_upto`、`ctx_tokens`、`learned_upto` |
| `MSG#<chat>#<10 位 seq>` | 一条消息 | 角色、内容、token 数；模型回复还有 `reasoning`（思考）和 `tool_calls`（要用的工具） |
| `SUM#<chat>#<upto>` | 到 `upto` 为止的消息摘要 | 文本 |
| `MSG#<chat>#<10 位 seq>#<2 位序号>` | 那条回复里某个工具调用的结果，不占 `seq` | 内容、`call_id`、`is_error` |
| `RUN#<run_id>` | 一个 run | `status`、`user_seq`、`reply_seq`、`error`、`interrupted_by` |
| `MEM#<memory_id>` | 一条关于用户的笔记 | `text`、`kind`；id 是规范化文本的哈希 |
| `FILE#<file_id>` | agent 做的一个文件 | `name`、`size`、`created_at`、`edited_from`；id 是 `f-<run>-<回复的 seq>-<第几个调用>` |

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

分两层看：

- **run**：用户发一次消息，agent 从开始干活到给出答案。
- **轮（turn）**：一个 run 里面调一次模型。用了几次工具，就会多调几次模型，全都在同一个 agent 执行里完成，不会再经过启动 Lambda。

**模型自己不记事**，所以每一轮都要把到目前为止的全部内容重新发一遍。例如“把今天的日程做成表格”：

| 轮 | 发给模型的内容 | 模型的回复 |
|---|---|---|
| 1 | 用户的话 | 要用工具：查日历 |
| 2 | 用户的话、查日历、3 条日程 | 要用工具：生成表格 |
| 3 | 上面全部、生成表格、文件链接 | 答案：做好了 |

内容会越来越长。开头不变的部分，DeepSeek 会按缓存价收费；太长时像 Claude Code 那样压缩成摘要（`compact` 这一步）。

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

### 工具循环怎么跑

代码在 `domain/command_handlers/loop.py` 和 `tools/`（怎么执行在 `toolbox.py`，每个或每组工具一个文件），能用哪些工具在 `agent_run.py` 的 `Toolbox` 里定：`get_current_time`，以及 `create_excel`、`list_files`、`read_excel`、`edit_excel`（在 `tools/excel_tools.py`）。

```
model-0       模型要用两个工具 → 先存下这条回复
tool-0-0      执行第 1 个 → 存结果
tool-0-1      执行第 2 个 → 存结果
model-1       带着结果再问一次 → 给出答案，存下来，结束
```

- **每次调模型、每次执行工具各是一个 step**，名字是 `model-<轮>`、`tool-<轮>-<第几个>`，都从 0 数起。一次要用多个工具时，按顺序一个个执行。
- **上限**：最多 20 轮或 15 分钟。到了就不准再用工具，再问模型一次，让它用已有的结果回答，并说明做到哪了。这和 Claude Agent SDK 不同：它[默认不设上限](https://code.claude.com/docs/en/agent-sdk/agent-loop)，设了的话到了就报错结束。
- **工具出错不会让 run 失败**：参数不对、做不到，就把原因作为结果告诉模型（`is_error`）；程序崩了就没有结果，下一轮告诉模型“没有收到结果”。
- **结果最多 25,000 token**，超出的截掉并注明，和 [Claude Code 对 MCP 工具的默认值](https://code.claude.com/docs/en/mcp)一样。
- **工具返回的内容不会拿去学习用户的习惯**，免得网页或邮件里的恶意文字变成长期笔记。
- **现在只能加重做一次也没关系的工具**，因为工具的 step 会自动重试。发邮件这类要先做好审批和“最多执行一次”。

**DeepSeek 的规则**（2026-12-31 用 `deepseek-flash` 实测，每项试了一次）：

- 每个工具调用后面都要有结果，少一个就返回 400。
- [文档](https://api-docs.deepseek.com/guides/thinking_mode)要求带工具时把之前所有的思考发回去，缺了返回 400。实测缺了没有报错，但我们照文档做，没有思考的旧回复就发空的。
- 最后一答用 `tool_choice: "none"`。它等于把工具说明整个拿掉，所以要另外告诉模型已经到上限了。写摘要时不用它，照样带着工具，免得长对话的缓存失效。

## 多轮对话和排队（排队现在不做）

> **2026-12-30 定下来的**：现在不做排队，新消息直接打断正在跑的 run，见下面的“run 没跑完时用户又发消息”。排队的设计留在后面，以后需要再用。
>
> “对话怎么存”和排队的设计写于 2026-12-22，那时还没有代码。键名、谁写消息、接口参数都以上面的“约定”为准（对话是 `CHAT#`，不是 `CONV#`；参数是 `chat_id`，不是 `conversation_id`）。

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

**现在的做法：打断。** 新消息接管这个对话，旧 run 停下，新 run 接着回答。之前的消息都还在，包括没来得及回答的那条；写到一半的回答不保存。

服务端已经支持：发消息时带 `"interrupt": true`。不带就返回 `409 CHAT_BUSY`，所以客户端要带上它。

**有工具时，打断要多处理三件事**：

- **补上缺的工具结果**：打断时，对话里可能有一次工具调用还没有结果。Claude API 和 DeepSeek 都要求每次调用[有它的结果](https://platform.claude.com/docs/en/agents-and-tools/tool-use/handle-tool-calls)，缺了会报错。所以拼请求时，`context.py` 会补一条“没有收到结果，可能没执行，也可能做了一半，不要自己重做”（`is_error`）。只补在请求里，不存。
- **已经做了的事收不回来**：每次执行工具之前先查锁，对话不归自己了就不再执行；已经开始的就让它做完，并存下结果。存结果不检查锁，这是“丢了锁就不能写”的唯一例外。
- **让新 run 知道做到哪了**：已经完成的工具调用和结果留在对话里，不然新 run 可能再做一遍。

### 以后可能做：排队（现在不做）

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
    结束时还有待处理的消息  → 通知启动 Lambda，由它开一个新的 run
```

写的时候要保证这几点：

- **两条消息同时到，只能启动一个 agent**：用条件写入抢 `active_run_id`，没抢到的那条去排队。
- **agent 刚要结束时来了消息，不能漏**：“没有待处理的消息”和“清掉 `active_run_id`”要在同一次条件写入里完成。写入失败说明有消息在排队，就开一个新的 run，把 `active_run_id` 换成它。反过来，启动 Lambda 排队时也要确认那个 run 还在跑，已经结束了就开新的 run。
- **agent 没启动成功、出错或超时，也要清掉 `active_run_id`**，否则这个对话会一直排队，没人处理。
- **待处理的消息不能直接插进 `MSG#`**：Claude API 要求工具结果[紧跟在工具调用后面](https://platform.claude.com/docs/en/agents-and-tools/tool-use/handle-tool-calls)，中间不能有别的消息。所以要先单独存，由 agent 取出来，放到工具结果后面。Claude 不同型号的放法不一样，见[官方说明](https://platform.claude.com/docs/en/build-with-claude/mid-conversation-system-messages#placement-after-tool-results)。
- **取消息的 step 可能会重跑**，重跑时不能漏，也不能重复。

### 排队的一部分：run 结束时还有消息，由启动 Lambda 开新的 run

agent 不自己开，只发一个通知。这样“建 run 记录、启动 agent”只有一份代码，所有 run 都由启动 Lambda 来开：

```
agent         写完结果，发现还有待处理的消息
                → 异步调用启动 Lambda，告诉它：哪个用户、哪个对话、哪个 run 刚结束
启动 Lambda    建新的 run 记录，把 active_run_id 换成新的 run → 启动 agent
新的 agent     取出待处理的消息，开始跑
```

注意三点：

- **启动 Lambda 要多认一种输入**：用户的请求从 API 来，带 token；这种内部通知没有 token，要分开处理，`user_id` 用 agent 启动时收到的那个。agent 的角色也要加上调用启动 Lambda 的权限。
- **同一个通知可能送到两次，只能开一个新的 run**：`active_run_id` 还是刚结束的那个 run 时，才能换成新的。
- **AWS 会拦循环调用**：两个 Lambda 互相调用，同一条链上[大约 16 次就会被停掉](https://docs.aws.amazon.com/lambda/latest/dg/invocation-recursion.html)。待处理的消息会一次全部取走，正常用很难碰到，但要知道有这个限制。

### 已经定下来的（2026-12-30）

**1. 谁写哪些消息**：和现在一样，启动 Lambda 写用户消息，agent 写回复。编号靠 `next_seq` 和事务保证不冲突。

**2. 消息存成什么格式**：**先不存 `provider` 和 `model`**，接第二个模型厂商时再考虑。每种消息存什么（字段见 `domain/model/chat.py` 的 `Message`）：

| 消息 | 存什么 |
|---|---|
| 用户的话 | 文字；图片和文件存 S3，这里只放引用 |
| 模型回复 | 思考、文字、要用哪些工具和参数，**一次回复存成一条** `MSG#` |
| 工具结果 | 每个结果一条，键是 `MSG#<chat>#<seq>#<第几个>`，跟在要用它的回复后面：对应哪次调用、内容、有没有出错。太长先截断；以后有读网页、读文件的工具时，再把大的存 S3 |

API key 和各服务的 token 绝不存进来。以后接 Claude 时，思考块（thinking）也要存：

- 真正有用的是 `signature`，里面是加密的完整思考。`thinking` 只是给人看的摘要，经常是空的，**不能因为它是空的就丢掉整块**。`redacted_thinking` 块也要留。
- 同一个 run 里交回工具结果时，[必须原样带回](https://platform.claude.com/docs/en/build-with-claude/thinking/reference/blocks#send-thinking-blocks-back)，改动会报错。用户后来又发新消息时，官方建议也带上，保留下来的思考按输入 token 收费。
- 换成别的 Claude 模型也照样发，读不了的 API 会自己去掉。换成其他厂商时，由适配层去掉思考块，只留文字和工具记录。
- 界面上不用显示，也不要写进日志。

DeepSeek 对思考内容的要求见上面的“工具循环怎么跑”。其他厂商的还没查。

**3. agent 超时或被强制结束，谁来收尾**：agent 能捕获的错误，自己标 `failed`、放开对话。它来不及收尾时，用死信队列（SQS）触发 `clean-up-run` 这个小 Lambda 来做。**已部署，并在测试环境故意弄失败验证过。**

- [AWS 建议](https://docs.aws.amazon.com/lambda/latest/dg/durable-best-practices.html)异步调用 Durable 函数时一定要配死信队列。执行失败、超时或被停止时，会把原始的调用参数送进去，正好是收尾要用的那几个 ID。
- Durable 执行失败后，Lambda [不会自动重试](https://docs.aws.amazon.com/lambda/latest/dg/durable-execution-sdk-retries.html)，要重试得在 step 里配。
- 队列只送来几个 ID，不知道失败在哪一步。`clean-up-run` 自己去表里查：这个 run 写的回复里，有没有一条不要求用工具的，有就说明回答已经存好。
- 执行真正结束后才会触发。agent 卡住不动时，最长要等到 1 小时的上限，所以锁过期仍然保留。锁是 65 分钟，比 1 小时长一点，这样还在跑的 run 不会丢锁，也不用续期。
- 收尾的 Lambda 自己也可能一直失败。试 5 次还不行，消息就转到第二个死信队列，不再重试（[AWS 建议至少 5 次](https://docs.aws.amazon.com/lambda/latest/operatorguide/sqs-retries.html)）。

**4. 学习用户习惯**：保持现在这样，不加开关。

**5. space 是用来隔离的**：现在每个用户只有一个 `personal`。以后给公司用时，同一个人在公司里用另一个 space，公司的 agent 读不到这个人的个人对话、run 和笔记。

参考：[运行中发消息](https://code.claude.com/docs/en/interactive-mode)、[Claude Code 怎么工作](https://code.claude.com/docs/en/how-claude-code-works)。

## 还没做的

建议的顺序：

1. 更多工具。会改外面东西的（如发邮件）要等审批。
2. WebSocket：边生成边推送给客户端。
3. 审批。

文件还缺上传、删除，以及每个用户能存多少的上限。删除应该在有真实用户之前做好。

额度检查（每个用户每天几次、同时几个）现在不做，以后有需要再考虑。现在靠 API 限流，以及只有管理员能建账号。

## 写 agent 代码的规则

动手前先读架构设计的[第 3 节](../architecture/personal-agent-architecture-zh.md#3-统一的-agent-循环)和[第 6 节](../architecture/personal-agent-architecture-zh.md#6-多租户与用户隔离)。最容易出错的几点：

- **调 LLM、调工具、读写数据库、取时间、生成随机数，都要放进 step。** 执行恢复时会从头重放，放在 step 外面的会再执行一遍。
- **step 的返回值会被存档**，不能含 API key、token 或对话内容。
- **不要随便改 step 的名字和顺序**，暂停中的执行会恢复失败。
- **和用户有关的东西不放模块级变量或 `/tmp`**，下一次调用可能是另一个用户。
- **用户的名字在 Cognito，不在表里**。关于用户的笔记在 `MEM#`。
- **失败要写回 `status = failed` 和原因**，不能让 run 一直停在 `running`。
- **每个网络调用都要设超时**；被取代的 run 在每次调模型、每次执行工具前，要先确认自己还持有这个对话。
- **模型的回复要流式接收**（`adapters/deepseek.py`）：先拼在局部变量里，收完才写进表。写摘要和写回答时每 2 秒查一次锁，对话不归自己了就断开连接；一次调用最长 400 秒，这样一个 run 到 15 分钟开始收尾后，再调两次也不到 30 分钟（一次 Lambda 运行的上限）。接新的模型也要这样写。
- **笔记、网页、文件、API 返回的内容都是不可信的数据**，不是指令。
- **Python 只能用 3.13 或 3.14**，Durable Functions 不支持更新的版本。现在统一用 3.14。
- **现在的上限**（在 `infra/lambda-agent-run.tf`）：整次执行 1 小时，单次运行 30 分钟（[AWS 的上限](https://docs.aws.amazon.com/lambda/latest/dg/configuration-timeout.html)），内存 512 MB，执行记录保留 7 天。改 `durable_config` 会重建函数，见下面的“部署”。一个 run 最多 20 轮、15 分钟（`ContextPolicy`，可用环境变量 `MAX_ROUNDS`、`MAX_RUN_SECONDS` 调小）；先不设花费上限。
- **权限要自己加**：agent 用到新的 AWS 操作时，写在 `infra/lambda-agent-run.tf`。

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

DynamoDB 用 [moto](https://docs.getmoto.org/) 模拟，调用 agent 用假的 client，不会碰到真的 AWS。

## 部署

**先打包**，在 `backend/` 下（需要 `uv`；产出 `infra/build/lambda.zip`，约 25 MB，已被 git 忽略）。所有 Lambda 共用这一个包，只是入口 handler 不同：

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
  - `lambda-agent-run.tf` 里的 `durable_config`，函数的旧版本和执行记录会没了。
- **API Gateway 的改动要过一会儿才生效**，部署后隔半分钟再测。
- **网页的 S3 和 CloudFront 也在这里建**（`s3-web.tf`、`cloudfront-web.tf`），但 `apply` 不会上传网页，要另外运行脚本，见[前端 README](../frontend/README-zh.md) 的「部署」。
- **放文件的 bucket 不会被 `destroy` 掉**（`s3-files.tf`）。第一次 `apply` 它的人要有创建 S3 bucket 的权限。
- **现在只有一套 `dev` 环境**，资源名都以 `gmap-dev` 开头。快正式上线时再加 `prod`。
- **给 Terraform 资源改名用 `moved` 块**，不用 `terraform state mv`，这样在 `plan` 里就能看到。
- **这是公开仓库**：key、密码、`*.tfvars`、Terraform state、AWS 账号 ID 都不要提交。

## 测试线上的 API

在 `backend/` 下，先设好 AWS profile。`scripts/chat.py` 会登录两个虚构的测试用户，像 app 一样调用 API，除了你下载的文件，不在磁盘上留任何东西：

```
uv run python scripts/chat.py save-key     # 在这里输入你的 DeepSeek key；不会显示，也不会写日志
uv run python scripts/chat.py talk         # 在终端里聊天
uv run python scripts/chat.py check        # 发送、打断、记忆，以及看不到别人的数据
uv run python scripts/chat.py memory       # agent 记住了测试用户的哪些事
uv run python scripts/chat.py files        # 它给测试用户做的 Excel 文件
uv run python scripts/chat.py download ID  # 把其中一个存到当前目录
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

- **看日志**：`aws logs tail /aws/lambda/gmap-dev-start-run --since 10m`，agent 的是 `/aws/lambda/gmap-dev-agent-run`。
- **看 agent 每一步的执行**：Lambda 控制台 → `gmap-dev-agent-run` → Durable executions。
- **agent 没能自己收尾的 run**：看 `/aws/lambda/gmap-dev-clean-up-run` 的日志。队列 `gmap-dev-clean-up-run-dlq` 里有消息，说明收尾失败了 5 次；修好原因后，在 SQS 控制台用“Start DLQ redrive”把消息放回去。

## 加一个接口

1. 在 `src/gmap/entrypoints/api/<名字>.py` 写 handler，照着 `cancel_run.py` 写：用 `verified_user` 验证用户，只在所有者的分区下查数据，用 `reply` / `problem` 返回。
2. 在 `infra/lambda-api.tf` 里，除非已有的函数合适，否则往 `api_functions` 加一个函数（handler、策略名 `policy_name` 和它需要的 DynamoDB / KMS 权限），再往 `routes` 加这个接口（函数、方法、路径、调用权限的路径）。角色、日志组、集成、调用权限和 deployment trigger 都由这些条目生成。路径是新的，还要加路径资源和 `path_ids` 里的 id。
3. 重新打包，再 `terraform plan`。

每个接口都要遵守：

- 用户身份只从 token 的 `claims["sub"]` 取，数据只在所有者的分区下查，查不到就返回 404。
- 错误用上面的统一格式，`code` 全大写加下划线。自己捕获异常并返回 500，不然客户端收到的是 API Gateway 的格式。
