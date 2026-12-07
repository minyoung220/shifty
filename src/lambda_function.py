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


# 時刻の文字列を、タイムゾーン付きの日時に変換
def parse_time(value):
    parsed = datetime.fromisoformat(value)

    if parsed.tzinfo is None:
        raise ValueError("時刻には +09:00 のようなタイムゾーンが必要です。")

    return parsed


# ホストとアラーム文が指示に当てはまるか確認
def matches_rule(alarm, rule):
    same_host = alarm["target"] == rule["target"]
    contains_keyword = rule["keyword"] in alarm["message"]

    return same_host and contains_keyword


# アラームの発生時刻が指示の有効期間内か確認
def is_rule_active(occurred_at, rule):
    start = parse_time(rule["valid_from"])
    end = parse_time(rule["valid_until"])

    if start >= end:
        raise ValueError("指示の終了時刻は開始時刻より後である必要があります。")

    return start <= occurred_at < end


# アラーム内の識別子: "job testjob231"、"JOB: ABC_01"、"ジョブ xyz-9" のような表記
# job/ジョブ の後に空白かコロンが来て、英数字・_・- が3文字以上
ALARM_ID_PATTERN = re.compile(
    r"(?:\bjob|ジョブ)(?:\s*[:：]\s*|\s+)([A-Za-z0-9_\-]{3,})",
    re.IGNORECASE
)
# 文から消すもの: 9:00、12:21:05 のような時刻
TIME_PATTERN = re.compile(r"\d{1,2}:\d{2}(?::\d{2})?")
# 文の数字だけを置き換えるもの: 91%、93.5 % → N%
PERCENT_PATTERN = re.compile(r"\d+(?:\.\d+)?\s*%")
# 検索キーに使う文の最大長（DynamoDB のキーサイズ制限への備え）
MAX_KEY_MESSAGE_LENGTH = 300


# 似たアラーム同士で同じ値になるように検索キーを作る
# ② アラーム内に識別子があれば  → id:識別子
# ④ なければ（予備）            → msg:ホスト|時刻・パーセントを整えた文
def make_search_key(alarm):
    message = alarm["message"]

    found = ALARM_ID_PATTERN.search(message)
    if found:
        return "id:" + found.group(1).lower()

    cleaned = TIME_PATTERN.sub("", message)
    cleaned = PERCENT_PATTERN.sub("N%", cleaned)
    cleaned = " ".join(cleaned.split())   # 連続した空白を1つに
    cleaned = cleaned.strip(" ·-|")       # 時刻を消した後に残る区切り記号を整理
    cleaned = cleaned[:MAX_KEY_MESSAGE_LENGTH]

    return f"msg:{alarm['target']}|{cleaned}"


# アラームを判断し、処理履歴を新しく保存（検索キーも一緒に保存）
def decide_and_save(event):
    # 1. 入力のアラームと発生時刻を読む
    alarm = event["alarm"]
    occurred_at = parse_time(alarm["occurred_at"])
    # 電話の設定が間違っていれば、保存する前に止める
    notify = read_notify_settings()

    dynamodb = boto3.resource("dynamodb")
    rules_table = dynamodb.Table("sherpa-rules")
    history_table = dynamodb.Table("shifty-history")

    # 2. そのホストの対応指示を照会
    response = rules_table.query(
        KeyConditionExpression=Key("target").eq(alarm["target"]),
        ConsistentRead=True
    )

    # 次ページの照会はまだ実装していないため、
    # 一部の指示だけを読んだ状態では判断を完了しない
    if response.get("LastEvaluatedKey"):
        raise RuntimeError(
            "指示の照会が終わっていません。次ページの照会の実装が必要です。"
        )

    # 3. ホスト・文・有効期間が合う指示を探す
    matched_rules = []

    for rule in response["Items"]:
        if matches_rule(alarm, rule):
            if is_rule_active(occurred_at, rule):
                matched_rules.append(rule)

    # 4. 判断結果を決める
    if matched_rules:
        decision = "RULE_MATCHED"
    else:
        decision = "NO_APPLICABLE_RULE"

    # 5. 処理時刻と、今回の処理の固有番号を作る
    processed_at = datetime.now(timezone.utc).isoformat()
    attempt_id = f"{processed_at}#{uuid4()}"

    # 6. その時点のアラームと適用した指示を含む記録を作る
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
    # 指示の設定の問題（requires_call の打ち間違いなど）も記録に残す（2 回目のレビュー）
    warnings = phone.rule_warnings(matched_rules)
    if warnings:
        history_item["rule_warnings"] = warnings

    # 7. 既存の記録を上書きしない条件で保存
    # 保存に失敗するとエラーになり、下の成功結果は返さない
    history_table.put_item(
        Item=history_item,
        ConditionExpression=(
            "attribute_not_exists(event_id) "
            "AND attribute_not_exists(attempt_id)"
        )
    )

    # 8. 保存に成功した後で結果を作る
    result = {
        "event_id": alarm["event_id"],
        "attempt_id": attempt_id,
        "decision": decision,
        "matched_rules": matched_rules,
        "search_key": history_item["search_key"],
        "history_saved": True
    }
    if warnings:
        result["rule_warnings"] = warnings

    # 9. 必要なら AI 要約 → 担当者に電話（判断の記録はすでに保存済み）
    if notify["mode"] != "off" and phone.should_call(decision, matched_rules):
        result["call"] = request_call(history_item, notify, history_table)
    # 10. 指示があって電話しないアラーム → 指示と「対応完了」ボタンを Slack に出す（2026-12-07）
    elif decision == "RULE_MATCHED" and notify["slack_mode"] != "off":
        result["slack"] = share_rule(history_item, notify["slack_mode"])

    return result


