# 加密用户模型 key 的 KMS 密钥。key 以密文存在 DynamoDB（USER#<sub> / KEY#<provider>），只在 agent 调用模型的那个 step 里解密。
# 一个密钥每月约 1 美元，存在期间一直收费。
# KMS key that encrypts users' model keys. They sit in DynamoDB as ciphertext (USER#<sub> / KEY#<provider>) and are
# decrypted only inside the agent step that calls the model. About USD 1 a month while the key exists.

resource "aws_kms_key" "secrets" {
  description         = "${local.name}: users' model keys / 用户的模型 key"
  enable_key_rotation = true

  # 删除有等待期，期间可以取消；dev 短一些。
  # Deleting waits this long and can be cancelled; shorter for dev.
  deletion_window_in_days = var.environment == "prod" ? 30 : 7
}

resource "aws_kms_alias" "secrets" {
  name          = "alias/${local.name}-secrets"
  target_key_id = aws_kms_key.secrets.key_id
}
