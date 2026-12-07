# 他の設定や運用で使う値を表示する（terraform output で確認できる）
# 公式スタイルガイドに合わせ、すべてに description を付け、名前のアルファベット順に並べる
#   https://developer.hashicorp.com/terraform/language/style#file-names
#   https://developer.hashicorp.com/terraform/language/values/outputs
# 実際の値には アカウント ID が入るので、表示結果は公開しない

output "alarm_dlq_url" {
  description = "処理に失敗したアラームがたまる SQS キューの URL（中身の確認・再処理に使う）"
  value       = aws_sqs_queue.alarm_dlq.url
}

output "alerts_topic_arn" {
  description = "エラー通知メールを送る SNS トピックの ARN"
  value       = aws_sns_topic.alerts.arn
}

output "lambda_errors_alarm_name" {
  description = "Lambda のエラーを見張る CloudWatch アラームの名前"
  value       = aws_cloudwatch_metric_alarm.lambda_errors.alarm_name
}

output "notify_secret_name" {
  description = "Twilio・Slack の秘密を入れる Secrets Manager の名前（値は Terraform では扱わない）"
  value       = aws_secretsmanager_secret.notify.name
}
