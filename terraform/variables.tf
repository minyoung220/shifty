# 入力値。公式スタイルガイドに合わせ、すべてに type と description を付け、名前のアルファベット順に並べる
#   https://developer.hashicorp.com/terraform/language/style#file-names
#   https://developer.hashicorp.com/terraform/language/values/variables
# アカウント ID と秘密の ARN はコード（GitHub）に書かず、実行時に渡す
# CloudShell で: export TF_VAR_account_id=$(aws sts get-caller-identity --query Account --output text)
# またはファイルで: terraform.tfvars.example をコピーして terraform.tfvars を作る（.gitignore 済み）

variable "account_id" {
  description = "AWS アカウント ID（既存リソースの取り込み用、コードには書かない）"
  type        = string
}

variable "function_name" {
  description = "本体の Lambda 名（前身プロジェクト Sherpa の名前のまま）"
  type        = string
  default     = "sherpa-rule-test"
}

variable "region" {
  description = "リージョン（東京）"
  type        = string
  default     = "ap-northeast-1"
}

variable "secret_arn" {
  description = "金庫 shifty/twilio の ARN（末尾にランダムな6文字が付くので名前だけでは特定できない）"
  type        = string
}
