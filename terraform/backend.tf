# state（Terraform の台帳）の保管場所: S3。ロックは S3 のロックファイル（use_lockfile）で行う
# 参考: 公式スタイルガイド「File names」— backend.tf には backend の設定を置く
#   https://developer.hashicorp.com/terraform/language/style#file-names
# 参考: S3 backend（DynamoDB を使うロックは非推奨。ロックファイルは <key>.tflock）
#   https://developer.hashicorp.com/terraform/language/backend/s3
# バケット名にはアカウント ID が入るのでコードに書かず、init のときに渡す（partial configuration）
#   terraform init -backend-config="bucket=$TF_STATE_BUCKET"
#   https://developer.hashicorp.com/terraform/language/backend#partial-configuration
# バケットは scripts/tf_state_bucket.sh で作る（state を置く場所なので、この Terraform の管理外）

terraform {
  backend "s3" {
    key          = "shifty/terraform.tfstate"
    region       = "ap-northeast-1"
    encrypt      = true
    use_lockfile = true
  }
}
