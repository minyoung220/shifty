# Terraform 本体と provider の版の指定だけを置く
# 参考: Terraform の公式スタイルガイド「File names」— terraform.tf には required_version と required_providers を持つ terraform ブロックを 1 つ置く
#   https://developer.hashicorp.com/terraform/language/style#file-names
# 第1段階の範囲（2026-12-05）: コンソールで作った運用の仕組みをコードに移し、「コード = 実環境」を確認
# Lambda・DynamoDB・IAM は次の段階（README「既知の制限と今後」を参照）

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