# Slack が失敗しても判断の記録はすでに保存済み。知らせは再送に回す（deliver）
def share_rule(history_item, slack_mode):
    return deliver(slack.build_rule_message(history_item), history_item["event_id"],
                   history_item["attempt_id"], slack_mode)


# ---------- 担当者への電話 ----------

# NOTIFY_MODE: off（既定、電話しない）/ dry_run（通話内容だけ作る）/ live（実際に発信）
NOTIFY_MODES = ("off", "dry_run", "live")


def read_notify_settings():
    mode = os.environ.get("NOTIFY_MODE", "off")
    if mode not in NOTIFY_MODES:
        raise ValueError(f"NOTIFY_MODE は {NOTIFY_MODES} のいずれかである必要があります。")
    # Slack は電話と別にオン・オフ → 電話は練習（dry_run）のまま Slack だけ本番で試せる
    slack_mode = os.environ.get("SLACK_MODE", "dry_run")
    if slack_mode not in slack.SLACK_MODES:
        raise ValueError(f"SLACK_MODE は {slack.SLACK_MODES} のいずれかである必要があります。")

    return {
        "mode": mode,
        "slack_mode": slack_mode,
        "language": os.environ.get("SAY_LANGUAGE", "ja-JP"),
        # 担当者が押したボタンを受け取る宛先（Lambda 関数URL）
        # 前後の空白を削除: 2026-12-02 に空白1つで 11100 エラーが起きた
        "callback_url": os.environ.get(
            "CALLBACK_URL", "https://example.invalid/shifty-callback").strip(),
    }


# 要約の参考にする似た過去のアラーム（今保存したばかりの今回の記録は除く）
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


class CallFailed(RuntimeError):
    """電話に失敗した（記録と Slack への共有は済んでいる）"""


