# No profile here: credentials come from AWS_PROFILE (e.g. $env:AWS_PROFILE = "gmap"), since each person
# names their profile differently.
# 这里不写 profile：凭证从 AWS_PROFILE 读（如 $env:AWS_PROFILE = "gmap"），每个人的 profile 名字不一样。
provider "aws" {
  region = var.region

  # Tag every resource so the console and billing can be filtered by project and environment.
  # 所有资源统一打标签，控制台和账单里能按项目、环境筛选。
  default_tags {
    tags = {
      Project     = "gmap"
      Environment = var.environment
      ManagedBy   = "terraform"
    }
  }
}
