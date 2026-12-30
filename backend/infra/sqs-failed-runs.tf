# agent 没能自己收尾的 run。agent 的 durable 执行失败、超时或被停止时，Lambda 把当初的调用参数（只有几个 id）
# 放进第一个队列，clean-up-run 函数读出来，标记 run 的结果并放开对话（lambda-clean-up-run.tf）。
# Runs the agent could not close itself. When the agent's durable execution fails, times out or is stopped,
# Lambda puts the event it was started with (a few ids, nothing else) on the first queue. The clean-up-run
# function reads it, marks how the run ended and releases the chat (lambda-clean-up-run.tf).

resource "aws_sqs_queue" "agent_run_dlq" {
  name = "${local.name}-agent-run-dlq"
  # AWS 建议至少是函数超时的 6 倍。收尾失败后，消息要等这么久才会再试。
  # AWS advises at least six times the function's timeout. After a failed clean-up the message waits this long
  # before the next try.
  visibility_timeout_seconds = 6 * local.clean_up_run_timeout

  # 收尾也失败 5 次（约半小时）就移到第二个队列，不会一直失败、一直放回来。
  # After 5 failed clean-ups (about half an hour) the message moves to the second queue, so that it cannot keep
  # failing and coming back.
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.clean_up_run_dlq.arn
    maxReceiveCount     = 5
  })
}

# 没有函数读这个队列：里面有消息，说明收尾的代码或数据库有问题，要人来看。
# Nothing reads this queue: a message here means the clean-up code or the database has a problem that somebody
# has to look at.
resource "aws_sqs_queue" "clean_up_run_dlq" {
  name                      = "${local.name}-clean-up-run-dlq"
  message_retention_seconds = 1209600 # 14 天，最长 / 14 days, the maximum
}
