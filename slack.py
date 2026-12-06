# オペレーターが見る Slack チャンネルにアラームの状況要約を投稿する（Incoming Webhook）。
# 担当者には電話で、ほかのオペレーターには Slack で同じ状況を共有するため（2026-12-05）
# 電話と同じく、Slack が失敗しても判断・電話・履歴の保存は止めない。

import json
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


# 戻り値: {"status": SLACK_SENT / SLACK_DRY_RUN, "text": 送った（送る）文}
# 失敗したら例外を投げる → 呼び出し側で捕まえて記録だけする
def post_summary(history_item, summary_text, call_status, mode):
    text = build_message(history_item, summary_text, call_status)
    if mode == "dry_run":
        return {"status": "SLACK_DRY_RUN", "text": text}

    url = phone.get_setting("SLACK_WEBHOOK_URL")
    if not url:
        raise RuntimeError("Slack の設定がありません: SLACK_WEBHOOK_URL")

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
        # Webhook URL（秘密）が記録に残らないように、ステータスコードだけを残す
        raise RuntimeError(f"Slack への送信に失敗: HTTP {error.code}") from None
    except urllib.error.URLError as error:
        raise RuntimeError(f"Slack への接続に失敗: {type(error.reason).__name__}") from None
    return {"status": "SLACK_SENT", "text": text}
