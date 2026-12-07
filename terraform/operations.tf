# shifty の運用の仕組み（2026-12-04〜05 にコンソールで作ったものをそのまま移した）
# 参考: 公式スタイルガイド「File names」— コードが大きくなったら、論理的なまとまりごとにファイルを分ける
#   https://developer.hashicorp.com/terraform/language/style#file-names
# prevent_destroy: このリソースを削除する plan を Terraform が拒否する（誤った destroy を防ぐ）
#   ただしコードからリソースの定義を消した場合は防げない（公式ドキュメント）
#   https://developer.hashicorp.com/terraform/language/meta-arguments/lifecycle#prevent_destroy

# ---------- 通知先（SNS） ----------
# メールの購読は「購読の確認」のクリックが必要なのでコードでは管理しない（コンソールで確認済み）
resource "aws_sns_topic" "alerts" {
  name = "shifty-alerts"

  lifecycle {
    prevent_destroy = true
  }
}

# ---------- Lambda のエラー通知 ----------
# 5分間にエラーが1件でも出たら ALARM → SNS メール
resource "aws_cloudwatch_metric_alarm" "lambda_errors" {
  alarm_name        = "shifty-lambda-errors"
  alarm_description = "shifty Lambda (sherpa-rule-test) でエラーが1件以上発生。CloudWatch Logs を確認してください。"

  namespace   = "AWS/Lambda"
  metric_name = "Errors"
  dimensions = {
    FunctionName = aws_lambda_function.shifty.function_name
  }

  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  datapoints_to_alarm = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  # Lambda が一度も動かなければデータがない → それは正常（良好）とみなす
  treat_missing_data = "notBreaching"

  alarm_actions = [aws_sns_topic.alerts.arn]

  lifecycle {
    prevent_destroy = true
  }
}

# ---------- 失敗したアラームの保管場所（DLQ） ----------
resource "aws_sqs_queue" "alarm_dlq" {
  name = "shifty-alarm-dlq"
  # 原因を直して再処理する時間を確保するため、最大（14日）保管
  message_retention_seconds = 1209600
  # コンソールの新しい既定値は 1MB。書かないと Terraform が古い既定値 256KB に戻そうとする（2026-12-05 の plan で発見）
  max_message_size        = 1048576
  sqs_managed_sse_enabled = true

  lifecycle {
    prevent_destroy = true
  }
}

# Lambda を非同期で呼び、再試行（2回）まで失敗したら保管場所へ
resource "aws_lambda_function_event_invoke_config" "on_failure" {
  function_name          = aws_lambda_function.shifty.function_name
  maximum_retry_attempts = 2

  destination_config {
    on_failure {
      destination = aws_sqs_queue.alarm_dlq.arn
    }
  }
}

# ---------- 秘密の金庫（入れ物だけ） ----------
# 値（Twilio のトークン、Slack の Webhook）はコードや状態ファイルに残さないよう、Terraform では管理しない
resource "aws_secretsmanager_secret" "notify" {
  name = "shifty/twilio"

  lifecycle {
    prevent_destroy = true
  }
}
