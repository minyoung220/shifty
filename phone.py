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
# ただし「連絡不要」のように、連絡のすぐ後ろに打ち消しがあれば電話しない（2026-12-07 レビューで発見）
# 文のどこかに「不要」があるだけでは打ち消しとみなさない
# （「不要な作業をせず担当者へ連絡」で電話しなかった、2 回目のレビューで発見）
NO_CALL_PHRASES = ("連絡不要", "連絡は不要", "連絡しない", "連絡はしない", "連絡せず",
                   "연락 불필요", "연락불필요", "연락하지", "연락 안",
                   "no contact", "not contact", "don't contact")

# 音声案内。SAY_LANGUAGE で言語を選ぶ（ko-KR は韓国語の音声案内用のデータ）
BUTTON_GUIDE = {
    "ja-JP": "対応する場合は1、静観の場合は2、もう一度聞く場合は9を押してください。",
    "ko-KR": "대응하려면 1, 정관하려면 2, 다시 들으려면 9를 누르세요.",
}
NO_INPUT = {
    "ja-JP": "入力がなかったため、オペレーターに伝えます。",
    "ko-KR": "입력이 없어 오퍼레이터에게 전달합니다.",
}


# 指示の requires_call を読む: True / False、項目なしは None、読めない値は "INVALID"
# コンソールで文字列の "true" / "false" と入れた場合も受け付ける
def read_call_flag(rule):
    flag = rule.get("requires_call")
    if flag is None or isinstance(flag, bool):
        return flag
    text = str(flag).strip().lower()
    if text in ("true", "false"):
        return text == "true"
    return "INVALID"


# いつ電話するか: ① 合う指示がないとき ② 指示の requires_call が true のとき
# requires_call がない古い指示は、指示の文に「連絡」があるか（すぐ後ろの打ち消しなし）で判断する
# → 人が読む説明（action）と、プログラムが判断に使う値（requires_call）を分ける（2026-12-07）
# requires_call が読めない値（"tru" など）なら安全側に倒して電話する。
# 打ち間違いを「電話しない」と受け取ると、必要な連絡が黙って抜けるため（2 回目のレビュー）
def should_call(decision, matched_rules):
    if decision == "NO_APPLICABLE_RULE":
        return True

    for rule in matched_rules:
        flag = read_call_flag(rule)
        if flag is True or flag == "INVALID":
            return True
        if flag is False:
            continue
        action = str(rule.get("action", ""))
        if (any(word in action for word in CONTACT_WORDS)
                and not any(phrase in action for phrase in NO_CALL_PHRASES)):
            return True

    return False


# 指示の設定の問題（オペレーターに見せて、指示を直してもらう）
def rule_warnings(matched_rules):
    return [f"指示「{rule.get('keyword')}」の requires_call が読めない値です"
            f"（{str(rule.get('requires_call'))[:20]}）。true か false にしてください。"
            "安全のため、電話が必要な指示として扱いました"
            for rule in matched_rules if read_call_flag(rule) == "INVALID"]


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


# 確実に発信されていない失敗（設定がない・Twilio が受け付けを拒否した）
# ↔ 通信エラーやタイムアウトは「発信されたかどうか分からない」ので区別する（2026-12-07）
class CallNotPlaced(RuntimeError):
    pass


def read_twilio_settings():
    names = ["TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN",
             "TWILIO_FROM_NUMBER", "ONCALL_PHONE_NUMBER"]
    settings = {n: get_setting(n) for n in names}
    missing = [n for n in names if not settings[n]]
    if missing:
        raise CallNotPlaced("Twilio の設定がありません: " + ", ".join(missing))
    return settings


# 通話が終わったときに Twilio が状態（completed / busy / no-answer など）を知らせる宛先
# ボタンの結果と同じ関数URL に、kind=status を付けて区別する（2026-12-07）
def status_callback_url(callback_url, event_id, attempt_id):
    query = urllib.parse.urlencode(
        {"event_id": event_id, "attempt_id": attempt_id, "kind": "status"})
    return f"{callback_url}?{query}"


# mode: "dry_run" = 実際にはかけず台本だけ返す / "live" = 実際に発信
def place_call(twiml, mode, status_url=None):
    if mode == "dry_run":
        return {"status": "dry_run", "twiml": twiml}

    settings = read_twilio_settings()
    form = {
        "To": settings["ONCALL_PHONE_NUMBER"],
        "From": settings["TWILIO_FROM_NUMBER"],
        "Twiml": twiml,
    }
    if status_url:
        form["StatusCallback"] = status_url
        form["StatusCallbackMethod"] = "POST"
    body = urllib.parse.urlencode(form).encode("utf-8")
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
        raise CallNotPlaced(mask_digits(reason)[:300]) from None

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


# 通話の最終状態 → 履歴に残す判断（completed はボタンの回答の有無で別に判断する）
CALL_STATUS_RESULTS = {
    "busy": "CALL_BUSY",
    "no-answer": "CALL_NO_ANSWER",
    "failed": "CALL_NOT_CONNECTED",
    "canceled": "CALL_CANCELED",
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
