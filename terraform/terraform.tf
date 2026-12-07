# Terraform 本体と provider の版の指定だけを置く
# 参考: Terraform の公式スタイルガイド「File names」— terraform.tf には required_version と required_providers を持つ terraform ブロックを 1 つ置く
#   https://developer.hashicorp.com/terraform/language/style#file-names
# 第1段階（2026-12-06）: 運用の仕組み 5 個、第2段階（2026-12-07）: Lambda・DynamoDB・IAM の 16 個を import し、
# どちらも「コード = 実環境」（plan → No changes）を確認。範囲は terraform/README.md を参照

terraform {
  # import ブロックの id に変数（var.account_id）を使うには 1.6 以上が必要
  required_version = ">= 1.6.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 5.0"
    }
  }

  # 状態ファイル（state）は今は実行した場所（CloudShell）にだけ置く
  # 次の段階: backend.tf を作り、S3 に置いて use_lockfile でロックする
  #   （公式ドキュメント: DynamoDB でのロックは非推奨 https://developer.hashicorp.com/terraform/language/backend/s3）
}
