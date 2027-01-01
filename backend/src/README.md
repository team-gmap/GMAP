# src: how the code is layered and written

[中文](README-zh.md)

Read this before writing or changing code in `src/`, whether you are a person or an AI. Building, deploying and testing the deployed API are in [backend/README.md](../README.md); Terraform naming is in [infra/README.md](../infra/README.md).

We use hexagonal architecture ("ports and adapters"). The folders follow AWS's [example](https://docs.aws.amazon.com/prescriptive-guidance/latest/patterns/structure-a-python-project-in-hexagonal-architecture-using-aws-lambda.html) and its [sample repository](https://github.com/aws-samples/lambda-hexagonal-architecture-sample).

In one sentence: **the business code only says what it needs (a port) and does not know who does it; the Lambda entry point decides who does it (an adapter).** Changing the model or the database then changes only an adapter, and tests run by passing in a fake.

```
request → entrypoints/ → domain/command_handlers/ → domain/ports/ (interfaces)
              │                                         ↑ implemented by
              └───────────── builds and passes in ── adapters/ → DynamoDB, DeepSeek, KMS, Lambda
```

A simple endpoint (listing chats, say) may call a port straight from `entrypoints/api/`. It does not need a command handler of its own.

## What goes in each folder

| Folder | What goes in | What does not | Example |
|---|---|---|---|
| `entrypoints/api/` | The Lambdas behind API Gateway: verify the user, check the input, call, reply | Business rules, DynamoDB expressions | `cancel_run.py` |
| `entrypoints/agent/` | The agent's durable Lambda and its settings | The agent loop itself | `agent_run.py` |
| `entrypoints/queue/` | Lambdas triggered by an SQS queue: read the message, call, and let an error out so that SQS tries again | Business rules, DynamoDB expressions | `clean_up_run.py` |
| `domain/model/` | The shape of the data (`TypedDict`) and pure rules: no network, no database | Anything specific to one vendor | `context.py`, `run.py` |
| `domain/command_handlers/` | The flow: what happens first, what next, what if it fails | How to reach an outside service | `loop.py`, `tools/`, `learn.py`, `clean_up.py` |
| `domain/ports/` | Interfaces (`Protocol`): what the business code needs from outside | Implementations | `agent_ports.py`, `chat_ports.py` |
| `domain/exceptions/` | The errors the business code knows about | Exceptions of outside libraries | `agent_exceptions.py` |
| `adapters/` | Implementations of the ports, one file per outside service | Business decisions | `deepseek.py`, `dynamo_chats.py` |

## Who may import whom

`tests/test_layers.py` checks this table, and fails when code breaks it.

| A file in | May import from `gmap` | Third-party packages? |
|---|---|---|
| `domain/model/` | `model` | No, standard library only |
| `domain/exceptions/` | `model`, `exceptions` | No |
| `domain/ports/` | `model`, `exceptions`, `ports` | No |
| `domain/command_handlers/` | All of `domain/` | No |
| `adapters/` | `model`, `exceptions`, `ports`, other `adapters` | Yes |
| `entrypoints/` | Everything. **Only this layer may build an adapter** | Yes |

- One exception to "pure": `domain/model/ids.py` makes ids from the time and random digits. It uses only the standard library, so it stays in `model/`.
- Always import by full path (`from gmap.domain.model.run import Run`), never by relative import.
- When the test fails, move the code to where it belongs; do not change the table to make it pass. If a rule really has to change, agree on it together first, then change the test and this README (both languages) at the same time.

## Where new code goes

Ask in this order; the first "yes" is the answer:

1. Does it handle the event a Lambda receives, or build what the client gets back? → `entrypoints/`
2. Does it need boto3, `openai` or the network? → `adapters/`, with its interface in `domain/ports/`.
3. Would it have to change if DeepSeek or DynamoDB were replaced (a context length, a key format)? → that service's file in `adapters/`
4. Does it decide the order in which ports are called? → `domain/command_handlers/`
5. Anything else (the shape of data, rules that depend only on their input) → `domain/model/`

Go by responsibility, not by line count: a long file is no reason to split it, two unrelated jobs in one file is.

