# State lives in S3 (bucket in s3-terraform-state.tf), shared by everyone on the team. It holds the smoke
# test user's password in plain text, hence a private, encrypted bucket. use_lockfile keeps a .tflock file
# in S3 so two people never apply at once. Backend blocks cannot use variables, so everything is written out.
# No profile here: credentials come from AWS_PROFILE, since each person names their profile differently.
#
# state 放 S3（bucket 见 s3-terraform-state.tf），团队共用一份；里面有 smoke test 账号的明文密码，所以 bucket
# 不公开、加密。use_lockfile 在 S3 里放一个 .tflock 锁文件，两个人不会同时 apply。
# backend 块不能用变量，所以都写死。这里不写 profile：每个人的 profile 名字不一样，凭证从 AWS_PROFILE 读。

terraform {
  backend "s3" {
    bucket       = "team-gmap-tfstate"
    key          = "dev/terraform.tfstate" # one state per environment / 每个环境一份
    region       = "ap-southeast-2"        # keep equal to var.region / 和 var.region 保持一致
    encrypt      = true
    use_lockfile = true
  }
}
