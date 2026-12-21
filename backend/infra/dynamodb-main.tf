# 单表：所有用户数据放在 pk = USER#<Cognito sub> 下（设计文档 6.3），按“当前用户的分区 + 资源 ID”去查，
# 用别人的 sub 什么都查不到。
#   USER#<sub> / RUN#<run_id>       一次 agent 执行（启动 Lambda 建，agent 更新）
#   USER#<sub> / PROFILE            偏好、默认模型、长期记忆（以后；名字在 Cognito，不放这里）
#   USER#<sub> / KEY#<provider>     BYOK key，KMS 加密（以后）
#   USER#<sub> / CONN#<service>     已连接的服务，OAuth token，KMS 加密（以后）
#   USER#<sub> / SCHED#<id>         定时任务（以后）
# 现在不建 Stream、GSI、TTL：WebSocket 要按连接 ID 反查用户时加 GSI，有会过期的数据时加 TTL。
#
# Single table: every user-owned item sits under pk = USER#<Cognito sub> (design doc 6.3) and is looked up by
# "the caller's partition + resource ID", so another user's sub finds nothing.
#   USER#<sub> / RUN#<run_id>       one agent run (created by the start Lambda, updated by the agent)
#   USER#<sub> / PROFILE            preferences, default model, long-term memory (later; the name lives in Cognito)
#   USER#<sub> / KEY#<provider>     BYOK key, KMS-encrypted (later)
#   USER#<sub> / CONN#<service>     connected service, OAuth token, KMS-encrypted (later)
#   USER#<sub> / SCHED#<id>         schedule (later)
# No stream, GSI or TTL yet: add a GSI when WebSocket needs connection ID -> user, TTL when data expires.

resource "aws_dynamodb_table" "main" {
  name = local.name

  # 按需计费：不用预估流量，没人用就不花钱。
  # On demand: no capacity to plan, nothing to pay when idle.
  billing_mode = "PAY_PER_REQUEST"

  hash_key  = "pk"
  range_key = "sk"

  attribute {
    name = "pk"
    type = "S"
  }

  attribute {
    name = "sk"
    type = "S"
  }

  # 误删误改时能恢复到 35 天内的任意时刻；按表的大小收费，现在几乎为零。
  # Restore to any point in the last 35 days after a bad write; billed by table size, near zero for now.
  point_in_time_recovery {
    enabled = true
  }

  # 删表会连数据一起删掉。真要删先把它改成 false 并 apply。
  # Deleting the table deletes its data. To delete it, set this to false and apply first.
  deletion_protection_enabled = true

  # 加密不写：用默认的 AWS 自有密钥，免费。
  # Encryption left out: the default AWS owned key, at no cost.
}
