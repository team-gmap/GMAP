# infra: Terraform naming rules

[中文](README-zh.md)

Every AWS resource of GMAP is defined in this directory: the backend, and the S3 bucket and CloudFront for the web page. For packaging and deploying, see "Deploying" in [backend/README.md](../README.md). This file only covers naming; read it before adding or changing a resource.

Rules marked "official" come from HashiCorp's [Terraform Style Guide](https://developer.hashicorp.com/terraform/language/style). The rest are our own.

## Files

| Kind of file | Rule | Example |
|---|---|---|
| Files that hold resources | `service-purpose.tf`, lowercase, hyphens | `kms-secrets.tf`, `dynamodb-main.tf` |
| Lambdas behind ordinary endpoints | All in `lambda-api.tf`, one entry each in `api_functions` | `start-run`, `chats` |
| Lambdas with special settings | A file of their own: `lambda-<function purpose>.tf` | `lambda-agent-run.tf` (durable), `lambda-clean-up-run.tf` (triggered by a queue) |
| Standard files (official) | Fixed names, listed below | |

| Standard file | What goes in it |
|---|---|
| `terraform.tf` | Terraform and provider versions |
| `backend.tf` | Where the state is stored |
| `providers.tf` | Provider configuration |
| `main.tf` | Data sources shared by several files |
| `locals.tf` | Locals shared by several files; a local used by one file sits at the top of that file |
| `variables.tf` | All variables, in alphabetical order |
| `outputs.tf` | All outputs, in alphabetical order |

## Names

| Kind of name | Rule | Example |
|---|---|---|
| Resource names in Terraform (official) | A noun, underscores, without repeating the resource type | `aws_lambda_function.agent_run`, not `agent_run_lambda` |
| Resource names in AWS | `gmap-<environment>-<purpose>`, hyphens; take the prefix from `local.name`, never type it | `gmap-dev-start-run` |
| Dead-letter queues | `<the function that failed>-dlq`, after the function whose failed messages it holds | `gmap-dev-agent-run-dlq` |
| Inline policy names | Say what the policy allows, hyphens | `save-model-key`, not `table-and-extras` |
| Variables, outputs, locals | Underscores | `log_retention_days` |
| `for_each` keys | Hyphens if the key becomes part of an AWS name, otherwise underscores | `start-run` in `api_functions`, `start_run` in `routes` |

Exceptions: there is only one DynamoDB table, so it is just `gmap-dev`; names that must be globally unique may also differ, such as the state bucket `team-gmap-tfstate`.

## A Lambda's names must match

One function uses the same words everywhere; only hyphens and underscores differ. The entry file's name decides.

| Where | Endpoint function | Agent | Function behind a queue |
|---|---|---|---|
| Entry file in `src/gmap/entrypoints/` | `api/start_run.py` | `agent/agent_run.py` | `queue/clean_up_run.py` |
| Terraform file | `lambda-api.tf` | `lambda-agent-run.tf` | `lambda-clean-up-run.tf` |
| Terraform address | `aws_lambda_function.api["start-run"]` | `aws_lambda_function.agent_run` | `aws_lambda_function.clean_up_run` |
| Function and role in AWS | `gmap-dev-start-run` | `gmap-dev-agent-run` | `gmap-dev-clean-up-run` |
| Log group | `/aws/lambda/gmap-dev-start-run` | `/aws/lambda/gmap-dev-agent-run` | `/aws/lambda/gmap-dev-clean-up-run` |

## Renaming

- **Only the name in Terraform changes**: add a `moved` block; do not use `terraform state mv`. Delete the block once every environment has applied it.
- **The name in AWS changes**: many resources are deleted and recreated, such as Lambdas, IAM roles, log groups, DynamoDB tables and user pools. Their data, logs or old versions are lost.
- Check the `plan` for `destroy` or `must be replaced`, and `apply` only if what goes can be lost.
