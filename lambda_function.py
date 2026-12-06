import base64
import json
import os
import re
import time
import urllib.parse
import boto3
import ai_summary
import phone
import slack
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


# 알람 내용 식별자: "job testjob231", "JOB: ABC_01", "ジョブ xyz-9" 같은 표기
# job/ジョブ 뒤에 공백이나 콜론이 오고, 영문·숫자·_·- 3글자 이상
ALARM_ID_PATTERN = re.compile(
    r"(?:\bjob|ジョブ)(?:\s*[:：]\s*|\s+)([A-Za-z0-9_\-]{3,})",
    re.IGNORECASE
)
# 문구에서 지울 것: 9:00, 12:21:05 같은 시각
TIME_PATTERN = re.compile(r"\d{1,2}:\d{2}(?::\d{2})?")
# 문구에서 숫자만 바꿀 것: 91%, 93.5 % → N%
PERCENT_PATTERN = re.compile(r"\d+(?:\.\d+)?\s*%")
# 검색 열쇠로 쓸 문구의 최대 길이 (DynamoDB 키 크기 제한 대비)
MAX_KEY_MESSAGE_LENGTH = 300


# 비슷한 알람끼리 같은 값이 나오도록 검색 열쇠를 만듦
# ② 알람 내용에 식별자가 있으면  → id:식별자
# ④ 없으면 (예비)                → msg:호스트|시각·퍼센트를 정리한 문구
def make_search_key(alarm):
    message = alarm["message"]

    found = ALARM_ID_PATTERN.search(message)
    if found:
        return "id:" + found.group(1).lower()

    cleaned = TIME_PATTERN.sub("", message)
    cleaned = PERCENT_PATTERN.sub("N%", cleaned)
    cleaned = " ".join(cleaned.split())   # 여러 공백을 하나로
    cleaned = cleaned.strip(" ·-|")       # 시각을 지우고 남은 구분 기호 정리
    cleaned = cleaned[:MAX_KEY_MESSAGE_LENGTH]

    return f"msg:{alarm['target']}|{cleaned}"


# 알람을 판단하고 처리 이력을 새로 저장 (기존 기능 + 검색 열쇠 저장)
def decide_and_save(event):
    # 1. 입력 알람과 발생 시각 읽기
    alarm = event["alarm"]
    occurred_at = parse_time(alarm["occurred_at"])
    # 전화 설정이 잘못됐으면 저장하기 전에 멈춤
    notify = read_notify_settings()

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
        "matched_rules": matched_rules,
        "search_key": make_search_key(alarm)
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

    # 8. 저장 성공 후 결과 만들기
    result = {
        "event_id": alarm["event_id"],
        "attempt_id": attempt_id,
        "decision": decision,
        "matched_rules": matched_rules,
        "search_key": history_item["search_key"],
        "history_saved": True
    }

    # 9. 필요하면 AI 요약 → 담당자 전화 (판단 기록은 이미 저장됨)
    if notify["mode"] != "off" and phone.should_call(decision, matched_rules):
        result["call"] = request_call(history_item, notify, history_table)

    return result


# ---------- 담당자 전화 ----------

# NOTIFY_MODE: off(기본, 전화 안 함) / dry_run(통화 내용만 만듦) / live(실제 발신)
NOTIFY_MODES = ("off", "dry_run", "live")


def read_notify_settings():
    mode = os.environ.get("NOTIFY_MODE", "off")
    if mode not in NOTIFY_MODES:
        raise ValueError(f"NOTIFY_MODE는 {NOTIFY_MODES} 중 하나여야 합니다.")
    # Slack은 전화와 따로 켜고 끔 → 전화는 연습(dry_run)인 채로 Slack만 실제 시험 가능
    slack_mode = os.environ.get("SLACK_MODE", "dry_run")
    if slack_mode not in slack.SLACK_MODES:
        raise ValueError(f"SLACK_MODE는 {slack.SLACK_MODES} 중 하나여야 합니다.")

    return {
        "mode": mode,
        "slack_mode": slack_mode,
        "language": os.environ.get("SAY_LANGUAGE", "ja-JP"),
        # 담당자가 누른 버튼을 받을 주소 (Lambda 함수 URL)
        # 앞뒤 빈칸 제거: 2026-12-02 빈칸 한 칸으로 11100 오류가 났었음
        "callback_url": os.environ.get(
            "CALLBACK_URL", "https://example.invalid/shifty-callback").strip(),
    }