# AI 要約を作って電話をかけ、そのことを履歴に別の1行として残す
def request_call(history_item, notify, history_table):
    # 1. 似た過去事例（索引がない・失敗した場合も電話は続ける）
    similar_error = None
    started = time.perf_counter()  # コールドスタートの遅延調査用（2026-12-04）
    try:
        similar = recent_similar(
            history_table, history_item["search_key"],
            history_item["attempt_id"])
    except Exception as error:
        similar = []
        similar_error = type(error).__name__
    print(f"similar timing: {time.perf_counter() - started:.2f}s")

    # 2. AI 要約（失敗したら定型文）
    summary = ai_summary.summarize(
        history_item["alarm"], history_item["decision"],
        history_item["matched_rules"], similar, notify["language"])

    # 3. 通話の台本を作る → 電話をかける
    twiml = phone.build_twiml(
        summary["text"], notify["callback_url"],
        history_item["event_id"], history_item["attempt_id"],
        notify["language"])

    # 通話が終わったら Twilio に状態（出なかった・話し中など）を知らせてもらう（2026-12-07）
    status_url = phone.status_callback_url(
        notify["callback_url"], history_item["event_id"], history_item["attempt_id"])

    call_error = None
    call_failure = None
    try:
        call = phone.place_call(twiml, notify["mode"], status_url)
        status = "CALL_REQUESTED" if notify["mode"] == "live" else "CALL_DRY_RUN"
    except Exception as error:
        call = {}
        call_error = phone.mask_digits(str(error))[:300]
        status = "CALL_FAILED"
        # 確実にかかっていない（設定なし・Twilio が拒否）か、かかったか分からない（通信エラー）か
        call_failure = ("NOT_PLACED" if isinstance(error, phone.CallNotPlaced)
                        else "UNKNOWN")

    # 3-2. オペレーターの Slack チャンネルに状況を共有（失敗したら再送に回し、電話の記録の保存は続ける）
    #      実際に電話したときは、後から届く「担当者の回答」（出なかった場合も）にボタンを付ける
    #      → 同じ報告のボタンが 2 つ並ばないようにする（2026-12-07）
    slack_result = {}
    if notify["slack_mode"] != "off":
        slack_result = deliver(
            slack.build_message(history_item, summary["text"], status),
            history_item["event_id"], history_item["attempt_id"],
            notify["slack_mode"], with_button=status != "CALL_REQUESTED")
    slack_error = slack_result.get("error")

    # 4. 電話の記録を新しい履歴として保存（検索キーがないので類似アラーム検索には混ざらない）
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
        call_item["call_failure"] = call_failure
    if slack_result.get("status"):
        call_item["slack_status"] = slack_result["status"]
    if slack_error:
        call_item["slack_error"] = slack_error

    history_table.put_item(
        Item=call_item,
        ConditionExpression=(
            "attribute_not_exists(event_id) "
            "AND attribute_not_exists(attempt_id)"
        )
    )

    # 5. 電話の失敗は、記録と Slack への共有の後でエラーにする（2026-12-07）
    #    → Lambda のエラーとして数えられ、エラー通知のメールと DLQ に流れる
    #    （以前は「失敗」を記録して正常に終わっていたため、誰にも気づかれなかった）
    if status == "CALL_FAILED":
        raise CallFailed(
            f"担当者への電話に失敗しました（event_id: {history_item['event_id']}, "
            f"{call_failure}）: {call_error}")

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


# 一度に返す履歴の件数（既定値と最大値）
DEFAULT_HISTORY_LIMIT = 10
MAX_HISTORY_LIMIT = 50


# 照会件数が 1〜50 の整数か確認
def read_limit(event):
    limit = event.get("limit", DEFAULT_HISTORY_LIMIT)

    # True/False も Python では整数として扱われるので別に防ぐ
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValueError("limit は整数である必要があります。")

    if limit < 1 or limit > MAX_HISTORY_LIMIT:
        raise ValueError(f"limit は 1〜{MAX_HISTORY_LIMIT} の範囲である必要があります。")

    return limit


# アラーム番号で処理履歴を照会（読むだけで何も保存しない）
def get_history(event):
    # 1. アラーム番号と照会件数を読む
    event_id = event.get("event_id")

    if not isinstance(event_id, str) or not event_id:
        raise ValueError("event_id が必要です。")

    limit = read_limit(event)

    # 履歴テーブルだけを使う（指示テーブルは開かない）
    history_table = boto3.resource("dynamodb").Table("shifty-history")

    # 2. 全件 Scan ではなくアラーム番号（event_id）で Query
    #    最新の処理が先に出るようにソートキーを逆順で読む
    query_args = {
        "KeyConditionExpression": Key("event_id").eq(event_id),
        "Limit": limit,
        "ScanIndexForward": False,
        "ConsistentRead": True
    }

    # 3. 次ページの要求なら、前回の最後の処理番号の次から読む
    #    event_id は要求の値を使うので、ほかのアラームの履歴には移らない
    next_token = event.get("next_token")

    if next_token:
        query_args["ExclusiveStartKey"] = {
            "event_id": event_id,
            "attempt_id": next_token
        }

    response = history_table.query(**query_args)

    # 4. まだ読む履歴が残っていれば、次ページの目印を返す
    last_key = response.get("LastEvaluatedKey")

    if last_key:
        next_token = last_key["attempt_id"]
    else:
        next_token = None

    # 5. 照会結果を返す（新しい履歴は保存していない）
    return {
        "event_id": event_id,
        "count": len(response["Items"]),
        "items": response["Items"],
        "next_token": next_token,
        "history_saved": False
    }


