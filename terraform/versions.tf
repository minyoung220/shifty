# Terraform と AWS の接続設定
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
  # 次の段階: S3 ＋ ロックに移し、複数人で使っても安全にする
}

provider "aws" {
  region = var.region

  # 共通タグ（default_tags）はあえて入れない: 入れると既存リソース5つすべてに「タグ追加」の変更が出て、
  # 「コンソール = コード」の確認がわかりにくくなる → 取り込みが終わった後、次の段階で追加
}
