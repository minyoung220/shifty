# Lambda の実行ロールと権限（コンソールで作ったものを import で取り込んだ）
# 必要な操作・必要な相手だけを許可する（最小権限）。対象はリソースの参照で書き、名前の打ち間違いを防ぐ
# インラインポリシーは aws_iam_role_policy で 1 つずつ管理する（ロールの inline_policy と混ぜない）
#   https://registry.terraform.io/providers/hashicorp/aws/latest/docs/resources/iam_role_policy

resource "aws_iam_role" "lambda" {
  name = "sherpa-rule-test-role-rqixq3ru"
  path = "/service-role/"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

# ---------- 自分で書いた権限（インラインポリシー） ----------

# 履歴: 保存（トランザクションの中の Put も PutItem の権限で動く）と、索引を使った検索
resource "aws_iam_role_policy" "history" {
  name = "shifty-history"
  role = aws_iam_role.lambda.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "WriteShiftyHistory"
      Action   = "dynamodb:PutItem"
      Effect   = "Allow"
      Resource = aws_dynamodb_table.history.arn
      }, {
      Sid      = "ReadShiftyHistory"
      Action   = "dynamodb:Query"
      Effect   = "Allow"
      Resource = [aws_dynamodb_table.history.arn, "${aws_dynamodb_table.history.arn}/index/search_key-index"]
    }]
  })
}

# 指示: 読むだけ
resource "aws_iam_role_policy" "rules" {
  name = "sherpa-rules-query"
  role = aws_iam_role.lambda.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action   = "dynamodb:Query"
      Effect   = "Allow"
      Resource = aws_dynamodb_table.rules.arn
    }]
  })
}

# AI 要約: 日本国内の推論プロファイル経由で Haiku 4.5 だけを呼べる
resource "aws_iam_role_policy" "bedrock" {
  name = "shifty-bedrock-summary"
  role = aws_iam_role.lambda.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid    = "InvokeHaikuViaJpProfile"
      Action = "bedrock:InvokeModel"
      Effect = "Allow"
      Resource = [
        "arn:aws:bedrock:${var.region}:${var.account_id}:inference-profile/jp.anthropic.claude-haiku-4-5-20251001-v1:0",
        "arn:aws:bedrock:ap-northeast-1::foundation-model/anthropic.claude-haiku-4-5-20251001-v1:0",
        "arn:aws:bedrock:ap-northeast-3::foundation-model/anthropic.claude-haiku-4-5-20251001-v1:0",
      ]
    }]
  })
}

# 秘密: この金庫 1 つだけを読める
resource "aws_iam_role_policy" "secrets" {
  name = "shifty-secrets-read"
  role = aws_iam_role.lambda.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "ReadShiftyTwilioSecret"
      Action   = "secretsmanager:GetSecretValue"
      Effect   = "Allow"
      Resource = aws_secretsmanager_secret.notify.arn
    }]
  })
}

# Slack の再送: この関数自身だけを非同期で呼べる
resource "aws_iam_role_policy" "resend" {
  name = "shifty-resend-slack-notice"
  role = aws_iam_role.lambda.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "ResendSlackNotice"
      Action   = "lambda:InvokeFunction"
      Effect   = "Allow"
      Resource = aws_lambda_function.shifty.arn
    }]
  })
}

# ---------- コンソールが自動で作った権限（管理ポリシー） ----------

# ログの書き込み（CloudWatch Logs）
resource "aws_iam_policy" "basic_execution" {
  name = "AWSLambdaBasicExecutionRole-b3ee20e4-4272-48a9-8290-57b7bbaedefe"
  path = "/service-role/"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action   = "logs:CreateLogGroup"
      Effect   = "Allow"
      Resource = "arn:aws:logs:${var.region}:${var.account_id}:*"
      }, {
      Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
      Effect   = "Allow"
      Resource = ["arn:aws:logs:${var.region}:${var.account_id}:log-group:/aws/lambda/${var.function_name}:*"]
    }]
  })
}

resource "aws_iam_role_policy_attachment" "basic_execution" {
  role       = aws_iam_role.lambda.name
  policy_arn = aws_iam_policy.basic_execution.arn
}

# 失敗したアラームを DLQ（SQS）に送る
resource "aws_iam_policy" "dlq_destination" {
  name = "AWSLambdaSQSQueueDestinationExecutionRole-6de29614-bfa5-465b-8ae7-79abe269a09b"
  path = "/service-role/"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "AWSLambdaSQSQueueDestinationExecutionRole"
      Action   = "sqs:SendMessage"
      Effect   = "Allow"
      Resource = aws_sqs_queue.alarm_dlq.arn
    }]
  })
}

resource "aws_iam_role_policy_attachment" "dlq_destination" {
  role       = aws_iam_role.lambda.name
  policy_arn = aws_iam_policy.dlq_destination.arn
}
