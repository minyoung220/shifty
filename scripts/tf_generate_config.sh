#!/usr/bin/env bash
# コンソールで作った Lambda 本体・関数 URL・DynamoDB・IAM の import ブロックを作り、
# Terraform に設定の下書きを自動生成させる（plan だけ = 読み取りのみ。AWS も state も変わらない）
# 参考: Generate configuration（import ブロックから設定を生成する公式の方法）
#   https://developer.hashicorp.com/terraform/language/import/generating-configuration
#
# 使い方（CloudShell、state があるフォルダで。TF_VAR_account_id などを設定済みであること）:
#   bash tf_generate_config.sh
# 結果: ~/shifty-generated/generated.tf（アカウント ID・関数 URL・電話番号などは置き換え済み）
set -euo pipefail

: "${TF_VAR_account_id:?TF_VAR_account_id がありません。先に準備スクリプトを source してください}"
FN="${TF_VAR_function_name:-sherpa-rule-test}"
OUT_DIR="$HOME/shifty-generated"
mkdir -p "$OUT_DIR"

# リソース名に使える形にする（小文字・英数字と _ だけ）
slug() { echo "$1" | tr 'A-Z' 'a-z' | sed -E 's/[^a-z0-9]+/_/g; s/^_+//; s/_+$//; s/^([0-9])/p_\1/'; }
imp() { printf 'import {\n  to = %s\n  id = "%s"\n}\n\n' "$1" "$2"; }

role_arn=$(aws lambda get-function-configuration --function-name "$FN" --query Role --output text)
role="${role_arn##*/}"

{
  echo "# tf_generate_config.sh が作った一時ファイル"
  imp aws_lambda_function.shifty "$FN"
  imp aws_lambda_function_url.shifty "$FN"
  imp aws_dynamodb_table.history shifty-history
  imp aws_dynamodb_table.rules sherpa-rules
  imp aws_iam_role.lambda "$role"

  # ロールに直接書いた権限（インラインポリシー）
  for p in $(aws iam list-role-policies --role-name "$role" --query 'PolicyNames[]' --output text); do
    imp "aws_iam_role_policy.$(slug "$p")" "$role:$p"
  done

  # ロールに付けた権限（管理ポリシー）。自分のアカウントで作ったものはポリシー本体も取り込む
  for a in $(aws iam list-attached-role-policies --role-name "$role" --query 'AttachedPolicies[].PolicyArn' --output text); do
    s=$(slug "${a##*/}")
    imp "aws_iam_role_policy_attachment.$s" "$role/$a"
    case "$a" in
      arn:aws:iam::aws:*) ;;
      *) imp "aws_iam_policy.$s" "$a" ;;
    esac
  done

  # 関数 URL を外から呼べるようにする許可（リソースベースポリシー）
  policy=$(aws lambda get-policy --function-name "$FN" --query Policy --output text 2>/dev/null || echo '{"Statement":[]}')
  for sid in $(echo "$policy" | python3 -c 'import sys, json; print(" ".join(s["Sid"] for s in json.load(sys.stdin)["Statement"]))'); do
    imp "aws_lambda_permission.$(slug "$sid")" "$FN/$sid"
  done
} > discover_imports.tf

echo "取り込む候補: $(grep -c '^import' discover_imports.tf) 件"

# 下書きを作る。Lambda のコード（zip）の指定がないなどのエラーは想定内（あとで直す）
# plan の画面にはアカウント ID が出るので、画面には出さずファイルに残す
rm -f generated.tf
terraform plan -generate-config-out=generated.tf -no-color > "$OUT_DIR/plan.log" 2>&1 || true

if [ ! -f generated.tf ]; then
  mv discover_imports.tf "$OUT_DIR/"
  echo "下書きが作られませんでした。エラーの種類:"
  grep -E '^(Error|│ Error):' "$OUT_DIR/plan.log" | sort | uniq -c
  exit 1
fi

# 公開してはいけない値を置き換える（下書きを外に出す前に、CloudShell の中で）
for f in generated.tf discover_imports.tf; do
  sed -i "s/${TF_VAR_account_id}/\${var.account_id}/g" "$f"
  sed -i -E \
    -e 's#https://[a-z0-9]+\.lambda-url\.[a-z0-9-]+\.on\.aws/?#${var.callback_url}#g' \
    -e 's#https://hooks\.slack\.com/[^"]*#REDACTED_WEBHOOK#g' \
    -e 's/\+[0-9]{8,15}/REDACTED_PHONE/g' \
    -e 's/\b(AC|PN|CA|SK)[0-9a-f]{32}\b/REDACTED_SID/g' \
    -e 's/^([[:space:]]*"?[A-Z0-9_]*(TOKEN|WEBHOOK|SIGNING|AUTH|PASSWORD|ONCALL|PHONE|NUMBER)[A-Z0-9_]*"?[[:space:]]*=[[:space:]]*).*/\1"REDACTED"/' \
    "$f"
done

# terraform/ のフォルダから外に出す（次の plan に混ざらないように）
mv generated.tf discover_imports.tf "$OUT_DIR/"

echo "下書き: $OUT_DIR/generated.tf（$(wc -l < "$OUT_DIR/generated.tf") 行）"
echo "残っている 12 桁の数字: $(grep -cE '[0-9]{12}' "$OUT_DIR/generated.tf" || true) 件（0 なら OK）"
echo "想定内のエラー（あとで直す）:"
grep -E 'Error:' "$OUT_DIR/plan.log" | sed -E 's/[0-9]{12}/<account>/g' | sort | uniq -c || true