# 요약에 참고할 비슷한 과거 알람 (방금 저장한 이번 기록은 뺌)
def recent_similar(history_table, search_key, current_attempt_id):
    response = history_table.query(
        IndexName=SEARCH_INDEX_NAME,
        KeyConditionExpression=Key("search_key").eq(search_key),
        Limit=ai_summary.MAX_PAST_CASES + 1,
        ScanIndexForward=False
    )
    items = [i for i in response["Items"]
             if i["attempt_id"] != current_attempt_id]
    return items[:ai_summary.MAX_PAST_CASES]


# AI 요약을 만들고 전화를 건 뒤, 그 사실을 이력에 따로 한 줄 남김
def request_call(history_item, notify, history_table):
    # 1. 비슷한 과거 사례 (색인이 없거나 실패해도 전화는 진행)
    similar_error = None
    started = time.perf_counter()  # 콜드 스타트 지연 조사용 (2026-12-04)
    try:
        similar = recent_similar(
            history_table, history_item["search_key"],
            history_item["attempt_id"])
    except Exception as error:
        similar = []
        similar_error = type(error).__name__
    print(f"similar timing: {time.perf_counter() - started:.2f}s")

    # 2. AI 요약 (실패하면 정해진 문장)
    summary = ai_summary.summarize(
        history_item["alarm"], history_item["decision"],
        history_item["matched_rules"], similar, notify["language"])

    # 3. 통화 순서 만들기 → 전화 걸기
    twiml = phone.build_twiml(
        summary["text"], notify["callback_url"],
        history_item["event_id"], history_item["attempt_id"],
        notify["language"])

    call_error = None
    try:
        call = phone.place_call(twiml, notify["mode"])
        status = "CALL_REQUESTED" if notify["mode"] == "live" else "CALL_DRY_RUN"
    except Exception as error:
        call = {}
        call_error = phone.mask_digits(str(error))[:300]
        status = "CALL_FAILED"

    # 3-2. 운영자 Slack 채널에 상황 공유 (실패해도 전화 기록 저장은 계속)
    slack_result = {}
    slack_error = None
    if notify["slack_mode"] != "off":
        try:
            slack_result = slack.post_summary(
                history_item, summary["text"], status, notify["slack_mode"])
        except Exception as error:
            slack_error = str(error)[:200]

    # 4. 전화 기록을 새 이력으로 저장 (검색 열쇠가 없으므로 비슷한 알람 검색에 섞이지 않음)
    processed_at = datetime.now(timezone.utc).isoformat()
    call_item = {
        "event_id": history_item["event_id"],
        "attempt_id": f"{processed_at}#{uuid4()}",
        "processed_at": processed_at,
        "actor": "shifty-caller",
        "decision": status,
        "related_attempt_id": history_item["attempt_id"],
        "summary": summary["text"],
        "summary_source": summary["source"],
        "similar_count": len(similar),
    }
    if call.get("call_sid"):
        call_item["call_sid"] = call["call_sid"]
    if call_error:
        call_item["error"] = call_error
    if slack_result.get("status"):
        call_item["slack_status"] = slack_result["status"]
    if slack_error:
        call_item["slack_status"] = "SLACK_FAILED"
        call_item["slack_error"] = slack_error

    history_table.put_item(
        Item=call_item,
        ConditionExpression=(
            "attribute_not_exists(event_id) "
            "AND attribute_not_exists(attempt_id)"
        )
    )

    result = {
        "status": status,
        "summary": summary["text"],
        "summary_source": summary["source"],
        "similar_count": len(similar),
        "call_attempt_id": call_item["attempt_id"],
    }
    for key, value in [("summary_error", summary.get("error")),
                       ("similar_error", similar_error),
                       ("error", call_error),
                       ("call_sid", call.get("call_sid")),
                       ("twiml", call.get("twiml")),
                       ("slack_status", call_item.get("slack_status")),
                       ("slack_error", slack_error),
                       ("slack_text", slack_result.get("text"))]:
        if value:
            result[key] = value
    return result


# 한 번에 돌려줄 이력 건수 (기본값과 최대값)
DEFAULT_HISTORY_LIMIT = 10
MAX_HISTORY_LIMIT = 50


