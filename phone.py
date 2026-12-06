# 担当者に電話をかける（Twilio）。
# 電話サービスを替えるとき（例: Amazon Connect）はこのファイルだけ替えればよいように分けた。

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

# 指示の action にこの言葉があれば、担当者への連絡が必要とみなす
# （韓国語・日本語・英語の指示に対応するため、韓国語の「연락」も判定語として残している）
CONTACT_WORDS = ("연락", "連絡", "contact")

# 音声案内。SAY_LANGUAGE で言語を選ぶ（ko-KR は韓国語の音声案内用のデータ）
BUTTON_GUIDE = {
    "ja-JP": "対応する場合は1、静観の場合は2、もう一度聞く場合は9を押してください。",
    "ko-KR": "대응하려면 1, 정관하려면 2, 다시 들으려면 9를 누르세요.",
}
NO_INPUT = {
    "ja-JP": "入力がなかったため、オペレーターに伝えます。",
    "ko-KR": "입력이 없어 오퍼레이터에게 전달합니다.",
}


# いつ電話するか: ① 合う指示がないとき ② 指示に「連絡」があるとき
def should_call(decision, matched_rules):
    if decision == "NO_APPLICABLE_RULE":
        return True

    for rule in matched_rules:
        action = str(rule.get("action", ""))
        if any(word in action for word in CONTACT_WORDS):
            return True

    return False


# Twilio に渡す通話の台本（TwiML）: 要約を読む → ボタン1桁を受け取る → 結果をコールバック先へ
def build_twiml(summary_text, callback_url, event_id, attempt_id, language):
    query = urllib.parse.urlencode(
        {"event_id": event_id, "attempt_id": attempt_id})
    action = f"{callback_url}?{query}"
    guide = BUTTON_GUIDE.get(language, BUTTON_GUIDE["ja-JP"])
    no_input = NO_INPUT.get(language, NO_INPUT["ja-JP"])
    # アラーム文に < & " があっても台本が壊れないように置き換える
    attr = {'"': "&quot;"}

    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<Response>"
        # actionOnEmptyResult: 何も押さなくても結果の宛先に知らせる（無応答の記録用）
        f'<Gather numDigits="1" timeout="10" method="POST" '
        f'actionOnEmptyResult="true" action="{escape(action, attr)}">'
        f'<Say language="{language}">{escape(summary_text)}</Say>'
        f'<Say language="{language}">{escape(guide)}</Say>'
        "</Gather>"
        f'<Say language="{language}">{escape(no_input)}</Say>'
        "</Response>"
    )


# 記録に残すとき、電話番号のような長い数字は伏せる
def mask_digits(text):
    return re.sub(r"\+?\d[\d\- ]{5,}\d", "***", text)


# 金庫（Secrets Manager）に入れておく値。環境変数のままだと Lambda の設定画面で見えてしまう（2026-12-05）
# Slack の Webhook URL も知っていれば誰でもチャンネルに投稿できるので同じ金庫に置く（秘密1つ＝月0.4ドルのまま）
# Slack の署名用の秘密（ボタンのリクエストの確認用、2026-12-07）も同じ金庫に置く
SECRET_KEYS = ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "SLACK_WEBHOOK_URL",
               "SLACK_SIGNING_SECRET")
# 一度取り出した値は Lambda が起きている間は覚えておく（毎回金庫を開けない → 速く、呼び出し費用も減る）
_secret_cache = None


# TWILIO_SECRET_NAME があれば金庫から取り出し、なければ空（以前のように環境変数を使う）
def read_secret_values():
    global _secret_cache
    name = os.environ.get("TWILIO_SECRET_NAME", "").strip()
    if not name:
        return {}
    if _secret_cache is None:
        import boto3  # 金庫を使うときだけ必要なのでここで読み込む
        client = boto3.client("secretsmanager")
        _secret_cache = json.loads(
            client.get_secret_value(SecretId=name)["SecretString"])
        # 値は絶対に出力せず、「どの名前が入っているか」だけをログで確認
        print(f"secret loaded: keys={sorted(_secret_cache)}")
    return _secret_cache


# 秘密の値は金庫を優先し、金庫になければ環境変数
def get_setting(name):
    value = read_secret_values().get(name) if name in SECRET_KEYS else None
    return (value or os.environ.get(name, "")).strip()


def read_twilio_settings():
    names = ["TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN",
             "TWILIO_FROM_NUMBER", "ONCALL_PHONE_NUMBER"]
    settings = {n: get_setting(n) for n in names}
    missing = [n for n in names if not settings[n]]
    if missing:
        raise RuntimeError("Twilio の設定がありません: " + ", ".join(missing))
    return settings


# mode: "dry_run" = 実際にはかけず台本だけ返す / "live" = 実際に発信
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
        # Twilio のエラー本文からコードと説明だけを取り出す（電話番号は伏せる）
        try:
            detail = json.loads(error.read().decode("utf-8"))
            reason = f"Twilio {detail.get('code')}: {detail.get('message')}"
        except ValueError:
            reason = f"HTTP {error.code}"
        raise RuntimeError(mask_digits(reason)[:300])

    return {"status": "requested", "call_sid": result.get("sid")}


# ---------- 担当者のボタン結果の受信 ----------

# 押したボタン → 履歴に残す判断と、担当者に聞かせる返事（ko-KR は韓国語の音声用データ）
BUTTON_RESULTS = {
    "1": ("ASSIGNEE_RESPOND", {"ja-JP": "対応で承知しました。オペレーターに伝えます。",
                               "ko-KR": "대응으로 접수했습니다. 오퍼레이터에게 전달합니다."}),
    "2": ("ASSIGNEE_WATCH", {"ja-JP": "静観で承知しました。",
                             "ko-KR": "정관으로 접수했습니다."}),
    "": ("ASSIGNEE_NO_INPUT", NO_INPUT),
}


# Twilio が送ったリクエストか署名で確認
# 署名 = Auth Token で（URL ＋ 受け取った値を名前順につなげた文字列）を HMAC-SHA1 → base64
def verify_signature(url, params, signature, auth_token):
    if not signature or not auth_token:
        return False
    data = url + "".join(key + params[key] for key in sorted(params))
    digest = hmac.new(auth_token.encode("utf-8"), data.encode("utf-8"),
                      hashlib.sha1).digest()
    expected = base64.b64encode(digest).decode("ascii")
    # 1文字ずつ比べる時間の差から署名を推測されないようにする比較
    return hmac.compare_digest(expected, signature)


# 短い返事を読んで切る台本
def reply_twiml(text, language):
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<Response><Say language="{language}">{escape(text)}</Say></Response>'
    )
