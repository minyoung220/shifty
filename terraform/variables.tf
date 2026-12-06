# 계정 ID와 비밀 ARN은 코드(GitHub)에 적지 않고 실행할 때 넣음
# CloudShell에서: export TF_VAR_account_id=$(aws sts get-caller-identity --query Account --output text)

variable "region" {
  description = "리전 (도쿄)"
  type        = string
  default     = "ap-northeast-1"
}

variable "account_id" {
  description = "AWS 계정 ID (기존 리소스 연결용, 코드에 적지 않음)"
  type        = string
}

variable "secret_arn" {
  description = "금고 shifty/twilio의 ARN (끝에 임의 문자 6개가 붙어 있어 이름만으로는 못 찾음)"
  type        = string
}

variable "function_name" {
  description = "본체 람다 이름 (셰르파 시절 이름 그대로)"
  type        = string
  default     = "sherpa-rule-test"
}
