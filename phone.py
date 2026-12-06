# 담당자에게 전화를 건다 (Twilio).
# 전화 서비스를 바꿀 때(예: Amazon Connect) 이 파일만 바꾸면 되도록 분리했다.

import base64
import hashlib
import hmac
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from xml.sax.saxutils import escape

TWILIO_API = "https://api.twilio.com/2010-04-01/Accounts/{sid}/Calls.json"

# 규칙의 action에 이 말이 있으면 담당자에게 연락이 필요한 것으로 봄
CONTACT_WORDS = ("연락", "連絡", "contact")

BUTTON_GUIDE = {
    "ja-JP": "対応する場合は1、静観の場合は2、もう一度聞く場合は9を押してください。",
    "ko-KR": "대응하려면 1, 정관하려면 2, 다시 들으려면 9를 누르세요.",
}
NO_INPUT = {
    "ja-JP": "入力がなかったため、オペレーターに伝えます。",
    "ko-KR": "입력이 없어 오퍼레이터에게 전달합니다.",
}


# 언제 전화를 거나: ① 맞는 규칙이 없을 때 ② 규칙에 "연락"이 있을 때
def should_call(decision, matched_rules):
    if decision == "NO_APPLICABLE_RULE":
        return True

    for rule in matched_rules:
        action = str(rule.get("action", ""))
        if any(word in action for word in CONTACT_WORDS):
            return True

    return False


# Twilio에 줄 통화 순서(TwiML): 요약 읽기 → 버튼 1자리 받기 → 결과를 콜백 주소로
def build_twiml(summary_text, callback_url, event_id, attempt_id, language):
    query = urllib.parse.urlencode(
        {"event_id": event_id, "attempt_id": attempt_id})
    action = f"{callback_url}?{query}"
    guide = BUTTON_GUIDE.get(language, BUTTON_GUIDE["ja-JP"])
    no_input = NO_INPUT.get(language, NO_INPUT["ja-JP"])
    # 알람 문구에 < & " 가 있어도 통화 순서가 깨지지 않도록 바꿔 넣음
    attr = {'"': "&quot;"}

    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<Response>"
        # actionOnEmptyResult: 아무것도 안 눌러도 결과 주소로 알려 줌 (무응답 기록용)
        f'<Gather numDigits="1" timeout="10" method="POST" '
        f'actionOnEmptyResult="true" action="{escape(action, attr)}">'
        f'<Say language="{language}">{escape(summary_text)}</Say>'
        f'<Say language="{language}">{escape(guide)}</Say>'
        "</Gather>"
        f'<Say language="{language}">{escape(no_input)}</Say>'
        "</Response>"
    )


# 기록에 남길 때 전화번호 같은 긴 숫자는 가림
def mask_digits(text):
    return re.sub(r"\+?\d[\d\- ]{5,}\d", "***", text)


# 금고(Secrets Manager)에 넣어 두는 값. 환경변수에 그대로 두면 람다 설정 화면에서 보임 (2026-12-05)
# Slack 웹훅 주소도 아는 사람은 누구나 채널에 글을 쓸 수 있으므로 같은 금고에 둠 (비밀 1개 = 월 $0.40 유지)
SECRET_KEYS = ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "SLACK_WEBHOOK_URL")
# 한 번 꺼낸 값은 람다가 깨어 있는 동안 기억 (매번 금고를 열지 않음 → 빠르고 조회 비용도 줄어듦)
_secret_cache = None


# TWILIO_SECRET_NAME이 있으면 금고에서 꺼내고, 없으면 빈 값 (예전처럼 환경변수 사용)
def read_secret_values():
    global _secret_cache
    name = os.environ.get("TWILIO_SECRET_NAME", "").strip()
    if not name:
        return {}
    if _secret_cache is None:
        import boto3  # 금고를 쓸 때만 필요하므로 여기서 불러옴
        client = boto3.client("secretsmanager")
        _secret_cache = json.loads(
            client.get_secret_value(SecretId=name)["SecretString"])
        # 값은 절대 찍지 않고 '어떤 이름이 들어 있는지'만 로그로 확인
        print(f"secret loaded: keys={sorted(_secret_cache)}")
    return _secret_cache


# 비밀값은 금고 우선, 금고에 없으면 환경변수
def get_setting(name):
    value = read_secret_values().get(name) if name in SECRET_KEYS else None
    return (value or os.environ.get(name, "")).strip()


def read_twilio_settings():
    names = ["TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN",
             "TWILIO_FROM_NUMBER", "ONCALL_PHONE_NUMBER"]
    settings = {n: get_setting(n) for n in names}
    missing = [n for n in names if not settings[n]]
    if missing:
        raise RuntimeError("Twilio 설정이 없습니다: " + ", ".join(missing))
    return settings


# mode: "dry_run" = 실제로 걸지 않고 통화 순서만 돌려줌 / "live" = 실제 발신
def place_call(twiml, mode):
    if mode == "dry_run":
        return {"status": "dry_run", "twiml": twiml}

    settings = read_twilio_settings()
    body = urllib.parse.urlencode({
        "To": settings["ONCALL_PHONE_NUMBER"],
        "From": settings["TWILIO_FROM_NUMBER"],
        "Twiml": twiml,
    }).encode("utf-8")
    login = f"{settings['TWILIO_ACCOUNT_SID']}:{settings['TWILIO_AUTH_TOKEN']}"

    request = urllib.request.Request(
        TWILIO_API.format(sid=settings["TWILIO_ACCOUNT_SID"]),
        data=body,
        method="POST",
        headers={
            "Authorization": "Basic "
            + base64.b64encode(login.encode("utf-8")).decode("ascii"),
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )

    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        # Twilio 오류 본문에서 코드와 설명만 꺼냄 (전화번호는 가림)
        try:
            detail = json.loads(error.read().decode("utf-8"))
            reason = f"Twilio {detail.get('code')}: {detail.get('message')}"
        except ValueError:
            reason = f"HTTP {error.code}"
        raise RuntimeError(mask_digits(reason)[:300])

    return {"status": "requested", "call_sid": result.get("sid")}


# ---------- 담당자 버튼 결과 받기 ----------

# 누른 버튼 → 이력에 남길 판단과 담당자에게 들려줄 답
BUTTON_RESULTS = {
    "1": ("ASSIGNEE_RESPOND", {"ja-JP": "対応で承知しました。オペレーターに伝えます。",
                               "ko-KR": "대응으로 접수했습니다. 오퍼레이터에게 전달합니다."}),
    "2": ("ASSIGNEE_WATCH", {"ja-JP": "静観で承知しました。",
                             "ko-KR": "정관으로 접수했습니다."}),
    "": ("ASSIGNEE_NO_INPUT", NO_INPUT),
}


# Twilio가 보낸 요청이 맞는지 서명(도장)으로 확인
# 도장 = Auth Token으로 (주소 + 받은 값들을 이름순으로 붙인 글자)를 HMAC-SHA1 → base64
def verify_signature(url, params, signature, auth_token):
    if not signature or not auth_token:
        return False
    data = url + "".join(key + params[key] for key in sorted(params))
    digest = hmac.new(auth_token.encode("utf-8"), data.encode("utf-8"),
                      hashlib.sha1).digest()
    expected = base64.b64encode(digest).decode("ascii")
    # 글자를 하나씩 비교하는 시간 차이로 도장을 추측하지 못하게 하는 비교
    return hmac.compare_digest(expected, signature)


# 짧은 답을 읽고 끊는 통화 순서
def reply_twiml(text, language):
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<Response><Say language="{language}">{escape(text)}</Say></Response>'
    )

