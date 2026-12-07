# provider の設定だけを置く
# 参考: 公式スタイルガイド「File names」— providers.tf にはすべての provider ブロックと設定を置く
#   https://developer.hashicorp.com/terraform/language/style#file-names

provider "aws" {
  region = var.region

  # 共通タグ（default_tags）はあえて入れない: 入れると既存リソース5つすべてに「タグ追加」の変更が出て、
  # 「コンソール = コード」の確認がわかりにくくなる → 取り込みが終わった後、次の段階で追加
}
