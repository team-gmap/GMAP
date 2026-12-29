variable "environment" {
  description = "环境名，进所有资源名的前缀（gmap-dev-…）和 Environment 标签 / Environment name, used in every resource name prefix (gmap-dev-…) and the Environment tag."
  type        = string
  default     = "dev"

  validation {
    condition     = contains(["dev", "prod"], var.environment)
    error_message = "environment must be \"dev\" or \"prod\"."
  }
}

variable "log_retention_days" {
  description = "Lambda 日志在 CloudWatch 保留几天 / Days to keep Lambda logs in CloudWatch."
  type        = number
  default     = 14
}

variable "region" {
  description = "部署区域（悉尼），要和 backend.tf 的 region 一致 / Deployment region (Sydney); keep equal to the region in backend.tf."
  type        = string
  default     = "ap-southeast-2"
}

variable "deepseek_model" {
  description = "agent 默认用的 DeepSeek 模型 / DeepSeek model the agent calls."
  type        = string
  default     = "deepseek-flash"
}

variable "compact_at_tokens" {
  description = "对话达到这么多 token 就先做摘要再回复；正式用 600000，测试时调小才能在短对话上看到压缩 / A chat this big is summarised before the next reply. 600000 in real use; lower it to see compaction on a short chat."
  type        = number
  default     = 600000
}

variable "keep_recent_tokens" {
  description = "摘要后逐字保留的最新消息大小，必须小于 compact_at_tokens / Newest messages kept word for word after a summary; must be below compact_at_tokens."
  type        = number
  default     = 50000
}
