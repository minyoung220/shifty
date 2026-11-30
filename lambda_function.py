import boto3
from boto3.dynamodb.conditions import Key
from datetime import datetime, timezone
from uuid import uuid4


# 시간 문자열을 시간대가 있는 날짜·시각으로 변환
def parse_time(value):
    parsed = datetime.fromisoformat(value)

    if parsed.tzinfo is None:
        raise ValueError("시각에는 +09:00 같은 시간대가 필요합니다.")

    return parsed


# 호스트와 알람 문구가 지시에 맞는지 확인
def matches_rule(alarm, rule):
    same_host = alarm["target"] == rule["target"]
    contains_keyword = rule["keyword"] in alarm["message"]

    return same_host and contains_keyword


# 알람 발생 시각이 지시의 유효기간 안인지 확인
def is_rule_active(occurred_at, rule):
    start = parse_time(rule["valid_from"])
    end = parse_time(rule["valid_until"])

    if start >= end:
        raise ValueError("지시의 종료 시각은 시작 시각보다 뒤여야 합니다.")

    return start <= occurred_at < end


def lambda_handler(event, context):
    # 1. 입력 알람과 발생 시각 읽기
    alarm = event["alarm"]
    occurred_at = parse_time(alarm["occurred_at"])

    dynamodb = boto3.resource("dynamodb")
    rules_table = dynamodb.Table("sherpa-rules")
    history_table = dynamodb.Table("shifty-history")

    # 2. 해당 호스트의 대응 지시 조회
    response = rules_table.query(
        KeyConditionExpression=Key("target").eq(alarm["target"]),
        ConsistentRead=True
    )

    # 아직 다음 페이지 조회는 구현하지 않았으므로
    # 일부 규칙만 읽은 상태에서 판단을 완료하지 않음
    if response.get("LastEvaluatedKey"):
        raise RuntimeError(
            "규칙 조회가 끝나지 않았습니다. 다음 페이지 조회 구현이 필요합니다."
        )

    # 3. 호스트·문구·유효기간이 맞는 지시 찾기
    matched_rules = []

    for rule in response["Items"]:
        if matches_rule(alarm, rule):
            if is_rule_active(occurred_at, rule):
                matched_rules.append(rule)

    # 4. 판단 결과 정하기
    if matched_rules:
        decision = "RULE_MATCHED"
    else:
        decision = "NO_APPLICABLE_RULE"

    # 5. 처리 시각과 이번 처리 시도의 고유번호 만들기
    processed_at = datetime.now(timezone.utc).isoformat()
    attempt_id = f"{processed_at}#{uuid4()}"

    # 6. 당시 알람과 적용 지시를 포함한 기록 만들기
    history_item = {
        "event_id": alarm["event_id"],
        "attempt_id": attempt_id,
        "processed_at": processed_at,
        "actor": "shifty",
        "decision": decision,
        "alarm": alarm,
        "matched_rules": matched_rules
    }

    # 7. 기존 기록을 덮어쓰지 않는 조건으로 저장
    # 저장에 실패하면 오류가 발생하며 아래 성공 결과는 반환하지 않음
    history_table.put_item(
        Item=history_item,
        ConditionExpression=(
            "attribute_not_exists(event_id) "
            "AND attribute_not_exists(attempt_id)"
        )
    )

    # 8. 저장 성공 후 결과 반환
    return {
        "event_id": alarm["event_id"],
        "attempt_id": attempt_id,
        "decision": decision,
        "matched_rules": matched_rules,
        "history_saved": True
    }