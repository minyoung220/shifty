# shifty の本体: Lambda 関数と、ボタン結果を受け取る関数 URL
# 2026-11〜12 にコンソールで作ったものを import で取り込んだ（設定の下書きは plan -generate-config-out で自動生成し、整理した）
#   https://developer.hashicorp.com/terraform/language/import/generating-configuration
# ファイルの分け方: main.tf = 本体、dynamodb.tf = テーブル、iam.tf = 権限、operations.tf = 運用の仕組み
#   （公式スタイルガイド「File names」: コードが大きくなったら論理的なまとまりごとに分ける）
#   https://developer.hashicorp.com/terraform/language/style#file-names

resource "aws_lambda_function" "shifty" {
  function_name = var.function_name
  role          = aws_iam_role.lambda.arn
  handler       = "lambda_function.lambda_handler"
  runtime       = "python3.15"
  architectures = ["x86_64"]
  memory_size   = 512
  timeout       = 30

  # AI 要約用のライブラリ（anthropic[bedrock]）。中身は requirements.txt
  layers = ["arn:aws:lambda:${var.region}:${var.account_id}:layer:shifty-anthropic-sdk:2"]

  # コードは今のところ scripts/build_zip.py で作った zip をコンソールから上げている
  # → Terraform は設定だけを管理し、コードの中身の違いは見ない（次の段階で Terraform からのデプロイに移す）
  filename = "../build/shifty-function-latest.zip"

  environment {
    variables = {
      CALLBACK_URL        = var.callback_url
      NOTIFY_MODE         = var.notify_mode
      ONCALL_PHONE_NUMBER = var.oncall_phone_number
      SLACK_MODE          = var.slack_mode
      TWILIO_FROM_NUMBER  = var.twilio_from_number
      # 秘密の値ではなく、金庫の「名前」だけを渡す
      TWILIO_SECRET_NAME = aws_secretsmanager_secret.notify.name
    }
  }

  lifecycle {
    prevent_destroy = true
    ignore_changes  = [filename, source_code_hash]
  }
}

# Twilio・Slack のボタン結果を受け取る入口。認証は「なし」にし、コードの中で署名を確認する
resource "aws_lambda_function_url" "shifty" {
  function_name      = aws_lambda_function.shifty.function_name
  authorization_type = "NONE"
}

# 関数 URL を誰でも呼べるようにする許可（関数 URL の認証が NONE のときに必要な 2 つ）
resource "aws_lambda_permission" "function_url_public" {
  statement_id           = "FunctionURLAllowPublicAccess"
  action                 = "lambda:InvokeFunctionUrl"
  function_name          = aws_lambda_function.shifty.function_name
  principal              = "*"
  function_url_auth_type = "NONE"
}

resource "aws_lambda_permission" "function_url_invoke" {
  statement_id             = "FunctionURLAllowInvokeAction"
  action                   = "lambda:InvokeFunction"
  function_name            = aws_lambda_function.shifty.function_name
  principal                = "*"
  invoked_via_function_url = true
}