## How to write it

### A port says what is needed and what can go wrong

```python
# domain/ports/agent_ports.py
class Model(Protocol):
    def complete(self, messages: list[dict[str, Any]], *, max_tokens: int, ...) -> ModelReply:
        """Raises ModelUnavailable (retry may help) or ModelRefused (it will not)."""
        ...
```

- Name methods in business words (`commit_reply`), not technical ones (`put_item`).
- The docstring says which exceptions it raises and whether it is safe to repeat.
- Parameters and results use only types from `domain/model/` and Python's own, never a boto3 or `openai` type.
- For a single action used in one place, a `Callable[...]` in `Deps` is enough; it needs no `Protocol` (see `has_key` in `start_run.py`).

### An adapter implements a port and turns outside errors into ours

```python
# adapters/deepseek.py
class DeepSeekModel:                       # no (Model): matching methods are enough, pyright checks
    def __init__(self, load_key: Callable[[], str], model: str) -> None: ...
```

- Clients, table names and keys come in through `__init__`; an adapter does not read environment variables.
- No outside library's exception may reach `domain/`: turn it into one from `domain/exceptions/` here. The original error could contain a key, so do not pass it along.
- Every network call has a timeout.

### A command handler gets the outside world through its parameters

```python
# domain/command_handlers/loop.py
def run_agent(run: Run, chats: ChatStore, model: Model, steps: Steps, policy: ContextPolicy) -> Outcome:
```

- Type the parameters as ports, not as concrete classes.
- The time, random values and environment variables also come from outside, or go in a step.

### An entry point puts the parts together, then calls

```python
import boto3                               # imports always go at the top of the file

from gmap.adapters.dynamo_chats import DynamoChatStore

@dataclass(frozen=True)
class Deps:                                # everything this function needs, typed as ports
    chats: ChatApi
    launch: Callable[[str, str, str, str], None]

@cache                                     # built once per Lambda environment
def deps() -> Deps:
    dynamodb: Any = boto3.resource("dynamodb", config=aws_config())
    ...

def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    user_id = verified_user(event)         # the only source of who is asking
    ...
```

- Imports go at the top of the file, not inside `deps()`. Lambda gives extra CPU while a function starts up; once the handler runs, CPU depends on the memory setting. With the imports inside `deps()`, the first request after a cold start took 7 seconds at 256 MB.
- `Deps` holds clients and settings, **never a user's data or key**: the next call may be another user's.
- Tests replace `deps` with `monkeypatch` to pass in fakes.

## Common tasks

### Add an endpoint

See "Adding an endpoint" in [backend/README.md](../README.md). If it needs a new read or write, do "Store a new kind of data" first.

### Store a new kind of data

1. `domain/model/`: write its shape as a `TypedDict` (it has to fit in a durable checkpoint).
2. `domain/ports/chat_ports.py`: add the methods, to `ChatStore` for the agent or `ChatApi` for the endpoints.
3. `adapters/dynamo_chats.py`: add a key function (like `memory_sk`) and the implementation, and update the list of keys at the top of the file. Every `pk` starts with `USER#<sub>`.
4. Tests: `tests/test_dynamo_contract.py` checks the real implementation against moto; the fakes in `tests/fakes.py` and `tests/test_handlers.py` need the methods too.
5. `infra/`: check that the functions using it have the DynamoDB permissions they need.
6. If the contract between the Lambdas changes, update `backend/README*.md` as well.

### Add a step to the agent

1. Write it in `domain/command_handlers/`, wrapped in `steps.run("<name>", ...)`.
2. The result is saved in a checkpoint: return ids, flags and counts, never message text or a key.
3. Use `retry=True` only if doing it twice is safe. Only `Transient` errors are retried. `patient=True` retries for several minutes: only for a step that costs nothing to repeat (`finish`). A step that calls the model uses `paid=True`: it retries `Transient` errors, is not run again if the function dies inside it, and must not raise when saving the model's result fails.
4. Never rename or reorder existing steps.
5. Tests: the flow with fake ports (`tests/test_agent_loop.py`); retries and checkpoints with the SDK's local runner (`tests/test_agent_run_handler.py`).

