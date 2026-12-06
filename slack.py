# オペレーターが見る Slack チャンネルにアラームの状況要約を投稿する（Incoming Webhook）。
# 担当者には電話で、ほかのオペレーターには Slack で同じ状況を共有するため（2026-12-05）
# 電話と同じく、Slack が失敗しても判断・電話・履歴の保存は止めない。

import hashlib
import hmac
import json
import time
import urllib.error
import urllib.request

import phone  # Webhook URL も Twilio の秘密と同じ金庫から取り出す

# off = 送らない / dry_run = 送る内容だけ返す / live = 実際に送信
SLACK_MODES = ("off", "dry_run", "live")

DECISION_LABELS = {
    "RULE_MATCHED": "登録された指示あり",
    "NO_APPLICABLE_RULE": "登録された指示なし",
}

CALL_LABELS = {
    "CALL_REQUESTED": "担当者に電話しました",
    "CALL_DRY_RUN": "電話テスト(実際には発信していません)",
    "CALL_FAILED": "電話に失敗しました。オペレーターから担当者に連絡してください",
}

# 担当者の電話の回答・通話の状態（2026-12-07）
ANSWER_LABELS = {
    "ASSIGNEE_RESPOND": "対応する（ボタン 1）",
    "ASSIGNEE_WATCH": "静観（ボタン 2）",
    "ASSIGNEE_NO_INPUT": "入力なし。オペレーターが判断してください",
}
STATUS_LABELS = {
    "CALL_BUSY": "話し中",
    "CALL_NO_ANSWER": "応答なし",
    "CALL_NOT_CONNECTED": "つながらない",
    "CALL_CANCELED": "取り消し",
    "ASSIGNEE_HUNG_UP": "ボタンの入力前に通話が終了",
}


# 「対応完了」ボタン（2026-12-07）: 押すと Slack が関数URL にボタンの値を送る
DONE_ACTION_ID = "operator_done"
# Slack の署名付きリクエストを受け付ける時間（秒）。古いリクエストの再送（リプレイ）を防ぐ
MAX_REQUEST_AGE = 300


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


# 指示があるアラーム（電話なし）: オペレーターが手順どおり対応できるように指示を見せる
def build_rule_message(history_item):
    alarm = history_item.get("alarm", {})
    actions = " / ".join(str(rule.get("action", ""))
                         for rule in history_item.get("matched_rules", []))
    return "\n".join([
        f":large_green_circle: [shifty] {alarm.get('target')} のアラーム",
        f"判断: {DECISION_LABELS['RULE_MATCHED']}",
        f"指示: {actions}",
        f"アラーム: {alarm.get('message')}",
        "確認・対応が終わったら「対応完了」を押してください",
        f"event_id: {history_item.get('event_id')}",
    ])


# 本文＋「対応完了」ボタン。ボタンの値にアラーム番号と処理番号を入れておく
# → 押した人がどのアラームかを書かなくても、どの記録への報告かがわかる
def build_blocks(text, event_id, attempt_id, with_button=True):
    section = {"type": "section", "text": {"type": "mrkdwn", "text": text[:2900]}}
    if not with_button:
        return [section]
    return [
        section,
        {"type": "actions", "elements": [{
            "type": "button",
            "action_id": DONE_ACTION_ID,
            "style": "primary",
            "text": {"type": "plain_text", "text": "対応完了"},
            "value": json.dumps({"event_id": event_id, "attempt_id": attempt_id}),
        }]},
    ]


# 戻り値: {"status": SLACK_SENT / SLACK_DRY_RUN, "text": 送った（送る）文}
# 失敗したら例外を投げる → 呼び出し側で捕まえて記録だけする
def post_summary(history_item, summary_text, call_status, mode):
    text = build_message(history_item, summary_text, call_status)
    # 実際に電話したときは、後から届く「担当者の回答」（出なかった場合も）にボタンを付ける
    # → 同じ報告のボタンが 2 つ並ばないようにする（2026-12-07）
    return send(text, history_item, mode,
                with_button=call_status != "CALL_REQUESTED")


def post_rule(history_item, mode):
    return send(build_rule_message(history_item), history_item, mode)


# 担当者の回答・電話に出なかったことの共有。ボタンは元の判断（attempt_id）を指す
# → 電話した件も、指示がある件と同じ「対応完了」ボタンで報告できる
def build_answer_message(event_id, decision):
    if decision in ANSWER_LABELS:
        head = f":telephone_receiver: [shifty] 担当者の回答: {ANSWER_LABELS[decision]}"
    else:
        head = (f":warning: [shifty] 担当者が電話に出ませんでした（{STATUS_LABELS.get(decision, decision)}）。"
                "オペレーターから連絡してください")
    return "\n".join([head, f"event_id: {event_id}"])


def post_answer(event_id, related_attempt_id, decision, mode):
    text = build_answer_message(event_id, decision)
    return send(text, {"event_id": event_id, "attempt_id": related_attempt_id}, mode)


def send(text, history_item, mode, with_button=True):
    blocks = build_blocks(text, history_item.get("event_id"),
                          history_item.get("attempt_id"), with_button)
    if mode == "dry_run":
        return {"status": "SLACK_DRY_RUN", "text": text, "blocks": blocks}

    url = phone.get_setting("SLACK_WEBHOOK_URL")
    if not url:
        raise RuntimeError("Slack の設定がありません: SLACK_WEBHOOK_URL")

    # text は通知のプレビュー用、blocks が実際に表示される本文とボタン
    post_json(url, {"text": text, "blocks": blocks})
    return {"status": "SLACK_SENT", "text": text, "blocks": blocks}


def post_json(url, data):
    request = urllib.request.Request(
        url,
        data=json.dumps(data).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            response.read()
    except urllib.error.HTTPError as error:
        # Webhook URL（秘密）が記録に残らないように、ステータスコードだけを残す
        raise RuntimeError(f"Slack への送信に失敗: HTTP {error.code}") from None
    except urllib.error.URLError as error:
        raise RuntimeError(f"Slack への接続に失敗: {type(error.reason).__name__}") from None


# ---------- 「対応完了」ボタンの受信 ----------

# Slack が送ったリクエストか署名で確認（Twilio と同じ考え方、方式は HMAC-SHA256）
# 署名 = 署名用の秘密で "v0:時刻:本文" を HMAC-SHA256 → "v0=" + 16進数
def verify_request(body, timestamp, signature, secret, now=None):
    if not timestamp or not signature or not secret:
        return False
    try:
        sent_at = int(timestamp)
    except ValueError:
        return False
    now = time.time() if now is None else now
    if abs(now - sent_at) > MAX_REQUEST_AGE:
        return False
    base = f"v0:{timestamp}:{body}".encode("utf-8")
    expected = "v0=" + hmac.new(secret.encode("utf-8"), base,
                                hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


# 押したことをチャンネルに返す（Slack がリクエストに入れてくる返信用の URL）
def reply(response_url, text):
    post_json(response_url, {"response_type": "in_channel",
                             "replace_original": False, "text": text})
