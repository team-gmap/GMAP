# 把 dev 里已经部署的 mock 启动 Lambda（lambda-start-run.tf，已删除）接到现在 lambda-api.tf 里同名的资源上。
# 没有这些 moved，第一次 apply 会想「新建 gmap-dev-start-run」同时「删掉旧的 gmap-dev-start-run」，名字撞上，apply 失败。
# 有了它们，Terraform 只是改名并就地更新，不删不重建。已经 apply 过之后可以留着，也可以删掉。
# The mock start Lambda already deployed in dev (lambda-start-run.tf, now deleted) is adopted by the resources of the
# same name in lambda-api.tf. Without these moves the first apply would try to create gmap-dev-start-run while
# destroying the old gmap-dev-start-run, and fail on the name clash. With them Terraform renames the addresses and
# updates in place; nothing is deleted or rebuilt. Safe to keep after the first apply, or to delete.

moved {
  from = aws_cloudwatch_log_group.start_run
  to   = aws_cloudwatch_log_group.api["start-run"]
}

moved {
  from = aws_iam_role.start_run
  to   = aws_iam_role.api["start-run"]
}

moved {
  from = aws_iam_role_policy_attachment.start_run_logs
  to   = aws_iam_role_policy_attachment.api_logs["start-run"]
}

# 内联策略改了名字（run-records-and-start-agent → table-and-extras），所以这一个会被替换，角色本身不变。
# The inline policy was renamed (run-records-and-start-agent → table-and-extras), so this one is replaced; the role is not.
moved {
  from = aws_iam_role_policy.start_run
  to   = aws_iam_role_policy.api["start-run"]
}

moved {
  from = aws_lambda_function.start_run
  to   = aws_lambda_function.api["start-run"]
}

# POST /v1/runs 的方法和集成：路径资源 aws_api_gateway_resource.runs 地址没变。
# The POST /v1/runs method and integration; the path resource aws_api_gateway_resource.runs kept its address.
moved {
  from = aws_api_gateway_method.runs_post
  to   = aws_api_gateway_method.route["start_run"]
}

moved {
  from = aws_api_gateway_integration.runs_post
  to   = aws_api_gateway_integration.route["start_run"]
}

moved {
  from = aws_lambda_permission.api_start_run
  to   = aws_lambda_permission.route["start_run"]
}
