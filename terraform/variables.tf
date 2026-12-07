# 入力値。公式スタイルガイドに合わせ、すべてに type と description を付け、名前のアルファベット順に並べる
#   https://developer.hashicorp.com/terraform/language/style#file-names
#   https://developer.hashicorp.com/terraform/language/values/variables
# アカウント ID・関数 URL・電話番号はコード（GitHub）に書かず、実行時に渡す
# CloudShell で: export TF_VAR_account_id=$(aws sts get-caller-identity --query Account --output text)
# またはファイルで: terraform.tfvars.example をコピーして terraform.tfvars を作る（.gitignore 済み）

variable "account_id" {
  description = "AWS アカウント ID（ARN の組み立てと既存リソースの取り込み用、コードには書かない）"
  type        = string
}

variable "callback_url" {
  description = "ボタン結果の宛先（この関数の関数 URL）。関数 URL は関数ができた後に決まるため、参照ではなく値で渡す"
  type        = string
}

variable "function_name" {
  description = "本体の Lambda 名（前身プロジェクト Sherpa の名前のまま）"
  type        = string
  default     = "sherpa-rule-test"
}

variable "notify_mode" {
  description = "電話のスイッチ: off / dry_run（台本を作るだけ）/ live（実際に発信）"
  type        = string
  default     = "dry_run"

  validation {
    condition     = contains(["off", "dry_run", "live"], var.notify_mode)
    error_message = "notify_mode は off / dry_run / live のいずれかです。"
  }
}

variable "oncall_phone_number" {
  description = "担当者の電話番号（E.164 形式）"
  type        = string
  sensitive   = true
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

variable "slack_mode" {
  description = "Slack のスイッチ: off / dry_run（本文を作るだけ）/ live（実際に投稿）"
  type        = string
  default     = "live"

  validation {
    condition     = contains(["off", "dry_run", "live"], var.slack_mode)
    error_message = "slack_mode は off / dry_run / live のいずれかです。"
  }
}

variable "twilio_from_number" {
  description = "発信元の Twilio 番号（E.164 形式）"
  type        = string
  sensitive   = true
}
