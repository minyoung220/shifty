# terraform/ — shifty のインフラのコード

コンソールで作った AWS リソース 21 個を、作り直さずに `import` でコード管理に入れたものです。
ファイルの分け方は [Terraform 公式スタイルガイドの「File names」](https://developer.hashicorp.com/terraform/language/style#file-names) に合わせています。

| 段階 | 日付 | 取り込んだもの | 結果 |
|---|---|---|---|
| 第 1 段階 | 2026-12-06 | 運用の仕組み 5 個 | `plan` → No changes |
| 第 2 段階 | 2026-12-07 | Lambda 本体・関数 URL・DynamoDB・IAM の 16 個 | `plan` → No changes |
| 第 3 段階 | 2026-12-07 | state を CloudShell のローカルから S3 へ移動（`init -migrate-state`） | `plan` → No changes |

第 2 段階の設定の下書きは、[import ブロックから設定を生成する公式の方法](https://developer.hashicorp.com/terraform/language/import/generating-configuration)（`plan -generate-config-out`）で自動生成し、読み取り専用の値や空の値を除いて整理しました（[scripts/tf_generate_config.sh](../scripts/tf_generate_config.sh)）。

## 管理しているもの

| ファイル | リソース | 役割 |
|---|---|---|
| `main.tf` | `aws_lambda_function.shifty` | 本体（設定のみ。コードの zip は下の「まだ管理していないもの」） |
| | `aws_lambda_function_url.shifty` | 電話・Slack のボタン結果の受け取り口（認証なし。コードの中で署名を確認） |
| | `aws_lambda_permission.function_url_public` / `function_url_invoke` | 関数 URL を外から呼べるようにする許可 |
| `dynamodb.tf` | `aws_dynamodb_table.history` | 判断の履歴（索引 `search_key-index`、PITR 35 日） |
| | `aws_dynamodb_table.rules` | アラームごとの対応指示（PITR 35 日） |
| `iam.tf` | `aws_iam_role.lambda` | Lambda の実行ロール |
| | `aws_iam_role_policy.*`（5 個） | 履歴の保存・検索、指示の読み取り、Bedrock、秘密の読み取り、自分自身の非同期呼び出し（Slack の再送） |
| | `aws_iam_policy.*` と付け先（各 2 個） | コンソールが作ったログ書き込みと DLQ 送信の権限 |
| `operations.tf` | `aws_sns_topic.alerts` | エラー通知メールの送り先 |
| | `aws_cloudwatch_metric_alarm.lambda_errors` | Lambda のエラーが 5 分間に 1 件以上で ALARM |
| | `aws_sqs_queue.alarm_dlq` | 再試行しても失敗したアラームを 14 日間保管（DLQ） |
| | `aws_lambda_function_event_invoke_config.on_failure` | 再試行 2 回、それでも失敗したら DLQ へ |
| | `aws_secretsmanager_secret.notify` | 秘密の入れ物だけ。値は Terraform で扱わない（state に残さないため） |

権限の対象は `aws_dynamodb_table.history.arn` のようにリソースの参照で書いています（名前の打ち間違いを防ぐ）。

## まだ管理していないもの

- Lambda のコード: `scripts/build_zip.py` で zip を作り、コンソールから上げる（`ignore_changes` でコードの違いは見ない）
- Lambda レイヤー（AI 要約用ライブラリ）、CloudWatch Logs のロググループ
- SNS のメール購読（「購読の確認」のクリックが必要なため）

## その他のファイル

| ファイル | 中身 |
|---|---|
| `terraform.tf` | Terraform と AWS provider の版 |
| `backend.tf` | state の保管場所（S3 ＋ ロックファイル）。バケット名は `init` のときに渡す |
| `.terraform.lock.hcl` | provider の版とハッシュの固定（[依存関係のロックファイル](https://developer.hashicorp.com/terraform/language/files/dependency-lock)、コミットする） |
| `providers.tf` | AWS provider の設定（リージョン） |
| `imports.tf` | 既存リソースを定義につなげる [`import` ブロック](https://developer.hashicorp.com/terraform/language/import) |
| `variables.tf` | 入力値 |
| `outputs.tf` | 出力値 |
| `terraform.tfvars.example` | 入力値の書き方の見本（本物の `terraform.tfvars` は `.gitignore` 済み） |

## 入力値

| 名前 | 必須 | 既定値 | 説明 |
|---|---|---|---|
| `account_id` | ○ | — | AWS アカウント ID。コードには書かない |
| `callback_url` | ○ | — | ボタン結果の宛先（この関数の関数 URL）。関数 URL は関数の後にできるため参照にできず、値で渡す |
| `function_name` | | `sherpa-rule-test` | 本体の Lambda 名（前身プロジェクトの名前のまま） |
| `notify_mode` | | `dry_run` | 電話のスイッチ（`off` / `dry_run` / `live`、それ以外はエラー） |
| `oncall_phone_number` | ○ | — | 担当者の電話番号（`sensitive`） |
| `region` | | `ap-northeast-1` | リージョン（東京） |
| `secret_arn` | ○ | — | 秘密 `shifty/twilio` の ARN（import 用） |
| `slack_mode` | | `live` | Slack のスイッチ（`off` / `dry_run` / `live`） |
| `twilio_from_number` | ○ | — | 発信元の Twilio 番号（`sensitive`） |

## 出力値

| 名前 | 説明 |
|---|---|
| `alarm_dlq_url` | DLQ の URL（中身の確認・再処理に使う） |
| `alerts_topic_arn` | SNS トピックの ARN |
| `lambda_errors_alarm_name` | CloudWatch アラームの名前 |
| `notify_secret_name` | Secrets Manager の名前 |

出力値にはアカウント ID が入るので、表示結果は公開しません。

## 使い方（CloudShell）

公開しない値は、今の Lambda の設定や AWS から読み取って環境変数で渡します（画面には出さない）。

```bash
FN=sherpa-rule-test
env_of() { aws lambda get-function-configuration --function-name $FN --query "Environment.Variables.$1" --output text; }
export TF_VAR_account_id=$(aws sts get-caller-identity --query Account --output text)
export TF_VAR_secret_arn=$(aws secretsmanager describe-secret --secret-id shifty/twilio --query ARN --output text)
export TF_VAR_callback_url=$(env_of CALLBACK_URL)
export TF_VAR_oncall_phone_number=$(env_of ONCALL_PHONE_NUMBER)
export TF_VAR_twilio_from_number=$(env_of TWILIO_FROM_NUMBER)
export TF_STATE_BUCKET=shifty-tfstate-$TF_VAR_account_id
terraform init -backend-config="bucket=$TF_STATE_BUCKET"
terraform plan    # 追加・削除が 0 件であることを確認してから apply
```

## 安全のための決まり

- 削除・再作成が出る `plan` は `apply` しない。変更が出たら、実際の値を CLI で別に確かめてから判断する。
- テーブル・Lambda・SNS・アラーム・SQS・秘密には [`prevent_destroy`](https://developer.hashicorp.com/terraform/language/meta-arguments/lifecycle#prevent_destroy) を付けている（削除する plan を Terraform が拒否する。ただしコードから定義を消した場合は防げない）。
- 公開しないもの（[公式スタイルガイド「.gitignore」](https://developer.hashicorp.com/terraform/language/style#gitignore)）: state、`.terraform/`、`*.tfvars`、保存した plan。plan の画面にもアカウント ID が出るので、共有するときは隠す。

## state（台帳）

- S3 バケット `shifty-tfstate-<アカウント ID>` の `shifty/terraform.tfstate`。バケットは [scripts/tf_state_bucket.sh](../scripts/tf_state_bucket.sh) で作る（state を置く場所なので、この Terraform の管理外）。
- バージョニング有効（[S3 backend の公式ドキュメント](https://developer.hashicorp.com/terraform/language/backend/s3)が強く推奨。誤削除や人のミスから戻せる）、パブリックアクセスはすべてブロック、SSE-S3 で暗号化。
- ロックは `use_lockfile = true`（実行中は `shifty/terraform.tfstate.tflock` ができ、同時の実行を防ぐ）。DynamoDB を使うロックは公式に非推奨。
- バケット名にはアカウント ID が入るので、backend ブロックには書かず `-backend-config` で渡す（[partial configuration](https://developer.hashicorp.com/terraform/language/backend#partial-configuration)。backend ブロックでは変数を使えない）。
- 片付けるとき: バージョニングのため、バケットを消す前に古い版もすべて削除する必要がある。

## 次の段階

1. Lambda のコードのデプロイも Terraform で行う（zip のハッシュで変更を検知）。
2. GitHub Actions から OIDC（長期のアクセスキーなし）で `plan` を自動実行し、プルリクエストで差分を見る。
3. 共通タグ（`default_tags`）を付ける。

環境が 1 つ（個人のポートフォリオ）なので、dev / prod の分割やモジュール化はしていません。