# 検索キーで探す索引（shifty-history テーブル内の GSI）
SEARCH_INDEX_NAME = "search_key-index"


# 索引の次ページの目印はキーが4つあるので、1つの文字列にまとめてやり取りする
def encode_token(last_key):
    raw = json.dumps(last_key, ensure_ascii=False).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


# 受け取った目印を元に戻し、ほかの検索キーの目印なら拒否
def decode_token(token, search_key):
    try:
        last_key = json.loads(base64.urlsafe_b64decode(token.encode("ascii")))
    except (ValueError, UnicodeError):
        raise ValueError("next_token の形式が正しくありません。")

    expected = {"search_key", "processed_at", "event_id", "attempt_id"}
    if not isinstance(last_key, dict) or set(last_key) != expected:
        raise ValueError("next_token の形式が正しくありません。")

    if last_key["search_key"] != search_key:
        raise ValueError("next_token が今回のアラームの検索結果のものではありません。")

    return last_key


# アラームの内容を貼り付けると、似た過去のアラームの処理履歴を照会（保存なし）
def find_similar(event):
    # 1. 貼り付けたアラームから検索キーを作る（保存時と同じ関数）
    alarm = event.get("alarm")

    if not isinstance(alarm, dict) or not alarm.get("message"):
        raise ValueError("alarm.message が必要です。")
    if not alarm.get("target"):
        raise ValueError("alarm.target が必要です。")

    search_key = make_search_key(alarm)
    limit = read_limit(event)

    history_table = boto3.resource("dynamodb").Table("shifty-history")

    # 2. 全件 Scan ではなく検索キーの索引で Query、最新の処理を先に
    #    索引（GSI）は強い整合性の読み込みに対応していないので ConsistentRead は使わない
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

    # 3. まだ残っていれば次ページの目印を返す
    last_key = response.get("LastEvaluatedKey")
    next_token = encode_token(last_key) if last_key else None

    return {
        "search_key": search_key,
        "count": len(response["Items"]),
        "items": response["Items"],
        "next_token": next_token,
        "history_saved": False
    }


# ---------- 担当者のボタン結果の受信（関数URL を Twilio が呼ぶ） ----------

def http_response(status, body, content_type="text/xml"):
    return {"statusCode": status,
            "headers": {"Content-Type": content_type},
            "body": body}


