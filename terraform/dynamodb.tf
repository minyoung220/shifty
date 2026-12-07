# DynamoDB のテーブル 2 つ（コンソールで作ったものを import で取り込んだ）
# 中のデータは Terraform では扱わない。誤って削除しないよう prevent_destroy を付ける
#   https://developer.hashicorp.com/terraform/language/meta-arguments/lifecycle#prevent_destroy

# 判断の履歴（1 回のアラーム = event_id、1 回の判断 = attempt_id）
resource "aws_dynamodb_table" "history" {
  name         = "shifty-history"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "event_id"
  range_key    = "attempt_id"

  attribute {
    name = "event_id"
    type = "S"
  }
  attribute {
    name = "attempt_id"
    type = "S"
  }
  attribute {
    name = "search_key"
    type = "S"
  }
  attribute {
    name = "processed_at"
    type = "S"
  }

  # 似た過去のアラームを Scan なしで探すための索引（同じ search_key を新しい順に）
  global_secondary_index {
    name               = "search_key-index"
    projection_type    = "ALL"
    non_key_attributes = []
    read_capacity      = 0
    write_capacity     = 0

    key_schema {
      attribute_name = "search_key"
      key_type       = "HASH"
    }
    key_schema {
      attribute_name = "processed_at"
      key_type       = "RANGE"
    }
  }

  # 35 日以内の任意の時点に復旧できる（PITR）
  point_in_time_recovery {
    enabled                 = true
    recovery_period_in_days = 35
  }

  tags = {
    project = "shifty"
  }

  lifecycle {
    prevent_destroy = true
  }
}

# アラームごとの対応指示（前身プロジェクト Sherpa の名前のまま）
resource "aws_dynamodb_table" "rules" {
  name         = "sherpa-rules"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "target"
  range_key    = "rule_id"

  attribute {
    name = "target"
    type = "S"
  }
  attribute {
    name = "rule_id"
    type = "S"
  }

  point_in_time_recovery {
    enabled                 = true
    recovery_period_in_days = 35
  }

  lifecycle {
    prevent_destroy = true
  }
}