# 조회 건수가 1~50 사이의 정수인지 확인
def read_limit(event):
    limit = event.get("limit", DEFAULT_HISTORY_LIMIT)

    # True/False도 파이썬에서는 정수로 취급되므로 따로 막음
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValueError("limit은 정수여야 합니다.")

    if limit < 1 or limit > MAX_HISTORY_LIMIT:
        raise ValueError(f"limit은 1~{MAX_HISTORY_LIMIT} 사이여야 합니다.")

    return limit


# 알람 번호로 처리 이력을 조회 (읽기만 하고 아무것도 저장하지 않음)
def get_history(event):
    # 1. 알람 번호와 조회 건수 읽기
    event_id = event.get("event_id")

    if not isinstance(event_id, str) or not event_id:
        raise ValueError("event_id가 필요합니다.")

    limit = read_limit(event)

    # 이력 보관함만 사용 (규칙 보관함은 열지 않음)
    history_table = boto3.resource("dynamodb").Table("shifty-history")

    # 2. 전체 Scan 대신 알람 번호(event_id)로 Query
    #    최신 처리 시도가 먼저 나오도록 정렬 키를 거꾸로 읽음
    query_args = {
        "KeyConditionExpression": Key("event_id").eq(event_id),
        "Limit": limit,
        "ScanIndexForward": False,
        "ConsistentRead": True
    }

    # 3. 다음 페이지 요청이면, 지난번 마지막 처리 번호 다음부터 읽음
    #    event_id는 요청 값을 쓰므로 다른 알람의 이력으로 넘어가지 않음
    next_token = event.get("next_token")

    if next_token:
        query_args["ExclusiveStartKey"] = {
            "event_id": event_id,
            "attempt_id": next_token
        }

    response = history_table.query(**query_args)

    # 4. 더 읽을 이력이 남아 있으면 다음 페이지 표시를 돌려줌
    last_key = response.get("LastEvaluatedKey")

    if last_key:
        next_token = last_key["attempt_id"]
    else:
        next_token = None

    # 5. 조회 결과 반환 (새 이력은 저장하지 않았음)
    return {
        "event_id": event_id,
        "count": len(response["Items"]),
        "items": response["Items"],
        "next_token": next_token,
        "history_saved": False
    }


# 검색 열쇠로 찾는 색인 (shifty-history 테이블 안의 GSI)
SEARCH_INDEX_NAME = "search_key-index"


# 색인의 다음 페이지 표시는 키가 4개라 글자 하나로 묶어서 주고받음
def encode_token(last_key):
    raw = json.dumps(last_key, ensure_ascii=False).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


# 받은 표시를 되돌리고, 다른 검색 열쇠의 표시면 거절
def decode_token(token, search_key):
    try:
        last_key = json.loads(base64.urlsafe_b64decode(token.encode("ascii")))
    except (ValueError, UnicodeError):
        raise ValueError("next_token 형식이 올바르지 않습니다.")

    expected = {"search_key", "processed_at", "event_id", "attempt_id"}
    if not isinstance(last_key, dict) or set(last_key) != expected:
        raise ValueError("next_token 형식이 올바르지 않습니다.")

    if last_key["search_key"] != search_key:
        raise ValueError("next_token이 이번 알람의 검색 결과가 아닙니다.")

    return last_key


# 알람 내용을 붙여넣으면 비슷한 과거 알람의 처리 이력을 조회 (저장 없음)
def find_similar(event):
    # 1. 붙여넣은 알람에서 검색 열쇠 만들기 (저장할 때와 같은 함수)
    alarm = event.get("alarm")

    if not isinstance(alarm, dict) or not alarm.get("message"):
        raise ValueError("alarm.message가 필요합니다.")
    if not alarm.get("target"):
        raise ValueError("alarm.target이 필요합니다.")

    search_key = make_search_key(alarm)
    limit = read_limit(event)

    history_table = boto3.resource("dynamodb").Table("shifty-history")

    # 2. 전체 Scan 대신 검색 열쇠 색인으로 Query, 최신 처리 먼저
    #    색인(GSI)은 강한 일관성 읽기를 지원하지 않으므로 ConsistentRead를 쓰지 않음
    query_args = {
        "IndexName": SEARCH_INDEX_NAME,
        "KeyConditionExpression": Key("search_key").eq(search_key),
        "Limit": limit,
        "ScanIndexForward": False
    }

    next_token = event.get("next_token")
    if next_token:
        query_args["ExclusiveStartKey"] = decode_token(next_token, search_key)

    response = history_table.query(**query_args)

    # 3. 더 남았으면 다음 페이지 표시를 돌려줌
    last_key = response.get("LastEvaluatedKey")
    next_token = encode_token(last_key) if last_key else None

    return {
        "search_key": search_key,
        "count": len(response["Items"]),
        "items": response["Items"],
        "next_token": next_token,
        "history_saved": False
    }