def handle_button(event):
    notify = read_notify_settings()
    language = notify["language"]

    # 1. Twilio が送った値を読む（本文が base64 で来ることもある）
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode("utf-8")
    params = dict(urllib.parse.parse_qsl(body, keep_blank_values=True))
    query_string = event.get("rawQueryString", "")

    # 2. 本物の Twilio が送ったものか署名を確認。違えば何も保存せずに拒否
    url = notify["callback_url"] + ("?" + query_string if query_string else "")
    signature = (event.get("headers") or {}).get("x-twilio-signature", "")
    if not phone.verify_signature(url, params, signature,
                                  phone.get_setting("TWILIO_AUTH_TOKEN")):
        return http_response(403, "forbidden", "text/plain")

    # 3. どのアラームへの返事か（注文番号）
    query = dict(urllib.parse.parse_qsl(query_string))
    event_id = query.get("event_id")
    attempt_id = query.get("attempt_id")
    if not event_id or not attempt_id:
        return http_response(400, "missing event_id", "text/plain")

    history_table = boto3.resource("dynamodb").Table("shifty-history")

    # 3-2. 通話の状態の知らせ（出なかった・話し中など）は別の処理へ（2026-12-07）
    if query.get("kind") == "status":
        return handle_call_status(history_table, notify, params, event_id, attempt_id)

    digits = params.get("Digits", "")

    # 4. 9（聞き直し）や知らないボタン → 保存せずに要約をもう一度読む
    if digits not in phone.BUTTON_RESULTS:
        summary = find_call_summary(history_table, event_id, attempt_id)
        return http_response(200, phone.build_twiml(
            summary, notify["callback_url"], event_id, attempt_id, language))

    # 5. 1・2・無応答 → 担当者の返事を新しい履歴として保存（既存の記録には触れない）
    #    同じ通話の回答が再送されても 1 件だけ（通話 ID ごとに 1 回の印、2026-12-07）
    decision, replies = phone.BUTTON_RESULTS[digits]
    reply = http_response(200, phone.reply_twiml(
        replies.get(language, replies["ja-JP"]), language))
    call_sid = params.get("CallSid", "")
    item = new_record(event_id, "assignee", decision, attempt_id)
    item["digits"] = digits
    corrects = None
    if call_sid:
        item["call_sid"] = call_sid
        # ボタンの処理が遅れている間に「通話終了」が先に届き、「入力前に終了」と共有済みなら、
        # この回答で訂正する。どの記録を訂正したかも残す（2 回目のレビュー）
        earlier = find_once(history_table, f"status#{call_sid}")
        if earlier and earlier.get("decision") == "ASSIGNEE_HUNG_UP":
            corrects = earlier["decision"]
            item["corrects_attempt_id"] = earlier.get("record_attempt_id")
        if not save_once(history_table, f"answer#{call_sid}", item):
            print(f"duplicate answer skipped: event_id={event_id}")
            return reply
    else:
        save_record(history_table, item)

    # 6. オペレーターにも担当者の回答を共有（失敗したら再送に回し、電話の返事は返す）
    share_answer(event_id, attempt_id, decision, notify["slack_mode"], corrects)
    return reply


# 通話の最終状態（Twilio の StatusCallback）を記録する（2026-12-07）
# - busy / no-answer / failed / canceled → 担当者に届かなかったので記録して Slack で知らせる
# - completed で、ボタンの回答がない → 案内の途中で切れたとして記録
#   （回答が後から届いたら、回答の側で訂正する）
# - completed で、ボタンの回答がある → 回答の記録で十分なので何もしない
def handle_call_status(history_table, notify, params, event_id, attempt_id):
    call_status = params.get("CallStatus", "")
    call_sid = params.get("CallSid", "")
    ok = http_response(200, "", "text/plain")

    if call_status == "completed":
        # 回答の「1 回だけ」の印を直接引く → 履歴が何ページあっても見落とさない
        if find_once(history_table, f"answer#{call_sid}"):
            return ok
        decision = "ASSIGNEE_HUNG_UP"
    elif call_status in phone.CALL_STATUS_RESULTS:
        decision = phone.CALL_STATUS_RESULTS[call_status]
    else:
        return ok

    item = new_record(event_id, "twilio", decision, attempt_id)
    item["call_status"] = call_status
    if call_sid:
        item["call_sid"] = call_sid
        if not save_once(history_table, f"status#{call_sid}", item):
            return ok
    else:
        save_record(history_table, item)
    share_answer(event_id, attempt_id, decision, notify["slack_mode"])
    return ok


def share_answer(event_id, related_attempt_id, decision, slack_mode, corrects=None):
    if slack_mode == "off":
        return
    result = deliver(slack.build_answer_message(event_id, decision, corrects),
                     event_id, related_attempt_id, slack_mode)
    print(f"answer shared: {result['status']}")


# ---------- Slack への知らせと再送（2 回目のレビュー） ----------
# Slack に送れなかった知らせは、この関数自身を非同期で呼び出して再送する。
# 非同期の呼び出しは、失敗すると Lambda が 2 回まで再試行し、それでもだめなら
# DLQ に残り、エラー通知のメールが届く（アラームの取りこぼし防止と同じ仕組みを使う）
NOTICE_KEY = "shifty_notice"


