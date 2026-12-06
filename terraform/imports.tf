# 이미 콘솔로 만든 리소스를 위 설계도에 연결 (새로 만들지 않음)
# terraform plan 결과가 "5 to import, 0 to add, 0 to change, 0 to destroy"면
# = 콘솔에서 만든 것과 코드가 똑같다는 증명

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
