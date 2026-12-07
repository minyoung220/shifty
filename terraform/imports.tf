# コンソールで作った既存リソースを main.tf の定義につなげる（新しくは作らない）
# 参考: import ブロック https://developer.hashicorp.com/terraform/language/import
# 2026-12-06: plan「5 to import, 0 to add, 2 to change, 0 to destroy」を確認して apply
# （2つの変更は実際の動作が変わらないことを CLI で確認済み）→ その後の plan は No changes

import {
  to = aws_sns_topic.alerts
  id = "arn:aws:sns:${var.region}:${var.account_id}:shifty-alerts"
}

import {
  to = aws_cloudwatch_metric_alarm.lambda_errors
  id = "shifty-lambda-errors"
}

import {
  to = aws_sqs_queue.alarm_dlq
  id = "https://sqs.${var.region}.amazonaws.com/${var.account_id}/shifty-alarm-dlq"
}

import {
  to = aws_lambda_function_event_invoke_config.on_failure
  id = var.function_name
}

import {
  to = aws_secretsmanager_secret.notify
  id = var.secret_arn
}
