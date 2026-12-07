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

# ---------- 第2段階（2026-12-07）: 本体・テーブル・権限 ----------
# 設定の下書きは scripts/tf_generate_config.sh（plan -generate-config-out）で自動生成し、整理した

import {
  to = aws_lambda_function.shifty
  id = var.function_name
}

import {
  to = aws_lambda_function_url.shifty
  id = var.function_name
}

import {
  to = aws_lambda_permission.function_url_public
  id = "${var.function_name}/FunctionURLAllowPublicAccess"
}

import {
  to = aws_lambda_permission.function_url_invoke
  id = "${var.function_name}/FunctionURLAllowInvokeAction"
}

import {
  to = aws_dynamodb_table.history
  id = "shifty-history"
}

import {
  to = aws_dynamodb_table.rules
  id = "sherpa-rules"
}

import {
  to = aws_iam_role.lambda
  id = "sherpa-rule-test-role-rqixq3ru"
}

import {
  to = aws_iam_role_policy.history
  id = "sherpa-rule-test-role-rqixq3ru:shifty-history"
}

import {
  to = aws_iam_role_policy.rules
  id = "sherpa-rule-test-role-rqixq3ru:sherpa-rules-query"
}

import {
  to = aws_iam_role_policy.bedrock
  id = "sherpa-rule-test-role-rqixq3ru:shifty-bedrock-summary"
}

import {
  to = aws_iam_role_policy.secrets
  id = "sherpa-rule-test-role-rqixq3ru:shifty-secrets-read"
}

import {
  to = aws_iam_role_policy.resend
  id = "sherpa-rule-test-role-rqixq3ru:shifty-resend-slack-notice"
}

import {
  to = aws_iam_policy.basic_execution
  id = "arn:aws:iam::${var.account_id}:policy/service-role/AWSLambdaBasicExecutionRole-b3ee20e4-4272-48a9-8290-57b7bbaedefe"
}

import {
  to = aws_iam_role_policy_attachment.basic_execution
  id = "sherpa-rule-test-role-rqixq3ru/arn:aws:iam::${var.account_id}:policy/service-role/AWSLambdaBasicExecutionRole-b3ee20e4-4272-48a9-8290-57b7bbaedefe"
}

import {
  to = aws_iam_policy.dlq_destination
  id = "arn:aws:iam::${var.account_id}:policy/service-role/AWSLambdaSQSQueueDestinationExecutionRole-6de29614-bfa5-465b-8ae7-79abe269a09b"
}

import {
  to = aws_iam_role_policy_attachment.dlq_destination
  id = "sherpa-rule-test-role-rqixq3ru/arn:aws:iam::${var.account_id}:policy/service-role/AWSLambdaSQSQueueDestinationExecutionRole-6de29614-bfa5-465b-8ae7-79abe269a09b"
}