# 送れたら Slack の結果、送れなければ {"status": SLACK_QUEUED（再送待ち）/ SLACK_FAILED, "error": ...}
def deliver(text, event_id, attempt_id, slack_mode, with_button=True):
    target = {"event_id": event_id, "attempt_id": attempt_id}
    try:
        return slack.send(text, target, slack_mode, with_button)
    except Exception as error:
        detail = str(error)[:200]
        print(f"slack send failed: {detail}")
    notice = dict(target, text=text, with_button=with_button)
    try:
        queue_notice(notice)
        return {"status": "SLACK_QUEUED", "error": detail, "text": text}
    except Exception as error:
        # 再送の予約もできなかった（Lambda の呼び出し権限がないなど）
        print(f"[ERROR] slack resend could not be queued: {type(error).__name__}")
        return {"status": "SLACK_FAILED", "error": detail, "text": text}


def queue_notice(notice):
    boto3.client("lambda").invoke(
        FunctionName=os.environ["AWS_LAMBDA_FUNCTION_NAME"],
        InvocationType="Event",
        Payload=json.dumps({NOTICE_KEY: notice}, ensure_ascii=False).encode("utf-8"),
    )


# 再送の呼び出し: Slack に送るだけ（判断・電話・冪等性の印はやり直さない）
# 送れなければエラーにする → Lambda の再試行 → DLQ・エラー通知メール
def send_notice(notice):
    slack_mode = read_notify_settings()["slack_mode"]
    if slack_mode == "off":
        return {"notice": "SKIPPED", "event_id": notice.get("event_id")}
    result = slack.send(notice["text"],
                        {"event_id": notice["event_id"], "attempt_id": notice["attempt_id"]},
                        slack_mode, notice.get("with_button", True))
    print(f"notice resent: {result['status']}")
    return {"notice": result["status"], "event_id": notice["event_id"]}


# 新しい履歴の1行（キーは時刻から始まるので、照会すると時刻順に並ぶ）
def new_record(event_id, actor, decision, related_attempt_id):
    processed_at = datetime.now(timezone.utc).isoformat()
    return {
        "event_id": event_id,
        "attempt_id": f"{processed_at}#{uuid4()}",
        "processed_at": processed_at,
        "actor": actor,
        "decision": decision,
        "related_attempt_id": related_attempt_id,
    }


def save_record(history_table, item):
    history_table.put_item(
        Item=item,
        ConditionExpression=(
            "attribute_not_exists(event_id) "
            "AND attribute_not_exists(attempt_id)"
        )
    )


NEW_ITEM_ONLY = "attribute_not_exists(event_id) AND attribute_not_exists(attempt_id)"


# 「1 回だけ」の印と記録を、1 つのトランザクションで保存する（2 回目のレビュー）
# → 両方保存されるか、どちらも保存されないか。印だけ残って記録が消えることがない
# 保存できたら True、印がすでにある（重複）なら False
# 印は "once#..." という別のキーに置くので、アラーム履歴の照会には混ざらない。
# 重複の判定（印）と、履歴の並び順（時刻から始まるキー）を分けるための仕組み（2026-12-07）
def save_once(history_table, key, item):
    marker = {
        "event_id": f"once#{key}",
        "attempt_id": "CLAIMED",
        "actor": "shifty-dedupe",
        "stamped_at": item["processed_at"],
        "alarm_event_id": item["event_id"],
        # 印から、どの記録か・どんな結果だったかがわかるようにする（訂正で使う）
        "record_attempt_id": item["attempt_id"],
        "decision": item["decision"],
    }
    try:
        history_table.meta.client.transact_write_items(TransactItems=[
            {"Put": {"TableName": history_table.name, "Item": marker,
                     "ConditionExpression": NEW_ITEM_ONLY}},
            {"Put": {"TableName": history_table.name, "Item": item,
                     "ConditionExpression": NEW_ITEM_ONLY}},
        ])
        return True
    except Exception as error:
        if is_marker_taken(error):
            return False
        raise


# トランザクションが「1 つ目（印）がすでにある」ために取り消されたか
def is_marker_taken(error):
    response = getattr(error, "response", None) or {}
    if response.get("Error", {}).get("Code") != "TransactionCanceledException":
        return False
    reasons = response.get("CancellationReasons") or []
    if reasons:
        return (reasons[0] or {}).get("Code") == "ConditionalCheckFailed"
    return "[ConditionalCheckFailed" in response.get("Error", {}).get("Message", "")


