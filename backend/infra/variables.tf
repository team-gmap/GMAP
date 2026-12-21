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
