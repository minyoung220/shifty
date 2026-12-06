# Terraform과 AWS 연결 설정
# 1단계 범위(2026-12-05): 콘솔로 만든 운영 장치를 코드로 옮겨 "코드 = 실제"를 확인
# 람다·DynamoDB·IAM은 다음 단계 (README '다음 단계' 참고)

terraform {
  # import 블록 id에 변수(var.account_id)를 쓰려면 1.6 이상 필요
  required_version = ">= 1.6.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 5.0"
    }
  }

  # 상태 파일(state)은 지금은 실행한 곳(CloudShell)에만 둠
  # 다음 단계: S3 + 잠금으로 옮겨 여러 사람이 써도 안전하게
}

provider "aws" {
  region = var.region

  # 공통 태그(default_tags)는 일부러 안 넣음: 넣으면 기존 리소스 5개 모두 '태그 추가' 변경이 생겨
  # "콘솔 = 코드(변경 0)" 확인이 흐려짐 → 연결이 끝난 뒤 다음 단계에서 추가
}