# 「1 回だけ」の印を引く（なければ None）。印はキーが決まっているので 1 件だけ読む
def find_once(history_table, key):
    items = history_table.query(
        KeyConditionExpression=Key("event_id").eq(f"once#{key}"),
        ConsistentRead=True
    )["Items"]
    return items[0] if items else None


# アラーム 1 件の履歴を最後のページまで読む（DynamoDB は 1MB ごとにページを区切る）
def query_items(history_table, event_id, newest_first=False):
    start = None
    while True:
        params = {"KeyConditionExpression": Key("event_id").eq(event_id),
                  "ScanIndexForward": not newest_first,
                  "ConsistentRead": True}
        if start:
            params["ExclusiveStartKey"] = start
        response = history_table.query(**params)
        yield from response["Items"]
        start = response.get("LastEvaluatedKey")
        if not start:
            return


# 更新前の形式（キーが「元の処理番号#done」）で保存された完了報告があるか（2 回目のレビュー）
# 古い記録には新しい「1 回だけ」の印がないため、キーで直接確かめる
def has_old_done(history_table, event_id, related):
    return bool(history_table.query(
        KeyConditionExpression=(Key("event_id").eq(event_id)
                                & Key("attempt_id").eq(f"{related}#done")),
        ConsistentRead=True
    )["Items"])


# ---------- オペレーターの「対応完了」（関数URL を Slack が呼ぶ、2026-12-07） ----------

def handle_slack_action(event):
    notify = read_notify_settings()
    headers = event.get("headers") or {}

    # 1. Slack が送った本文（base64 で来ることもある）
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode("utf-8")

    # 2. 本物の Slack か署名と時刻で確認。違えば何も保存せずに拒否
    if not slack.verify_request(
            body, headers.get("x-slack-request-timestamp", ""),
            headers.get("x-slack-signature", ""),
            phone.get_setting("SLACK_SIGNING_SECRET")):
        return http_response(403, "forbidden", "text/plain")

    # 3. ボタンの値から、どのアラームのどの処理への報告かを読む
    try:
        payload = json.loads(dict(urllib.parse.parse_qsl(body))["payload"])
        action = payload["actions"][0]
        target = json.loads(action["value"])
        event_id, related = target["event_id"], target["attempt_id"]
    except (KeyError, IndexError, TypeError, ValueError):
        return http_response(400, "bad payload", "text/plain")
    if action.get("action_id") != slack.DONE_ACTION_ID:
        return http_response(400, "unknown action", "text/plain")

    # 名前はメールアドレスの一部のことがあるので保存も表示もしない。
    # ID だけ残し、表示は Slack のメンション（<@ID>）に任せる（2026-12-07）
    user_id = (payload.get("user") or {}).get("id", "")

    # 4. 完了の記録を新しい履歴として保存。2回押されても（2人が押しても）記録は1つだけ
    #    以前はキーを「元の処理番号#done」に固定していたが、照会したとき時刻順に並ばなかった
    #    → 重複の判定は「1 回だけ」の印で行い、記録のキーは時刻から始める（2026-12-07）
    #    印と記録は 1 つのトランザクションで保存し、古い形式の記録も確かめる（2 回目のレビュー）
    history_table = boto3.resource("dynamodb").Table("shifty-history")
    item = new_record(event_id, "operator", "OPERATOR_DONE", related)
    item["slack_user_id"] = user_id
    if (not has_old_done(history_table, event_id, related)
            and save_once(history_table, f"done#{event_id}#{related}", item)):
        message = f":white_check_mark: <@{user_id}> さんが対応完了を報告しました（event_id: {event_id}）"
    else:
        message = f"この対応完了はすでに記録されています（event_id: {event_id}）"

    # 5. チャンネルに結果を返す（失敗しても記録は保存済み）
    if notify["slack_mode"] == "live" and payload.get("response_url"):
        try:
            slack.reply(payload["response_url"], message)
        except Exception as error:
            print(f"slack reply failed: {str(error)[:200]}")

    return http_response(200, "", "text/plain")


# 聞き直し用: この処理について作った電話の要約を履歴から探す（次のページも読む）
def find_call_summary(history_table, event_id, attempt_id):
    for item in query_items(history_table, event_id, newest_first=True):
        if (item.get("actor") == "shifty-caller"
                and item.get("related_attempt_id") == attempt_id):
            return item.get("summary", "")
    return "要約が見つかりません。"