The other rules are under "Rules for the agent code" in [backend/README.md](../README.md).

### Give the agent a new tool

How the loop runs is under "How the tool loop runs" in [backend/README.md](../README.md).

1. Add a file to `domain/command_handlers/tools/` (related tools share one): write a function that returns a `Tool`, following `current_time_tool.py`, or a tuple of them, following `excel_tools.py`. `toolbox.py` is shared by every tool and does not change when you add one. `spec` is what the model sees: the name, the description and the arguments (JSON Schema). `run` gets the arguments and a `ToolContext` (the run, and which call of it this is) and returns text.
2. **The model wrote the arguments, so do not trust them**: check each one. Who the user is comes only from the run (`context.run`), never from an argument.
3. When it cannot be done, raise `ToolFailed`. The model reads the text: say what to change, and put nothing internal in it. Any other exception counts as a crash.
4. **It has to be safe to run twice**: a tool's step is retried automatically. A tool that writes names what it writes after the call (`context.seq`, `context.index`), so a repeat writes the same thing again. Do not add one that sends email, pays or deletes yet; that needs approvals and an "at most once" step.
5. If it needs the network or the database, do as for anything else: the interface in `domain/ports/`, the implementation in `adapters/`, passed in to the tool.
6. `entrypoints/agent/agent_run.py`: put it in the `Toolbox`. If it uses a new AWS operation, add the permission in `infra/lambda-agent-run.tf`.
7. Tests: the tool itself in a file of its own (such as `tests/test_excel_tools.py`; `toolbox.py` and the time tool are in `tests/test_tools.py`), together with the loop in `tests/test_agent_tools_loop.py`.

### Add another model

1. `adapters/<vendor>.py`: implement `Model`, following `deepseek.py`: streaming, `still_wanted`, a limit on the total time, turning errors into ours, and turning our `reasoning`, `tool_calls` and tool results into its format. The context length goes here too.
2. `entrypoints/agent/agent_run.py`: choose the model in `model_for`.
3. Change the places that name DeepSeek today: `model_key.py` (accepts only `deepseek`), `start_run.py` (checks that a key is saved), `domain/model/run.py` (error texts shown to the user), `estimate_tokens` in `domain/model/context.py` (uses DeepSeek's ratios), `infra/lambda-agent-run.tf` (`DEEPSEEK_MODEL`).
4. How a user picks a model, and how an old chat is converted when the model changes, is not decided yet. Agree on it before writing code.

## Tests

| What | How | Example |
|---|---|---|
| `domain/model/` | Call it directly, no fakes needed | `test_context.py` |
| `domain/command_handlers/` | The fake ports in `tests/fakes.py` | `test_agent_loop.py`, `test_agent_tools_loop.py`, `test_tools.py` |
| `adapters/` | moto, boto3's `Stubber`, or a fake server on localhost | `test_dynamo_contract.py`, `test_lambda_runs.py`, `test_deepseek.py` |
| `entrypoints/` | Replace `deps`, pass in a made-up event | `test_handlers.py`, `test_clean_up_run.py` |
| The parts fit together | Build the real adapters, no network | `test_wiring.py` |
| The layer rules | Read every file's imports | `test_layers.py` |

## Do not

- Import boto3, `openai` or the durable SDK in `domain/`.
- Put one vendor's numbers, key formats or error codes in `domain/`.
- Make business decisions in an adapter, such as whether a chat is long enough to compact.
- Build an adapter inside a command handler.
- Create empty folders, empty interfaces or extra wrappers for something that may be needed later.

## Where we differ from the AWS example

| AWS example | Ours | Why |
|---|---|---|
| The top folder is `app/` | `src/gmap/` | It is our package name |
| Has `commands/` and `events/` | Neither | Nothing to put there yet; add them when needed |
| Tests live inside each layer | All in `backend/tests/` | The whole of `src/gmap/` goes into the Lambda package |
| Ports are abstract classes (`ABC`) | `Protocol` | An adapter need not inherit from the port, and pyright checks it all the same |
| One file per command | Files by purpose | There are only three flows so far: answering, learning and cleaning up |
