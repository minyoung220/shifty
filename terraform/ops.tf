# shifty 운영 장치 (2026-12-04~05 콘솔에서 만든 것을 그대로 옮김)
# prevent_destroy: 실수로 terraform destroy 해도 지워지지 않게 막음

# ---------- 알림 받을 곳 (SNS) ----------
# 메일 구독은 "구독 확인" 클릭이 필요해서 코드로 관리하지 않음 (콘솔에서 확인 완료)
resource "aws_sns_topic" "alerts" {
  name = "shifty-alerts"

  lifecycle {
    prevent_destroy = true
  }
}

# ---------- 람다 오류 알람 ----------
# 5분 동안 오류가 1건이라도 나면 ALARM → SNS 메일
resource "aws_cloudwatch_metric_alarm" "lambda_errors" {
  alarm_name        = "shifty-lambda-errors"
  alarm_description = "shifty Lambda (sherpa-rule-test) でエラーが1件以上発生。CloudWatch Logs を確認してください。"

  namespace   = "AWS/Lambda"
  metric_name = "Errors"
  dimensions = {
    FunctionName = var.function_name
  }

  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  datapoints_to_alarm = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  # 람다가 한 번도 안 돌면 데이터가 없음 → 그건 정상(良好)으로 봄
  treat_missing_data = "notBreaching"

  alarm_actions = [aws_sns_topic.alerts.arn]

  lifecycle {
    prevent_destroy = true
  }
}

# ---------- 실패한 알람 보관함 (DLQ) ----------
resource "aws_sqs_queue" "alarm_dlq" {
  name = "shifty-alarm-dlq"
  # 원인을 고치고 다시 처리할 시간을 벌기 위해 최대치(14일) 보관
  message_retention_seconds = 1209600
  # 콘솔 새 기본값 1MB. 안 적으면 Terraform이 옛 기본값 256KB로 바꾸려 함 (2026-12-05 plan에서 발견)
  max_message_size        = 1048576
  sqs_managed_sse_enabled = true

  lifecycle {
    prevent_destroy = true
  }
}

# 람다를 비동기로 불렀다가 재시도(2번)까지 실패하면 보관함으로
resource "aws_lambda_function_event_invoke_config" "on_failure" {
  function_name          = var.function_name
  maximum_retry_attempts = 2

  destination_config {
    on_failure {
      destination = aws_sqs_queue.alarm_dlq.arn
    }
  }
}

# ---------- 비밀 금고 (껍데기만) ----------
# 값(Twilio 토큰, Slack 웹훅)은 코드·상태 파일에 남기지 않으려고 Terraform으로 관리하지 않음
resource "aws_secretsmanager_secret" "notify" {
  name = "shifty/twilio"

  lifecycle {
    prevent_destroy = true
  }
}
