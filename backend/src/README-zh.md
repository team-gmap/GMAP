# src：代码怎么分层、怎么写

[English](README.md)

写或改 `src/` 里的代码之前先看这一份，人和 AI 都一样。怎么打包、部署、测线上见 [backend/README-zh.md](../README-zh.md)，Terraform 命名见 [infra/README-zh.md](../infra/README-zh.md)。

我们用六边形架构（也叫「端口与适配器」），目录照 AWS 的[示例](https://docs.aws.amazon.com/prescriptive-guidance/latest/patterns/structure-a-python-project-in-hexagonal-architecture-using-aws-lambda.html)和[示例仓库](https://github.com/aws-samples/lambda-hexagonal-architecture-sample)。

一句话：**业务代码只说「我需要什么」（port），不知道是谁做的；谁来做（adapter），由 Lambda 入口决定。** 这样换模型、换数据库时只改 adapter，测试时换成假的就能跑。

```
请求 → entrypoints/ → domain/command_handlers/ → domain/ports/（接口）
           │                                          ↑ 实现
           └────────────── 创建并传进去 ──────── adapters/ → DynamoDB、DeepSeek、KMS、Lambda
```

简单的接口（如读对话列表）可以由 `entrypoints/api/` 直接调 port，不必为它多写一个 command handler。

## 每个文件夹放什么

| 文件夹 | 放什么 | 不放什么 | 例子 |
|---|---|---|---|
| `entrypoints/api/` | API Gateway 后面的 Lambda：验证用户、检查参数、调用、返回 | 业务规则、DynamoDB 语句 | `cancel_run.py` |
| `entrypoints/agent/` | agent 的 Durable Lambda 和它的设置 | agent 循环本身 | `agent_run.py` |
| `entrypoints/queue/` | 由 SQS 队列触发的 Lambda：读出消息、调用，出错就抛出去让 SQS 重试 | 业务规则、DynamoDB 语句 | `clean_up_run.py` |
| `domain/model/` | 数据的样子（`TypedDict`）和纯规则：不联网、不读写数据库 | 某个厂商特有的东西 | `context.py`、`run.py` |
| `domain/command_handlers/` | 安排流程：先做什么、后做什么、出错怎么办 | 具体怎么连外部服务 | `loop.py`、`tools/`、`learn.py`、`clean_up.py` |
| `domain/ports/` | 接口（`Protocol`）：业务代码需要外面做什么 | 实现 | `agent_ports.py`、`chat_ports.py` |
| `domain/exceptions/` | 业务代码认识的错误 | 外部库的异常 | `agent_exceptions.py` |
| `adapters/` | port 的实现，一个文件连一个外部服务 | 业务决定 | `deepseek.py`、`dynamo_chats.py` |

## 谁可以 import 谁

`tests/test_layers.py` 会检查这张表，违反了测试就失败。

| 文件在 | 可以 import `gmap` 里的 | 可以用第三方库吗 |
|---|---|---|
| `domain/model/` | `model` | 不可以，只用标准库 |
| `domain/exceptions/` | `model`、`exceptions` | 不可以 |
| `domain/ports/` | `model`、`exceptions`、`ports` | 不可以 |
| `domain/command_handlers/` | 整个 `domain/` | 不可以 |
| `adapters/` | `model`、`exceptions`、`ports`、其他 `adapters` | 可以 |
| `entrypoints/` | 都可以。**只有这里能创建 adapter** | 可以 |

- 纯规则里有一个例外：`domain/model/ids.py` 用时间和随机数生成编号，只用标准库，所以留在 `model/`。
- import 一律写全路径（`from gmap.domain.model.run import Run`），不用相对 import。
- 测试失败时，把代码移到对的地方，不要改表来让它通过。真的要改规则，先两个人商量，再同时改测试和这份 README（中英两份）。

## 新代码放哪

按顺序问，第一个答「是」的就是：

1. 它在处理 Lambda 收到的 event，或拼返回给客户端的内容吗？→ `entrypoints/`
2. 它要 import boto3、`openai`，或要联网吗？→ `adapters/`，再在 `domain/ports/` 写它的接口。
3. 换掉 DeepSeek 或 DynamoDB，它就要跟着改吗（如上下文长度、键的格式）？→ 对应的 `adapters/`
4. 它在安排几个 port 的先后顺序吗？→ `domain/command_handlers/`
5. 剩下的（数据的样子、只看输入就能算出结果的规则）→ `domain/model/`

看职责，不看行数：文件长不是拆分的理由，做了两件不相干的事才是。

## 怎么写

### port：说清楚要什么、会出什么错

```python
# domain/ports/agent_ports.py
class Model(Protocol):
    def complete(self, messages: list[dict[str, Any]], *, max_tokens: int, ...) -> ModelReply:
        """Raises ModelUnavailable (retry may help) or ModelRefused (it will not)."""
        ...
```

- 用业务的话命名（`commit_reply`），不用技术的话（`put_item`）。
- docstring 写明会抛哪些异常、能不能重复调用。
- 参数和返回值只用 `domain/model/` 里的类型和 Python 自带的类型，不能出现 boto3 或 `openai` 的类型。
- 只有一个动作、一个地方用时，在 `Deps` 里写 `Callable[...]` 就够了，不用为它建一个 `Protocol`（见 `start_run.py` 的 `has_key`）。

### adapter：实现 port，把外部的错误换成我们的

```python
# adapters/deepseek.py
class DeepSeekModel:                       # 不用写 (Model)：方法对得上就行，pyright 会检查
    def __init__(self, load_key: Callable[[], str], model: str) -> None: ...
```

- client、表名、key 都从 `__init__` 传进来，adapter 自己不读环境变量。
- 外部库的异常不能漏到 `domain/`：在这里换成 `domain/exceptions/` 里的。原来的错误信息可能带着 key，不要接着传出去。
- 每个网络调用都要设超时。

### command handler：只通过参数拿到外面的东西

```python
# domain/command_handlers/loop.py
def run_agent(run: Run, chats: ChatStore, model: Model, steps: Steps, policy: ContextPolicy) -> Outcome:
```

- 参数的类型写 port，不写具体的类。
- 时间、随机数、环境变量也从外面传进来，或放进 step 里。

### entrypoint：组装，然后调用

```python
import boto3                               # import 一律写在文件顶部

from gmap.adapters.dynamo_chats import DynamoChatStore

@dataclass(frozen=True)
class Deps:                                # 这个函数需要的全部东西，类型写 port
    chats: ChatApi
    launch: Callable[[str, str, str, str], None]

@cache                                     # 每个 Lambda 环境只建一次
def deps() -> Deps:
    dynamodb: Any = boto3.resource("dynamodb", config=aws_config())
    ...

def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    user_id = verified_user(event)         # 用户身份只从这里来
    ...
```

- import 写在文件顶部，不写在 `deps()` 里。理由：Lambda 初始化时 CPU 多，进了 handler 就只按内存分。写在 `deps()` 里时，256 MB 的函数冷启动后第一个请求要 7 秒。
- `Deps` 只放 client 和设置，**绝不放用户的数据或 key**：下一次调用可能是另一个用户。
- 测试时用 `monkeypatch` 把 `deps` 换掉，就能传进假的。

## 常见任务

### 加一个接口

写法见 [backend/README-zh.md](../README-zh.md) 的「加一个接口」。需要新的读写时，先做下面的「加一种要存的数据」。

### 加一种要存的数据

1. `domain/model/`：用 `TypedDict` 写它的样子（要能存进 Durable 的存档）。
2. `domain/ports/chat_ports.py`：加方法。agent 用的加在 `ChatStore`，接口用的加在 `ChatApi`。
3. `adapters/dynamo_chats.py`：加键的函数（照 `memory_sk`）和实现，更新文件开头的键列表。`pk` 一律以 `USER#<sub>` 开头。
4. 测试：`tests/test_dynamo_contract.py` 用 moto 测真的实现；`tests/fakes.py` 和 `tests/test_handlers.py` 里的假实现也要加上。
5. `infra/`：检查用到它的函数有没有需要的 DynamoDB 权限。
6. 改了 Lambda 之间的约定，要同步 `backend/README*.md`。

### 给 agent 加一步

1. 在 `domain/command_handlers/` 写，用 `steps.run("<名字>", ...)` 包起来。
2. 返回值会被存档：只返回编号、标记、数量，不返回对话内容或 key。
3. 重做一次也安全，才写 `retry=True`。只有 `Transient` 这类错误会重试。`patient=True` 会重试几分钟，只用于重做不花钱的步骤（`finish`）。调用模型的步骤用 `paid=True`：`Transient` 错误照常重试；如果函数在步骤中途崩溃，不会重跑；保存模型结果失败时不能抛异常。
4. 已有的 step 不改名、不换顺序。
5. 测试：流程用假的 port（`tests/test_agent_loop.py`）；重试和存档用 SDK 的本地执行器（`tests/test_agent_run_handler.py`）。

其他规则见 [backend/README-zh.md](../README-zh.md) 的「写 agent 代码的规则」。

### 给 agent 加一个工具

循环怎么跑见 [backend/README-zh.md](../README-zh.md) 的「工具循环怎么跑」。

1. 在 `domain/command_handlers/tools/` 加一个文件（一组相关的工具放同一个文件）：照 `current_time_tool.py` 写一个函数，返回 `Tool`；一组工具照 `excel_tools.py`，返回一个元组。`toolbox.py` 是所有工具共用的，加工具时不用改。`spec` 是给模型看的名字、说明和参数（JSON Schema）；`run` 收到参数和一个 `ToolContext`（当前的 run，以及这是其中第几个调用），返回一段文字。
2. **参数是模型写的，不可信**：每一项都自己检查。用户是谁只从 run 里取（`context.run`），绝不从参数里取。
3. 做不到就抛 `ToolFailed`，文字是给模型看的：写清楚怎么改，不放内部信息。其他异常会被当成程序崩了。
4. **重做一次也要安全**：工具的 step 会自动重试。会写东西的工具用这次调用来给写的东西命名（`context.seq`、`context.index`），重做时写的还是同一个。会发邮件、付款、删东西的先不要加，要等审批和「最多执行一次」。
5. 要联网或读写数据库时，和别的功能一样：接口写在 `domain/ports/`，实现写在 `adapters/`，再传进工具。
6. `entrypoints/agent/agent_run.py`：放进 `Toolbox`。用到新的 AWS 操作时，在 `infra/lambda-agent-run.tf` 加权限。
7. 测试：工具本身放单独的文件（如 `tests/test_excel_tools.py`），`toolbox.py` 和查时间在 `tests/test_tools.py`，和循环一起跑在 `tests/test_agent_tools_loop.py`。

### 接一个新的模型

1. `adapters/<厂商>.py`：实现 `Model`，照 `deepseek.py` 写：流式接收、`still_wanted`、总时长上限、错误转换，还有把我们的 `reasoning`、`tool_calls`、工具结果换成它的格式。上下文长度也放在这里。
2. `entrypoints/agent/agent_run.py`：在 `model_for` 里选用哪个模型。
3. 现在写死了 DeepSeek 的地方要一起改：`model_key.py`（只接受 `deepseek`）、`start_run.py`（检查有没有 key）、`domain/model/run.py`（给用户看的错误文字）、`domain/model/context.py` 的 `estimate_tokens`（按 DeepSeek 的比例估算）、`infra/lambda-agent-run.tf`（`DEEPSEEK_MODEL`）。
4. 用户怎么选模型、换模型后旧对话怎么转换还没定，先商量再写。

## 测试

| 测什么 | 怎么测 | 例子 |
|---|---|---|
| `domain/model/` | 直接调用，不需要假的东西 | `test_context.py` |
| `domain/command_handlers/` | 用 `tests/fakes.py` 里的假 port | `test_agent_loop.py`、`test_agent_tools_loop.py`、`test_tools.py` |
| `adapters/` | moto、boto3 的 `Stubber`，或本机的假服务器 | `test_dynamo_contract.py`、`test_lambda_runs.py`、`test_deepseek.py` |
| `entrypoints/` | 换掉 `deps`，传进假的 event | `test_handlers.py`、`test_clean_up_run.py` |
| 组装对不对 | 用真的 adapter 建一遍，不联网 | `test_wiring.py` |
| 分层规则 | 读每个文件的 import | `test_layers.py` |

## 不要做

- 在 `domain/` 里 import boto3、`openai` 或 Durable SDK。
- 在 `domain/` 里写某个厂商特有的数字、键的格式或错误码。
- 在 adapter 里做业务决定，如「太长了要不要压缩」。
- 在 command handler 里自己创建 adapter。
- 为以后可能用到的东西先建空文件夹、空接口或多包一层。

## 和 AWS 示例不一样的地方

| AWS 示例 | 我们 | 理由 |
|---|---|---|
| 最外层叫 `app/` | `src/gmap/` | 这是我们的包名 |
| 有 `commands/`、`events/` | 没有 | 现在没有东西可放，需要时再加 |
| 测试放在每一层里面 | 都在 `backend/tests/` | 整个 `src/gmap/` 会打进 Lambda 的包 |
| port 用抽象类（`ABC`） | 用 `Protocol` | adapter 不用继承 port，pyright 一样会检查 |
| 每个命令一个文件 | 按用途分文件 | 现在只有「回答」「学习」「收尾」三个流程 |
