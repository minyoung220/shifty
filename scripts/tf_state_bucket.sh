#!/usr/bin/env bash
# Terraform の state（台帳）を置く S3 バケットを作る（何度実行しても同じ結果になる）
#   - バージョニング: 公式ドキュメントが強く推奨（誤削除や人のミスから state を戻せる）
#     https://developer.hashicorp.com/terraform/language/backend/s3
#   - パブリックアクセスはすべてブロック、保存時は暗号化（SSE-S3）
# バケット名にアカウント ID が入るので、画面には出さない
# 使い方（CloudShell、TF_VAR_account_id を設定済みであること）: bash tf_state_bucket.sh
set -euo pipefail

: "${TF_VAR_account_id:?TF_VAR_account_id がありません。先に準備スクリプトを source してください}"
REGION="${TF_VAR_region:-ap-northeast-1}"
BUCKET="shifty-tfstate-${TF_VAR_account_id}"

if aws s3api head-bucket --bucket "$BUCKET" >/dev/null 2>&1; then
  echo "バケット: すでにあります"
else
  aws s3api create-bucket --bucket "$BUCKET" --region "$REGION" \
    --create-bucket-configuration LocationConstraint="$REGION" >/dev/null
  echo "バケット: 作成しました"
fi

aws s3api put-public-access-block --bucket "$BUCKET" --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
aws s3api put-bucket-versioning --bucket "$BUCKET" --versioning-configuration Status=Enabled
aws s3api put-bucket-encryption --bucket "$BUCKET" --server-side-encryption-configuration \
  '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'

echo "バージョニング: $(aws s3api get-bucket-versioning --bucket "$BUCKET" --query Status --output text)"
echo "パブリックアクセスのブロック: $(aws s3api get-public-access-block --bucket "$BUCKET" \
  --query 'PublicAccessBlockConfiguration.[BlockPublicAcls,IgnorePublicAcls,BlockPublicPolicy,RestrictPublicBuckets]' --output text)"
echo "暗号化: $(aws s3api get-bucket-encryption --bucket "$BUCKET" \
  --query 'ServerSideEncryptionConfiguration.Rules[0].ApplyServerSideEncryptionByDefault.SSEAlgorithm' --output text)"