# ---------- 담당자 버튼 결과 받기 (함수 URL로 Twilio가 부름) ----------

def http_response(status, body, content_type="text/xml"):
    return {"statusCode": status,
            "headers": {"Content-Type": content_type},
            "body": body}


def handle_button(event):
    notify = read_notify_settings()
    language = notify["language"]

    # 1. Twilio가 보낸 값 읽기 (본문이 base64로 올 때도 있음)
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode("utf-8")
    params = dict(urllib.parse.parse_qsl(body, keep_blank_values=True))
    query_string = event.get("rawQueryString", "")

    # 2. 진짜 Twilio가 보낸 건지 도장 확인. 아니면 아무것도 저장하지 않고 거절
    url = notify["callback_url"] + ("?" + query_string if query_string else "")
    signature = (event.get("headers") or {}).get("x-twilio-signature", "")
    if not phone.verify_signature(url, params, signature,
                                  phone.get_setting("TWILIO_AUTH_TOKEN")):
        return http_response(403, "forbidden", "text/plain")

    # 3. 어느 알람에 대한 답인지 (주문번호)
    query = dict(urllib.parse.parse_qsl(query_string))
    event_id = query.get("event_id")
    attempt_id = query.get("attempt_id")
    if not event_id or not attempt_id:
        return http_response(400, "missing event_id", "text/plain")

    history_table = boto3.resource("dynamodb").Table("shifty-history")
    digits = params.get("Digits", "")

    # 4. 9(다시 듣기)나 모르는 버튼 → 저장 없이 요약을 다시 읽어 줌
    if digits not in phone.BUTTON_RESULTS:
        summary = find_call_summary(history_table, event_id, attempt_id)
        return http_response(200, phone.build_twiml(
            summary, notify["callback_url"], event_id, attempt_id, language))

    # 5. 1·2·무응답 → 담당자 답을 새 이력으로 저장 (기존 기록은 건드리지 않음)
    decision, replies = phone.BUTTON_RESULTS[digits]
    processed_at = datetime.now(timezone.utc).isoformat()
    item = {
        "event_id": event_id,
        "attempt_id": f"{processed_at}#{uuid4()}",
        "processed_at": processed_at,
        "actor": "assignee",
        "decision": decision,
        "related_attempt_id": attempt_id,
        "digits": digits,
    }
    if params.get("CallSid"):
        item["call_sid"] = params["CallSid"]

    history_table.put_item(
        Item=item,
        ConditionExpression=(
            "attribute_not_exists(event_id) "
            "AND attribute_not_exists(attempt_id)"
        )
    )

    reply = replies.get(language, replies["ja-JP"])
    return http_response(200, phone.reply_twiml(reply, language))


# 다시 듣기용: 이 처리에 대해 만들었던 전화 요약을 이력에서 찾음
def find_call_summary(history_table, event_id, attempt_id):
    response = history_table.query(
        KeyConditionExpression=Key("event_id").eq(event_id),
        ScanIndexForward=False,
        ConsistentRead=True
    )
    for item in response["Items"]:
        if (item.get("actor") == "shifty-caller"
                and item.get("related_attempt_id") == attempt_id):
            return item.get("summary", "")
    return "要約が見つかりません。"


# 요청 종류에 따라 조회 또는 판단·저장으로 나눔
def lambda_handler(event, context):
    # 인터넷 주소(함수 URL)로 온 요청은 버튼 결과 처리만 함
    # → 외부에서 알람 저장이나 이력 조회는 할 수 없음
    if "http" in (event.get("requestContext") or {}):
        return handle_button(event)

    action = event.get("action")

    if action == "get_history":
        return get_history(event)

    if action == "find_similar":
        return find_similar(event)

    # 조회 요청의 오타가 판단·저장으로 흘러가 이력이 생기지 않도록 막음
    if action is not None:
        raise ValueError(f"알 수 없는 action입니다: {action}")

    return decide_and_save(event)