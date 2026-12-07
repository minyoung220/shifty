# terraform/ — 運用の仕組みのコード

コンソールで作った運用の仕組み 5 つを、作り直さずに `import` でコード管理に入れたものです。
ファイルの分け方は [Terraform 公式スタイルガイドの「File names」](https://developer.hashicorp.com/terraform/language/style#file-names) に合わせています。

## 管理しているもの

| リソース | 名前 | 役割 |
|---|---|---|
| `aws_sns_topic.alerts` | `shifty-alerts` | エラー通知メールの送り先 |
| `aws_cloudwatch_metric_alarm.lambda_errors` | `shifty-lambda-errors` | Lambda のエラーが 5 分間に 1 件以上で ALARM |
| `aws_sqs_queue.alarm_dlq` | `shifty-alarm-dlq` | 再試行しても失敗したアラームを 14 日間保管（DLQ） |
| `aws_lambda_function_event_invoke_config.on_failure` | （Lambda の非同期設定） | 再試行 2 回、それでも失敗したら DLQ へ |
| `aws_secretsmanager_secret.notify` | `shifty/twilio` | 秘密の入れ物だけ。値は Terraform で扱わない（state に残さないため） |

まだ管理していないもの: Lambda 本体・DynamoDB・IAM・関数 URL（下の「次の段階」）。

## ファイル

| ファイル | 中身 |
|---|---|
| `terraform.tf` | Terraform と AWS provider の版 |
| `providers.tf` | AWS provider の設定（リージョン） |
| `main.tf` | リソースの定義（上の表の 5 つ） |
| `imports.tf` | 既存リソースを `main.tf` の定義につなげる [`import` ブロック](https://developer.hashicorp.com/terraform/language/import) |
| `variables.tf` | 入力値 |
| `outputs.tf` | 出力値 |
| `terraform.tfvars.example` | 入力値の書き方の見本（本物の `terraform.tfvars` は `.gitignore` 済み） |

## 入力値

| 名前 | 必須 | 既定値 | 説明 |
|---|---|---|---|
| `account_id` | ○ | — | AWS アカウント ID。コードには書かない |
| `function_name` | | `sherpa-rule-test` | 本体の Lambda 名（前身プロジェクトの名前のまま） |
| `region` | | `ap-northeast-1` | リージョン（東京） |
| `secret_arn` | ○ | — | 秘密 `shifty/twilio` の ARN（末尾にランダムな 6 文字が付く） |

## 出力値

| 名前 | 説明 |
|---|---|
| `alarm_dlq_url` | DLQ の URL（中身の確認・再処理に使う） |
| `alerts_topic_arn` | SNS トピックの ARN |
| `lambda_errors_alarm_name` | CloudWatch アラームの名前 |
| `notify_secret_name` | Secrets Manager の名前 |

出力値にはアカウント ID が入るので、表示結果は公開しません。

## 使い方（CloudShell）

```bash
export TF_VAR_account_id=$(aws sts get-caller-identity --query Account --output text)
export TF_VAR_secret_arn=$(aws secretsmanager describe-secret --secret-id shifty/twilio --query ARN --output text)
terraform init
terraform plan    # 追加・変更・削除が 0 件であることを確認してから apply
```

## 安全のための決まり

- 削除・再作成が出る `plan` は `apply` しない。
- SNS・アラーム・SQS・秘密には [`prevent_destroy`](https://developer.hashicorp.com/terraform/language/meta-arguments/lifecycle#prevent_destroy) を付けている（削除する plan を Terraform が拒否する。ただしコードから定義を消した場合は防げない）。
- 公開しないもの（[公式スタイルガイド「.gitignore」](https://developer.hashicorp.com/terraform/language/style#gitignore)）: state、`.terraform/`、`*.tfvars`、保存した plan。

## 次の段階

1. Lambda 本体・DynamoDB・IAM・関数 URL も `import` で取り込む。
2. `backend.tf` を作り、state を S3 に置いて `use_lockfile = true` でロックする（[S3 backend](https://developer.hashicorp.com/terraform/language/backend/s3)。DynamoDB を使うロックは非推奨）。
3. [依存関係のロックファイル `.terraform.lock.hcl`](https://developer.hashicorp.com/terraform/language/files/dependency-lock) を CloudShell からコミットし、provider の版を固定する。
4. 取り込みが終わったら、共通タグ（`default_tags`）を付ける。

環境が 1 つ（個人のポートフォリオ）なので、dev / prod の分割やモジュール化はしていません。
