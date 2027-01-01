# infra：Terraform 命名规则

[English](README.md)

GMAP 在 AWS 上的全部资源都在这个目录里：后端，以及放网页的 S3 和 CloudFront。怎么打包和部署见 [backend/README-zh.md](../README-zh.md) 的「部署」。这里只写命名规则，加或改资源之前先看一遍。

标了「官方」的来自 HashiCorp 的 [Terraform Style Guide](https://developer.hashicorp.com/terraform/language/style)，其他是我们自己定的。

## 文件

| 哪种文件 | 规则 | 例子 |
|---|---|---|
| 放资源的文件 | `服务-用途.tf`，小写，用连字符 | `kms-secrets.tf`、`dynamodb-main.tf` |
| 普通接口的 Lambda | 都写进 `lambda-api.tf`，在 `api_functions` 里加一条 | `start-run`、`chats` |
| 配置特殊的 Lambda | 单独一个文件：`lambda-<函数用途>.tf` | `lambda-agent-run.tf`（Durable）、`lambda-clean-up-run.tf`（队列触发） |
| 固定文件（官方） | 名字不变，见下表 | |

| 固定文件 | 放什么 |
|---|---|
| `terraform.tf` | Terraform 和 provider 的版本 |
| `backend.tf` | state 存在哪 |
| `providers.tf` | provider 的配置 |
| `main.tf` | 多个文件共用的 data source |
| `locals.tf` | 多个文件共用的 locals；只有一个文件用的，写在那个文件顶部 |
| `variables.tf` | 全部变量，按字母排 |
| `outputs.tf` | 全部输出，按字母排 |

## 名字

| 哪种名字 | 规则 | 例子 |
|---|---|---|
| Terraform 里的资源名（官方） | 名词，用下划线，不重复资源类型 | `aws_lambda_function.agent_run`，不写 `agent_run_lambda` |
| AWS 上的资源名 | `gmap-<环境>-<用途>`，用连字符；前缀用 `local.name`，不手写 | `gmap-dev-start-run` |
| 死信队列 | `<出错的函数>-dlq`：哪个函数处理失败的消息，就用哪个函数的名字 | `gmap-dev-agent-run-dlq` |
| 内联策略名 | 说清楚给了什么权限，用连字符 | `save-model-key`，不写 `table-and-extras` |
| 变量、输出、locals | 用下划线 | `log_retention_days` |
| `for_each` 的键 | 键会拼进 AWS 名字的用连字符，其他用下划线 | `api_functions` 用 `start-run`，`routes` 用 `start_run` |

例外：DynamoDB 只有一张表，就叫 `gmap-dev`；全球唯一的名字也可以不照这个写，如 state 桶 `team-gmap-tfstate`。

## Lambda 的名字要对得上

同一个函数，各处用同一个词，只差连字符和下划线。以入口文件的名字为准。

| 在哪里 | 接口函数 | agent | 队列触发的函数 |
|---|---|---|---|
| 入口文件 `src/gmap/entrypoints/` | `api/start_run.py` | `agent/agent_run.py` | `queue/clean_up_run.py` |
| Terraform 文件 | `lambda-api.tf` | `lambda-agent-run.tf` | `lambda-clean-up-run.tf` |
| Terraform 地址 | `aws_lambda_function.api["start-run"]` | `aws_lambda_function.agent_run` | `aws_lambda_function.clean_up_run` |
| AWS 上的函数、角色 | `gmap-dev-start-run` | `gmap-dev-agent-run` | `gmap-dev-clean-up-run` |
| 日志组 | `/aws/lambda/gmap-dev-start-run` | `/aws/lambda/gmap-dev-agent-run` | `/aws/lambda/gmap-dev-clean-up-run` |

## 改名

- **只改 Terraform 里的名字**：加 `moved` 块，不用 `terraform state mv`。所有环境都 `apply` 过之后，再删掉 `moved` 块。
- **改 AWS 上的名字**：很多资源会删掉重建，如 Lambda、IAM 角色、日志组、DynamoDB 表、user pool。重建会丢掉里面的数据、日志或旧版本。
- 改完先看 `plan` 里有没有 `destroy` 或 `must be replaced`，确认可以丢再 `apply`。
