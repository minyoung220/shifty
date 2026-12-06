# 운영자들이 보는 Slack 채널에 알람 상황 요약을 올린다 (Incoming Webhook).
# 담당자는 전화로, 다른 운영자는 Slack으로 같은 상황을 공유하기 위함 (2026-12-05)
# 전화와 마찬가지로 Slack이 실패해도 판단·전화·이력 저장은 멈추지 않는다.

import json
import urllib.error
import urllib.request

import phone  # 웹훅 주소도 Twilio 비밀과 같은 금고에서 꺼냄

# off = 안 보냄 / dry_run = 보낼 내용만 돌려줌 / live = 실제 전송
SLACK_MODES = ("off", "dry_run", "live")

DECISION_LABELS = {
    "RULE_MATCHED": "登録された指示あり",
    "NO_APPLICABLE_RULE": "登録された指示なし",
}

CALL_LABELS = {
    "CALL_REQUESTED": "担当者に電話しました",
    "CALL_DRY_RUN": "電話テスト(実際には発信していません)",
    "CALL_FAILED": "電話に失敗しました",
}


def build_message(history_item, summary_text, call_status):
    alarm = history_item.get("alarm", {})
    decision = history_item.get("decision", "")
    return "\n".join([
        f":rotating_light: [shifty] {alarm.get('target')} のアラーム",
        f"判断: {DECISION_LABELS.get(decision, decision)}",
        f"要約: {summary_text}",
        f"電話: {CALL_LABELS.get(call_status, call_status)}",
        f"event_id: {history_item.get('event_id')}",
    ])


# 반환: {"status": SLACK_SENT / SLACK_DRY_RUN, "text": 보낸(보낼) 문장}
# 실패하면 예외를 던짐 → 부르는 쪽에서 잡아서 기록만 함
def post_summary(history_item, summary_text, call_status, mode):
    text = build_message(history_item, summary_text, call_status)
    if mode == "dry_run":
        return {"status": "SLACK_DRY_RUN", "text": text}

    url = phone.get_setting("SLACK_WEBHOOK_URL")
    if not url:
        raise RuntimeError("Slack 설정이 없습니다: SLACK_WEBHOOK_URL")

    request = urllib.request.Request(
        url,
        data=json.dumps({"text": text}).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            response.read()
    except urllib.error.HTTPError as error:
        # 웹훅 주소(비밀)가 기록에 남지 않도록 상태 코드만 남김
        raise RuntimeError(f"Slack 전송 실패: HTTP {error.code}") from None
    except urllib.error.URLError as error:
        raise RuntimeError(f"Slack 연결 실패: {type(error.reason).__name__}") from None
    return {"status": "SLACK_SENT", "text": text}