# 要求の種類によって、照会か判断・保存かに分ける
def lambda_handler(event, context):
    # インターネット上の宛先（関数URL）から来た要求はボタン結果の処理だけ
    # → 外部からアラームの保存や履歴の照会はできない
    if "http" in (event.get("requestContext") or {}):
        # Slack の署名ヘッダーがあれば Slack のボタン、なければ Twilio の電話のボタン
        if "x-slack-signature" in (event.get("headers") or {}):
            return handle_slack_action(event)
        return handle_button(event)

    # Slack の再送（この関数が自分を非同期で呼んだもの。IAM の権限がないと呼べない）
    if NOTICE_KEY in event:
        return send_notice(event[NOTICE_KEY])

    action = event.get("action")

    if action == "get_history":
        return get_history(event)

    if action == "find_similar":
        return find_similar(event)

    # 照会要求の打ち間違いが判断・保存に流れて履歴ができないように防ぐ
    if action is not None:
        raise ValueError(f"不明な action です: {action}")

    # 要求番号があれば（＝AWS 上で実行）、再試行が来ても1回だけ処理
    request_id = getattr(context, "aws_request_id", None)
    if request_id:
        return run_once(request_id, event)

    return decide_and_save(event)


# ---------- 冪等性: 同じ要求は1回だけ ----------
# 非同期の再試行は同じ要求番号（aws_request_id）で再び来る。
# 処理の前に「開始」の印、終わったら「完了」の印を付ける（どちらも上書き禁止）。
# 印のキーは "request#要求番号" なので、アラーム履歴の照会や類似アラーム検索には混ざらない。

def is_conditional_failure(error):
    # 上書き禁止の条件に引っかかって保存が拒否されたエラーか
    code = (getattr(error, "response", None) or {}).get("Error", {}).get("Code")
    return code == "ConditionalCheckFailedException"


def put_stamp(table, request_id, step, event):
    table.put_item(
        Item={
            "event_id": f"request#{request_id}",
            "attempt_id": step,
            "actor": "shifty-idempotency",
            "stamped_at": datetime.now(timezone.utc).isoformat(),
            "alarm_event_id": (event.get("alarm") or {}).get("event_id"),
        },
        ConditionExpression=(
            "attribute_not_exists(event_id) "
            "AND attribute_not_exists(attempt_id)"
        )
    )


def run_once(request_id, event):
    table = boto3.resource("dynamodb").Table("shifty-history")

    # 1. 開始の印。すでにあれば再試行で来た要求
    try:
        put_stamp(table, request_id, "START", event)
    except Exception as error:
        if not is_conditional_failure(error):
            raise
        stamps = table.query(
            KeyConditionExpression=Key("event_id").eq(f"request#{request_id}"),
            ConsistentRead=True
        )["Items"]
        # 1-1. 完了の印もある → すでに終わった要求。何もしない（電話の重複を防ぐ）
        if any(s["attempt_id"] == "DONE" for s in stamps):
            print(f"duplicate request skipped: {request_id}")
            return {"duplicate": True, "request_id": request_id}
        # 1-1-2. 電話に失敗した要求 → かけ直すと二重になるかもしれないので、人が判断（DLQ）
        if any(s["attempt_id"] == "FAILED" for s in stamps):
            raise RuntimeError(
                f"要求 {request_id} は電話に失敗した要求です。"
                "自動ではかけ直しません（DLQ と履歴の CALL_FAILED を確認）。"
            ) from None
        # 1-2. 開始だけある → 前回は途中で止まった。電話が出たかわからないので
        #      自動ではやり直さずにエラー → 再試行を使い切った後、DLQ で人が判断
        raise RuntimeError(
            f"要求 {request_id} の前回の処理が途中で止まっています。"
            "電話の重複を防ぐため、自動では再処理しません（DLQ を確認）。"
        ) from None

    # 2. 本来の処理（判断・保存・電話）。電話の失敗は「失敗」の印を付けてからエラーにする
    try:
        result = decide_and_save(event)
    except CallFailed:
        put_stamp(table, request_id, "FAILED", event)
        raise

    # 3. 完了の印
    put_stamp(table, request_id, "DONE", event)
    return result
