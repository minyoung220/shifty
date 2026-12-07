# lambda_function.py のローカル検証
# AWS に接続しないように、boto3 の代わりに偽の DynamoDB を差し込んで実行する。
# 実行: プロジェクトのフォルダで  python -m unittest discover -s tests -v

import sys
import types
import unittest
from pathlib import Path


# ---------- 偽の DynamoDB ----------

class FakeCondition:
    # Key("a").eq(1) & Key("b").eq(2) のように条件をつなげられる（本物と同じ書き方）
    def __init__(self, parts):
        self.parts = parts

    def __and__(self, other):
        return FakeCondition(self.parts + other.parts)


class FakeKey:
    def __init__(self, name):
        self.name = name

    def eq(self, value):
        return FakeCondition([(self.name, value)])


class ConditionalCheckFailed(Exception):
    # 本物の boto3 のエラーのように response の中にエラーコードを入れる
    response = {"Error": {"Code": "ConditionalCheckFailedException"}}


class TransactionCanceled(Exception):
    # 本物と同じく、どの操作が条件に引っかかったかを CancellationReasons に入れる
    def __init__(self, codes):
        super().__init__("Transaction cancelled [" + ", ".join(codes) + "]")
        self.response = {
            "Error": {"Code": "TransactionCanceledException", "Message": str(self)},
            "CancellationReasons": [{"Code": code} for code in codes],
        }


class FakeDynamoClient:
    """table.meta.client の偽物。トランザクション（全部保存するか、何も保存しないか）"""

    def __init__(self, table):
        self.table = table

    def transact_write_items(self, TransactItems):
        table = self.table
        puts = [op["Put"] for op in TransactItems]
        assert all(p["TableName"] == table.name for p in puts)
        assert all(p.get("ConditionExpression") for p in puts)
        table.check_failure([p["Item"] for p in puts])
        codes = ["ConditionalCheckFailed" if table.exists(p["Item"]) else "None"
                 for p in puts]
        if any(code != "None" for code in codes):
            raise TransactionCanceled(codes)
        for p in puts:
            table.items.append(dict(p["Item"]))


class FakeTable:
    def __init__(self, name, partition_key, sort_key=None):
        self.name = name
        self.partition_key = partition_key
        self.sort_key = sort_key
        self.items = []
        self.query_calls = []
        self.put_calls = 0
        self.meta = types.SimpleNamespace(client=FakeDynamoClient(self))
        # 1 ページに返す最大件数（本物は 1MB ごとに区切る。テストで小さくして再現する）
        self.page_size = None
        # この条件に合う項目を書こうとしたら 1 回だけ失敗する（一時的な障害の再現）
        self.fail_on = None

    def scan(self, **kwargs):
        raise AssertionError("Scan を使ってはいけません。")

    def exists(self, item):
        return any(old[self.partition_key] == item[self.partition_key]
                   and old[self.sort_key] == item[self.sort_key]
                   for old in self.items)

    def check_failure(self, items):
        if self.fail_on and any(self.fail_on(i) for i in items):
            self.fail_on = None
            raise RuntimeError("DynamoDB に一時的に書き込めませんでした")

    def put_item(self, Item, ConditionExpression=None):
        self.put_calls += 1
        self.check_failure([Item])
        if ConditionExpression and self.exists(Item):
            raise ConditionalCheckFailed("すでにある記録")
        self.items.append(dict(Item))

    def query(self, KeyConditionExpression, Limit=None,
              ScanIndexForward=True, ConsistentRead=False,
              ExclusiveStartKey=None, IndexName=None):
        self.query_calls.append({
            "Limit": Limit,
            "ScanIndexForward": ScanIndexForward,
            "ExclusiveStartKey": ExclusiveStartKey,
            "IndexName": IndexName,
        })
        if IndexName is not None:
            return self.query_index(
                IndexName, KeyConditionExpression, Limit,
                ScanIndexForward, ConsistentRead, ExclusiveStartKey)

        (key_name, key_value), *sort_conditions = KeyConditionExpression.parts
        assert key_name == self.partition_key

        rows = [i for i in self.items if i[key_name] == key_value]
        for name, value in sort_conditions:
            assert name == self.sort_key
            rows = [r for r in rows if r[name] == value]
        if self.page_size and (Limit is None or Limit > self.page_size):
            Limit = self.page_size
        if self.sort_key:
            rows.sort(key=lambda i: i[self.sort_key],
                      reverse=not ScanIndexForward)

        # 前のページの最後の項目の「次」から
        if ExclusiveStartKey:
            start = ExclusiveStartKey[self.sort_key]
            if ScanIndexForward:
                rows = [r for r in rows if r[self.sort_key] > start]
            else:
                rows = [r for r in rows if r[self.sort_key] < start]

        result = {"Items": rows}

        # 本物の DynamoDB のように、Limit に達すると残りがなくても
        # LastEvaluatedKey を返すことがある
        if Limit is not None and len(rows) >= Limit:
            page = rows[:Limit]
            last = page[-1]
            result = {
                "Items": page,
                "LastEvaluatedKey": {
                    self.partition_key: last[self.partition_key],
                    self.sort_key: last[self.sort_key],
                },
            }
        return result

    # 索引（GSI）search_key-index: パーティション search_key、ソート processed_at
    # 検索キーのない項目は索引に入らない（本物の GSI と同じ）
    def query_index(self, index_name, condition, limit,
                    forward, consistent, start_key):
        assert index_name == "search_key-index"
        if consistent:
            raise AssertionError("GSI は ConsistentRead に対応していません。")
        (key_name, key_value), = condition.parts
        assert key_name == "search_key"

        def order(item):
            return (item["processed_at"], item["event_id"], item["attempt_id"])

        rows = [i for i in self.items if i.get("search_key") == key_value]
        rows.sort(key=order, reverse=not forward)

        if start_key:
            start = order(start_key)
            if forward:
                rows = [r for r in rows if order(r) > start]
            else:
                rows = [r for r in rows if order(r) < start]

        if limit is not None and len(rows) >= limit:
            page = rows[:limit]
            last = page[-1]
            return {
                "Items": page,
                "LastEvaluatedKey": {
                    "search_key": last["search_key"],
                    "processed_at": last["processed_at"],
                    "event_id": last["event_id"],
                    "attempt_id": last["attempt_id"],
                },
            }
        return {"Items": rows}


class FakeResource:
    def __init__(self):
        self.tables = {
            "sherpa-rules": FakeTable("sherpa-rules", "target", "keyword"),
            "shifty-history": FakeTable(
                "shifty-history", "event_id", "attempt_id"),
        }
        self.opened = []

    def Table(self, name):
        self.opened.append(name)
        return self.tables[name]


CURRENT = {"resource": None}

fake_boto3 = types.ModuleType("boto3")
fake_boto3.resource = lambda service: CURRENT["resource"]
fake_dynamodb = types.ModuleType("boto3.dynamodb")
fake_conditions = types.ModuleType("boto3.dynamodb.conditions")
fake_conditions.Key = FakeKey
sys.modules["boto3"] = fake_boto3
sys.modules["boto3.dynamodb"] = fake_dynamodb
sys.modules["boto3.dynamodb.conditions"] = fake_conditions

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import lambda_function  # noqa: E402


# ---------- 共通の準備 ----------

RULE = {
    "target": "test-db-01",
    "keyword": "suspend down",
    "action": "静観",
    "valid_from": "2026-11-26T22:00:00+09:00",
    "valid_until": "2026-11-26T23:00:00+09:00",
}


def alarm_event(event_id, message="DBサーバー suspend down",
                occurred_at="2026-11-26T22:59:00+09:00",
                target="test-db-01"):
    return {"alarm": {
        "event_id": event_id,
        "target": target,
        "severity": "moderate",
        "message": message,
        "occurred_at": occurred_at,
    }}


class BaseCase(unittest.TestCase):
    def setUp(self):
        self.db = FakeResource()
        CURRENT["resource"] = self.db
        self.rules = self.db.tables["sherpa-rules"]
        self.history = self.db.tables["shifty-history"]
        self.rules.items.append(dict(RULE))

    def run_handler(self, event):
        return lambda_function.lambda_handler(event, None)


# ---------- 既存の機能: 判断・保存（回帰の確認） ----------

class DecideAndSaveTests(BaseCase):
    def test_1_match_saves_history(self):
        result = self.run_handler(alarm_event("e-1"))
        self.assertEqual(result["decision"], "RULE_MATCHED")
        self.assertTrue(result["history_saved"])
        self.assertEqual(len(self.history.items), 1)
        saved = self.history.items[0]
        self.assertEqual(saved["alarm"]["message"], "DBサーバー suspend down")
        self.assertEqual(saved["matched_rules"][0]["action"], "静観")

    def test_2_message_mismatch_saves_history(self):
        result = self.run_handler(
            alarm_event("e-2", message="DBサーバー connection failed"))
        self.assertEqual(result["decision"], "NO_APPLICABLE_RULE")
        self.assertEqual(len(self.history.items), 1)

    def test_3_same_event_twice_keeps_two(self):
        first = self.run_handler(alarm_event("e-3"))
        second = self.run_handler(alarm_event("e-3"))
        self.assertNotEqual(first["attempt_id"], second["attempt_id"])
        self.assertEqual(len(self.history.items), 2)

    def test_4_end_time_excluded(self):
        result = self.run_handler(
            alarm_event("e-4", occurred_at="2026-11-26T23:00:00+09:00"))
        self.assertEqual(result["decision"], "NO_APPLICABLE_RULE")
        self.assertEqual(len(self.history.items), 1)


# ---------- 機能: アラーム番号で履歴を照会 ----------

class GetHistoryTests(BaseCase):
    def seed(self, event_id, attempt_ids):
        for attempt_id in attempt_ids:
            self.history.items.append({
                "event_id": event_id,
                "attempt_id": attempt_id,
                "decision": "RULE_MATCHED",
            })

    def test_5_lookup_reads_only_and_saves_nothing(self):
        self.seed("e-5", ["2026-11-30T01:00:00+00:00#a",
                          "2026-11-30T02:00:00+00:00#b"])
        self.seed("other", ["2026-11-30T03:00:00+00:00#c"])
        before = len(self.history.items)

        result = self.run_handler(
            {"action": "get_history", "event_id": "e-5"})

        self.assertEqual(result["count"], 2)
        self.assertFalse(result["history_saved"])
        self.assertIsNone(result["next_token"])
        # ほかのアラームの履歴は混ざらない
        self.assertTrue(all(i["event_id"] == "e-5" for i in result["items"]))
        # 最新の処理が先
        self.assertEqual(result["items"][0]["attempt_id"],
                         "2026-11-30T02:00:00+00:00#b")
        # 保存0回、指示テーブルは開かない
        self.assertEqual(self.history.put_calls, 0)
        self.assertEqual(len(self.history.items), before)
        self.assertEqual(self.db.opened, ["shifty-history"])
        # 既定の照会件数 10
        self.assertEqual(self.history.query_calls[0]["Limit"], 10)

    def test_6_pagination_reads_all_without_duplicates(self):
        ids = [f"2026-11-30T0{n}:00:00+00:00#x{n}" for n in range(1, 4)]
        self.seed("e-6", ids)

        seen = []
        token = None
        pages = 0
        while True:
            event = {"action": "get_history", "event_id": "e-6", "limit": 1}
            if token:
                event["next_token"] = token
            result = self.run_handler(event)
            pages += 1
            seen.extend(i["attempt_id"] for i in result["items"])
            token = result["next_token"]
            if not token:
                break
            self.assertLess(pages, 10, "ページが終わらない")

        self.assertEqual(sorted(seen), sorted(ids))
        self.assertEqual(len(seen), len(set(seen)))
        self.assertEqual(seen, sorted(ids, reverse=True))
        self.assertEqual(self.history.put_calls, 0)

    def test_7_unknown_event_returns_empty(self):
        result = self.run_handler(
            {"action": "get_history", "event_id": "no-such-event"})
        self.assertEqual(result["count"], 0)
        self.assertEqual(result["items"], [])
        self.assertIsNone(result["next_token"])

    def test_8_bad_input_is_rejected_before_query(self):
        bad_events = [
            {"action": "get_history"},
            {"action": "get_history", "event_id": ""},
            {"action": "get_history", "event_id": "e", "limit": 0},
            {"action": "get_history", "event_id": "e", "limit": 51},
            {"action": "get_history", "event_id": "e", "limit": "10"},
            {"action": "get_history", "event_id": "e", "limit": True},
        ]
        for event in bad_events:
            with self.subTest(event=event):
                with self.assertRaises(ValueError):
                    self.run_handler(event)
        self.assertEqual(self.history.query_calls, [])

    def test_9_max_limit_50_allowed(self):
        result = self.run_handler(
            {"action": "get_history", "event_id": "e", "limit": 50})
        self.assertEqual(result["count"], 0)
        self.assertEqual(self.history.query_calls[0]["Limit"], 50)


# ---------- 機能: 検索キーを作る（② 識別子 ＋ ④ 予備の文） ----------

MAIL = "test-mail-01"


def key_of(message, target=MAIL):
    return lambda_function.make_search_key(
        {"target": target, "message": message})


class SearchKeyTests(unittest.TestCase):
    def test_10_id_is_extracted(self):
        self.assertEqual(
            key_of("jp1 job testjob231 遅延メール送信JOBが異常終了しました。 9:00"),
            "id:testjob231")

    def test_11_id_case_and_japanese_same_key(self):
        variants = [
            "JOB testjob231 異常終了",
            "Job: TESTJOB231 異常終了",
            "ジョブ testjob231 が異常終了しました",
            "ジョブ：testjob231 異常終了",
        ]
        for message in variants:
            with self.subTest(message=message):
                self.assertEqual(key_of(message), "id:testjob231")

    def test_12_same_id_different_numbers_same_key(self):
        self.assertEqual(key_of("job testjob231 ディスク 91% 12:21"),
                         key_of("job testjob231 ディスク 93% 13:05"))

    def test_13_no_id_uses_message_without_time(self):
        self.assertEqual(key_of("DBサーバー suspend down · 12:21", "test-db-01"),
                         "msg:test-db-01|DBサーバー suspend down")

    def test_14_no_id_percent_normalized(self):
        a = key_of("ディスク使用率 91% 超過 9:00")
        b = key_of("ディスク使用率 93.5 % 超過 10:30:15")
        self.assertEqual(a, b)
        self.assertEqual(a, f"msg:{MAIL}|ディスク使用率 N% 超過")

    def test_15_words_like_job_are_not_ids(self):
        # "JOBが"（文字が続く）、"jobnet"（空白なし）は識別子ではない
        self.assertTrue(key_of("JOBが異常終了しました").startswith("msg:"))
        self.assertTrue(key_of("jobnet abc123 遅延").startswith("msg:"))

    def test_16_same_message_other_host_is_different(self):
        self.assertNotEqual(key_of("suspend down", "db-01"),
                            key_of("suspend down", "db-02"))

    def test_17_long_message_is_cut(self):
        key = key_of("あ" * 1000)
        self.assertEqual(len(key), len(f"msg:{MAIL}|") + 300)


# ---------- 機能: 類似アラーム検索 ----------

class FindSimilarTests(BaseCase):
    def save(self, event_id, message, target=MAIL):
        return self.run_handler(alarm_event(event_id, message, target=target))

    def find(self, message, target=MAIL, **extra):
        event = {"action": "find_similar",
                 "alarm": {"target": target, "message": message}}
        event.update(extra)
        return self.run_handler(event)

    def test_18_saved_history_has_search_key(self):
        result = self.save("e-18", "job testjob231 異常終了 9:00")
        self.assertEqual(result["search_key"], "id:testjob231")
        self.assertEqual(self.history.items[0]["search_key"], "id:testjob231")

    def test_19_finds_other_alarms_with_same_id(self):
        self.save("e-a", "job testjob231 ディスク 91% 9:00")
        self.save("e-b", "job testjob231 ディスク 93% 10:00")
        self.save("e-c", "job zzz999 異常終了 11:00")
        puts_before = self.history.put_calls

        result = self.find("JOB TESTJOB231 遅延メール送信 異常終了 12:00")

        self.assertEqual(result["search_key"], "id:testjob231")
        self.assertEqual(result["count"], 2)
        # アラーム番号が違っても一緒に見つける、最新が先
        self.assertEqual([i["event_id"] for i in result["items"]],
                         ["e-b", "e-a"])
        # 照会だけで保存しない、指示テーブルは開かない
        self.assertFalse(result["history_saved"])
        self.assertEqual(self.history.put_calls, puts_before)
        self.assertEqual(self.history.query_calls[-1]["IndexName"],
                         "search_key-index")

    def test_20_no_id_alarm_found_by_message(self):
        self.save("e-d", "DBサーバー suspend down · 12:21", target="test-db-01")
        result = self.find("DBサーバー suspend down · 23:59", target="test-db-01")
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["items"][0]["event_id"], "e-d")

    def test_21_pagination_over_index(self):
        for n in range(3):
            self.save(f"e-p{n}", f"job pagejob1 遅延 {n}:00")

        seen, token, pages = [], None, 0
        while True:
            extra = {"limit": 1}
            if token:
                extra["next_token"] = token
            result = self.find("job pagejob1", **extra)
            seen.extend(i["event_id"] for i in result["items"])
            token = result["next_token"]
            pages += 1
            if not token:
                break
            self.assertLess(pages, 10, "ページが終わらない")

        self.assertEqual(seen, ["e-p2", "e-p1", "e-p0"])

    def test_22_token_from_other_search_is_rejected(self):
        self.save("e-x1", "job aaa111 遅延")
        self.save("e-x2", "job aaa111 遅延")
        token = self.find("job aaa111", limit=1)["next_token"]
        self.assertIsNotNone(token)
        with self.assertRaises(ValueError):
            self.find("job bbb222", next_token=token)
        with self.assertRaises(ValueError):
            self.find("job aaa111", next_token="でたらめ")

    def test_23_unknown_returns_empty(self):
        result = self.find("job neverseen1 異常終了")
        self.assertEqual(result["count"], 0)
        self.assertIsNone(result["next_token"])

    def test_24_bad_input_rejected(self):
        bad = [
            {"action": "find_similar"},
            {"action": "find_similar", "alarm": {"target": MAIL}},
            {"action": "find_similar", "alarm": {"message": "job abc123"}},
            {"action": "find_similar",
             "alarm": {"target": MAIL, "message": "job abc123"}, "limit": 0},
        ]
        for event in bad:
            with self.subTest(event=event):
                with self.assertRaises(ValueError):
                    self.run_handler(event)

    def test_25_unknown_action_does_not_save(self):
        event = alarm_event("e-typo")
        event["action"] = "find_similer"   # 打ち間違い
        with self.assertRaises(ValueError):
            self.run_handler(event)
        self.assertEqual(self.history.put_calls, 0)


# ---------- 機能: AI 要約 ＋ 担当者への電話 ----------
# 本物の AI・本物の電話は使わない。偽の anthropic モジュールと偽の urlopen を差し込む。

import io  # noqa: E402
import json as _json  # noqa: E402
import os  # noqa: E402
from unittest import mock  # noqa: E402

import phone  # noqa: E402


class FakeAI:
    """偽の Claude。受け取った要求を覚え、決まった答えかエラーを返す。"""
    calls = []
    reply = "テスト要約です。"
    fail = None

    def __init__(self, **kwargs):
        self.client_args = kwargs
        self.messages = self

    def create(self, **kwargs):
        FakeAI.calls.append(kwargs)
        if FakeAI.fail:
            raise FakeAI.fail
        block = types.SimpleNamespace(type="text", text=FakeAI.reply)
        return types.SimpleNamespace(stop_reason="end_turn", content=[block])


fake_anthropic = types.ModuleType("anthropic")
fake_anthropic.AnthropicBedrock = FakeAI
sys.modules["anthropic"] = fake_anthropic


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


LIVE_ENV = {
    "NOTIFY_MODE": "live",
    "CALLBACK_URL": "https://callback.example/shifty",
    "TWILIO_ACCOUNT_SID": "ACtest",
    "TWILIO_AUTH_TOKEN": "token-test",
    "TWILIO_FROM_NUMBER": "+15550000000",
    "ONCALL_PHONE_NUMBER": "+819000000000",
}

CONTACT_RULE = dict(RULE, keyword="disk full", action="担当者に連絡")


class CallFlowTests(BaseCase):
    def setUp(self):
        super().setUp()
        FakeAI.calls = []
        FakeAI.reply = "テスト要約です。"
        FakeAI.fail = None

    def run_with_env(self, env, event):
        with mock.patch.dict(os.environ, env, clear=False):
            return self.run_handler(event)

    def call_items(self):
        return [i for i in self.history.items if i["actor"] == "shifty-caller"]

    def test_26_off_by_default_no_call(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NOTIFY_MODE", None)
            result = self.run_handler(alarm_event("c-26", message="unknown"))
        self.assertNotIn("call", result)
        self.assertEqual(len(self.history.items), 1)
        self.assertEqual(FakeAI.calls, [])

    def test_27_when_to_call(self):
        self.assertTrue(phone.should_call("NO_APPLICABLE_RULE", []))
        self.assertFalse(phone.should_call("RULE_MATCHED", [{"action": "静観"}]))
        self.assertTrue(phone.should_call("RULE_MATCHED", [{"action": "담당자 연락"}]))  # 韓国語の指示にも対応
        self.assertTrue(phone.should_call("RULE_MATCHED", [{"action": "担当者に連絡"}]))

    def test_28_dry_run_no_rule_makes_call_record(self):
        result = self.run_with_env(
            {"NOTIFY_MODE": "dry_run"}, alarm_event("c-28", message="unknown"))
        call = result["call"]
        self.assertEqual(call["status"], "CALL_DRY_RUN")
        self.assertEqual(call["summary"], "テスト要約です。")
        self.assertEqual(call["summary_source"], "ai")
        self.assertIn('<Gather numDigits="1"', call["twiml"])
        self.assertIn("event_id=c-28", call["twiml"])
        # 判断の記録1 ＋ 電話の記録1。電話の記録には検索キーがないので類似アラーム検索に混ざらない
        self.assertEqual(len(self.history.items), 2)
        saved = self.call_items()[0]
        self.assertNotIn("search_key", saved)
        self.assertEqual(saved["related_attempt_id"], result["attempt_id"])

    def test_29_matched_quiet_rule_no_call(self):
        result = self.run_with_env(
            {"NOTIFY_MODE": "dry_run"}, alarm_event("c-29"))
        self.assertEqual(result["decision"], "RULE_MATCHED")
        self.assertNotIn("call", result)
        self.assertEqual(len(self.history.items), 1)

    def test_30_contact_rule_calls(self):
        self.rules.items.append(dict(CONTACT_RULE))
        result = self.run_with_env(
            {"NOTIFY_MODE": "dry_run"},
            alarm_event("c-30", message="DB disk full"))
        self.assertEqual(result["decision"], "RULE_MATCHED")
        self.assertEqual(result["call"]["status"], "CALL_DRY_RUN")

    def test_31_ai_failure_uses_fallback_and_still_calls(self):
        FakeAI.fail = TimeoutError("slow")
        result = self.run_with_env(
            {"NOTIFY_MODE": "dry_run"}, alarm_event("c-31", message="unknown"))
        call = result["call"]
        self.assertEqual(call["summary_source"], "fallback")
        self.assertEqual(call["summary_error"], "TimeoutError")
        self.assertIn("test-db-01", call["summary"])
        self.assertEqual(call["status"], "CALL_DRY_RUN")

    def test_39_fallback_has_no_double_period(self):
        # アラーム文が「。」で終わっても、定型文に「。。」ができてはいけない
        FakeAI.fail = TimeoutError("slow")
        result = self.run_with_env(
            {"NOTIFY_MODE": "dry_run"},
            alarm_event("c-39", message="ジョブが異常終了しました。"))
        summary = result["call"]["summary"]
        self.assertIn("異常終了しました。", summary)
        self.assertNotIn("。。", summary)

    def test_32_past_cases_go_to_ai_but_not_current(self):
        self.history.items.append({
            "event_id": "old-1", "attempt_id": "2026-11-01T00:00:00+00:00#a",
            "processed_at": "2026-11-01T00:00:00+00:00", "actor": "shifty",
            "decision": "NO_APPLICABLE_RULE", "matched_rules": [],
            "alarm": {"message": "past unknown alarm"},
            "search_key": "msg:test-db-01|unknown",
        })
        result = self.run_with_env(
            {"NOTIFY_MODE": "dry_run"}, alarm_event("c-32", message="unknown"))
        self.assertEqual(result["call"]["similar_count"], 1)
        prompt = FakeAI.calls[0]["messages"][0]["content"]
        self.assertIn("past unknown alarm", prompt)
        self.assertNotIn(result["attempt_id"], prompt)

    def test_33_special_characters_do_not_break_call(self):
        FakeAI.reply = 'CPU <90%> & "high"'
        result = self.run_with_env(
            {"NOTIFY_MODE": "dry_run"}, alarm_event("c-33", message="unknown"))
        twiml = result["call"]["twiml"]
        self.assertIn('CPU &lt;90%&gt; &amp; "high"', twiml)
        self.assertNotIn("<90%>", twiml)

    def test_34_live_sends_twilio_request(self):
        sent = {}

        def fake_urlopen(request, timeout):
            sent["url"] = request.full_url
            sent["auth"] = request.headers["Authorization"]
            sent["form"] = dict(
                phone.urllib.parse.parse_qsl(request.data.decode()))
            return FakeResponse(b'{"sid": "CA123"}')

        with mock.patch.object(phone.urllib.request, "urlopen", fake_urlopen):
            result = self.run_with_env(
                LIVE_ENV, alarm_event("c-34", message="unknown"))
        self.assertEqual(result["call"]["status"], "CALL_REQUESTED")
        self.assertEqual(result["call"]["call_sid"], "CA123")
        self.assertIn("/Accounts/ACtest/Calls.json", sent["url"])
        self.assertTrue(sent["auth"].startswith("Basic "))
        self.assertEqual(sent["form"]["To"], "+819000000000")
        self.assertIn("https://callback.example/shifty?event_id=c-34",
                      sent["form"]["Twiml"])
        self.assertEqual(self.call_items()[0]["call_sid"], "CA123")

    def test_35_twilio_error_recorded_and_number_masked(self):
        def fake_urlopen(request, timeout):
            body = _json.dumps({"code": 21219, "message":
                                "The number +819000000000 is unverified."})
            raise phone.urllib.error.HTTPError(
                request.full_url, 400, "Bad Request", {},
                io.BytesIO(body.encode()))

        # 2026-12-07 変更: 電話の失敗は記録した後でエラーにする（エラー通知・DLQ に流すため）
        with mock.patch.object(phone.urllib.request, "urlopen", fake_urlopen):
            with self.assertRaises(lambda_function.CallFailed) as caught:
                self.run_with_env(
                    LIVE_ENV, alarm_event("c-35", message="unknown"))
        saved = self.call_items()[0]
        self.assertEqual(saved["decision"], "CALL_FAILED")
        self.assertIn("21219", saved["error"])
        self.assertNotIn("819000000000", saved["error"])
        self.assertNotIn("819000000000", str(saved))
        self.assertNotIn("819000000000", str(caught.exception))

    def test_36_live_without_settings_fails_safely(self):
        env = {"NOTIFY_MODE": "live", "TWILIO_ACCOUNT_SID": "",
               "TWILIO_AUTH_TOKEN": "", "TWILIO_FROM_NUMBER": "",
               "ONCALL_PHONE_NUMBER": ""}

        def no_network(*args, **kwargs):
            raise AssertionError("設定がなければネットワークを使ってはいけません。")

        with mock.patch.object(phone.urllib.request, "urlopen", no_network):
            with self.assertRaises(lambda_function.CallFailed):
                self.run_with_env(
                    env, alarm_event("c-36", message="unknown"))
        saved = self.call_items()[0]
        self.assertEqual(saved["decision"], "CALL_FAILED")
        self.assertIn("TWILIO_ACCOUNT_SID", saved["error"])

    def test_37_bad_mode_rejected_before_saving(self):
        with self.assertRaises(ValueError):
            self.run_with_env({"NOTIFY_MODE": "on"}, alarm_event("c-37"))
        self.assertEqual(self.history.items, [])

    def test_38_index_failure_still_calls(self):
        def broken(*args, **kwargs):
            raise RuntimeError("index not found")

        self.history.query_index = broken
        result = self.run_with_env(
            {"NOTIFY_MODE": "dry_run"}, alarm_event("c-38", message="unknown"))
        self.assertEqual(result["call"]["status"], "CALL_DRY_RUN")
        self.assertEqual(result["call"]["similar_error"], "RuntimeError")
        self.assertEqual(result["call"]["similar_count"], 0)


# ---------- 担当者のボタン結果の受信 ----------

import base64 as _b64  # noqa: E402
import hashlib as _hashlib  # noqa: E402
import hmac as _hmac  # noqa: E402
import urllib.parse as _parse  # noqa: E402

BUTTON_ENV = {"CALLBACK_URL": "https://abc.lambda-url.test/",
              "TWILIO_AUTH_TOKEN": "token-test", "NOTIFY_MODE": "dry_run"}


def twilio_sign(url, params, token="token-test"):
    data = url + "".join(k + params[k] for k in sorted(params))
    digest = _hmac.new(token.encode(), data.encode(), _hashlib.sha1).digest()
    return _b64.b64encode(digest).decode()


def button_request(digits, event_id="b-1", attempt_id="A#1",
                   signature=None, base64_body=False, call_sid="CAtest"):
    query = _parse.urlencode({"event_id": event_id, "attempt_id": attempt_id})
    params = {"CallSid": call_sid, "Digits": digits}
    body = _parse.urlencode(params)
    if signature is None:
        signature = twilio_sign(BUTTON_ENV["CALLBACK_URL"] + "?" + query, params)
    if base64_body:
        body = _b64.b64encode(body.encode()).decode()
    return {
        "requestContext": {"http": {"method": "POST"}},
        "rawQueryString": query,
        "headers": {"x-twilio-signature": signature},
        "body": body,
        "isBase64Encoded": base64_body,
    }


class ButtonTests(BaseCase):
    def press(self, event):
        with mock.patch.dict(os.environ, BUTTON_ENV, clear=False):
            return self.run_handler(event)

    def test_40_press_2_saves_watch(self):
        result = self.press(button_request("2"))
        self.assertEqual(result["statusCode"], 200)
        self.assertIn("静観で承知しました", result["body"])
        saved = self.history.items[-1]
        self.assertEqual(saved["actor"], "assignee")
        self.assertEqual(saved["decision"], "ASSIGNEE_WATCH")
        self.assertEqual(saved["event_id"], "b-1")
        self.assertEqual(saved["related_attempt_id"], "A#1")
        self.assertNotIn("search_key", saved)

    def test_41_press_1_saves_respond(self):
        result = self.press(button_request("1", base64_body=True))
        self.assertEqual(result["statusCode"], 200)
        self.assertEqual(self.history.items[-1]["decision"], "ASSIGNEE_RESPOND")

    def test_42_no_input_saved(self):
        result = self.press(button_request(""))
        self.assertIn("入力がなかった", result["body"])
        self.assertEqual(self.history.items[-1]["decision"], "ASSIGNEE_NO_INPUT")

    def test_43_fake_signature_rejected_nothing_saved(self):
        result = self.press(button_request("2", signature="fake"))
        self.assertEqual(result["statusCode"], 403)
        self.assertEqual(self.history.items, [])

    def test_44_tampered_alarm_number_rejected(self):
        # 本物の署名を受け取った後、アラーム番号だけすり替える → 拒否
        event = button_request("2")
        event["rawQueryString"] = event["rawQueryString"].replace("b-1", "b-9")
        self.assertEqual(self.press(event)["statusCode"], 403)
        self.assertEqual(self.history.items, [])

    def test_45_press_9_replays_summary_without_saving(self):
        self.history.items.append({
            "event_id": "b-1", "attempt_id": "Z#call", "actor": "shifty-caller",
            "related_attempt_id": "A#1", "summary": "前回の要約です。"})
        result = self.press(button_request("9"))
        self.assertIn("前回の要約です。", result["body"])
        self.assertIn("<Gather", result["body"])
        self.assertEqual(len(self.history.items), 1)

    def test_46_http_request_cannot_save_alarm(self):
        # インターネット上の宛先からアラームを入れても判断・保存には進まない
        event = button_request("2", signature="fake")
        event.update(alarm_event("x-1"))
        self.assertEqual(self.press(event)["statusCode"], 403)
        self.assertEqual(self.history.items, [])

    def test_47_gather_reports_no_input(self):
        twiml = phone.build_twiml("要約", "https://x/", "e", "a", "ja-JP")
        self.assertIn('actionOnEmptyResult="true"', twiml)

    def test_48_callback_url_spaces_are_removed(self):
        # 2026-12-02 の実際のミスの再現: 環境変数の末尾に空白 → 11100 Invalid URL
        env = dict(BUTTON_ENV, CALLBACK_URL=" https://abc.lambda-url.test/ ")
        with mock.patch.dict(os.environ, env, clear=False):
            self.assertEqual(lambda_function.read_notify_settings()["callback_url"],
                             "https://abc.lambda-url.test/")
            result = self.run_handler(button_request("2"))
        self.assertEqual(result["statusCode"], 200)
        self.assertEqual(self.history.items[-1]["decision"], "ASSIGNEE_WATCH")


# ---------- 秘密の金庫（Secrets Manager）（2026-12-05） ----------

class FakeSecretsClient:
    def __init__(self, secret):
        self.secret = secret
        self.calls = []

    def get_secret_value(self, SecretId):
        self.calls.append(SecretId)
        return {"SecretString": _json.dumps(self.secret)}


class SecretsTest(unittest.TestCase):
    def setUp(self):
        phone._secret_cache = None

    def tearDown(self):
        phone._secret_cache = None

    def test_49_secret_wins_over_env_and_is_cached(self):
        client = FakeSecretsClient({"TWILIO_ACCOUNT_SID": "ACsecret",
                                    "TWILIO_AUTH_TOKEN": "token-secret"})
        env = {"TWILIO_SECRET_NAME": "shifty/twilio",
               "TWILIO_ACCOUNT_SID": "ACenv", "TWILIO_AUTH_TOKEN": "",
               "TWILIO_FROM_NUMBER": "+15550000000",
               "ONCALL_PHONE_NUMBER": "+819000000000"}
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(fake_boto3, "client",
                                  lambda service: client, create=True):
            settings = phone.read_twilio_settings()
            phone.get_setting("TWILIO_AUTH_TOKEN")
        self.assertEqual(settings["TWILIO_ACCOUNT_SID"], "ACsecret")
        self.assertEqual(settings["TWILIO_AUTH_TOKEN"], "token-secret")
        self.assertEqual(settings["TWILIO_FROM_NUMBER"], "+15550000000")
        self.assertEqual(client.calls, ["shifty/twilio"])  # 金庫は1回だけ開ける

    def test_50_without_secret_name_uses_env(self):
        def no_client(service):
            raise AssertionError("金庫の名前がなければ金庫を開けてはいけません。")

        with mock.patch.dict(os.environ, {"TWILIO_AUTH_TOKEN": "token-env"},
                             clear=False), \
                mock.patch.object(fake_boto3, "client", no_client, create=True):
            os.environ.pop("TWILIO_SECRET_NAME", None)
            self.assertEqual(phone.get_setting("TWILIO_AUTH_TOKEN"), "token-env")


# ---------- オペレーターへの Slack 共有（2026-12-05） ----------

import slack  # noqa: E402

SLACK_URL = "https://hooks.slack.test/services/SECRET-PATH"


class SlackTests(BaseCase):
    def setUp(self):
        super().setUp()
        FakeAI.calls = []
        FakeAI.reply = "テスト要約です。"
        FakeAI.fail = None

    run_with_env = CallFlowTests.run_with_env
    call_items = CallFlowTests.call_items

    def test_51_dry_run_by_default_shows_text_without_sending(self):
        def no_network(*args, **kwargs):
            raise AssertionError("dry_run では Slack に送ってはいけません。")

        with mock.patch.object(slack.urllib.request, "urlopen", no_network):
            result = self.run_with_env(
                {"NOTIFY_MODE": "dry_run"}, alarm_event("s-51", message="unknown"))
        call = result["call"]
        self.assertEqual(call["slack_status"], "SLACK_DRY_RUN")
        self.assertIn("test-db-01", call["slack_text"])
        self.assertIn("テスト要約です。", call["slack_text"])
        self.assertIn("event_id: s-51", call["slack_text"])
        self.assertEqual(self.call_items()[0]["slack_status"], "SLACK_DRY_RUN")

    def test_52_live_slack_posts_json_while_phone_stays_dry_run(self):
        sent = {}

        def fake_urlopen(request, timeout):
            sent["url"] = request.full_url
            sent["body"] = _json.loads(request.data.decode())
            return FakeResponse(b"ok")

        env = {"NOTIFY_MODE": "dry_run", "SLACK_MODE": "live",
               "SLACK_WEBHOOK_URL": SLACK_URL}
        with mock.patch.object(slack.urllib.request, "urlopen", fake_urlopen):
            result = self.run_with_env(env, alarm_event("s-52", message="unknown"))
        self.assertEqual(result["call"]["status"], "CALL_DRY_RUN")
        self.assertEqual(result["call"]["slack_status"], "SLACK_SENT")
        self.assertEqual(sent["url"], SLACK_URL)
        self.assertIn("test-db-01", sent["body"]["text"])

    def test_53_slack_failure_keeps_call_and_hides_url(self):
        def fake_urlopen(request, timeout):
            raise slack.urllib.error.HTTPError(
                request.full_url, 404, "Not Found", {}, io.BytesIO(b"no_service"))

        env = {"NOTIFY_MODE": "dry_run", "SLACK_MODE": "live",
               "SLACK_WEBHOOK_URL": SLACK_URL}
        with mock.patch.object(slack.urllib.request, "urlopen", fake_urlopen):
            result = self.run_with_env(env, alarm_event("s-53", message="unknown"))
        call = result["call"]
        self.assertEqual(call["status"], "CALL_DRY_RUN")
        self.assertEqual(call["slack_status"], "SLACK_FAILED")
        self.assertIn("404", call["slack_error"])
        self.assertNotIn("SECRET-PATH", str(self.history.items))
        self.assertNotIn("SECRET-PATH", str(result))

    def test_54_live_without_url_fails_safely(self):
        env = {"NOTIFY_MODE": "dry_run", "SLACK_MODE": "live",
               "SLACK_WEBHOOK_URL": ""}
        result = self.run_with_env(env, alarm_event("s-54", message="unknown"))
        self.assertEqual(result["call"]["slack_status"], "SLACK_FAILED")
        self.assertIn("SLACK_WEBHOOK_URL", result["call"]["slack_error"])

    def test_55_off_and_bad_mode(self):
        result = self.run_with_env(
            {"NOTIFY_MODE": "dry_run", "SLACK_MODE": "off"},
            alarm_event("s-55", message="unknown"))
        self.assertNotIn("slack_status", result["call"])
        with self.assertRaises(ValueError):
            self.run_with_env({"NOTIFY_MODE": "dry_run", "SLACK_MODE": "on"},
                              alarm_event("s-55b"))


# ---------- 冪等性: 非同期の再試行（同じ要求番号）が来ても1回だけ処理 ----------

class FakeContext:
    """Lambda が渡す context の模擬。再試行のときは同じ要求番号が来る。"""
    def __init__(self, request_id):
        self.aws_request_id = request_id


class IdempotencyTests(BaseCase):
    def setUp(self):
        super().setUp()
        FakeAI.calls = []
        FakeAI.reply = "テスト要約です。"
        FakeAI.fail = None

    call_items = CallFlowTests.call_items

    def run_ctx(self, event, request_id, env=None):
        with mock.patch.dict(os.environ, env or {"NOTIFY_MODE": "dry_run"}, clear=False):
            return lambda_function.lambda_handler(event, FakeContext(request_id))

    def decision_items(self):
        return [i for i in self.history.items if i.get("actor") == "shifty"]

    def test_56_retry_with_same_request_id_does_not_call_twice(self):
        first = self.run_ctx(alarm_event("i-56", message="unknown"), "req-56")
        second = self.run_ctx(alarm_event("i-56", message="unknown"), "req-56")
        self.assertEqual(first["call"]["status"], "CALL_DRY_RUN")
        # 2回目は「処理済み」で終わり、電話・AI・履歴の保存はしない
        self.assertTrue(second["duplicate"])
        self.assertNotIn("call", second)
        self.assertEqual(len(self.decision_items()), 1)
        self.assertEqual(len(self.call_items()), 1)
        self.assertEqual(len(FakeAI.calls), 1)

    def test_57_unfinished_attempt_is_not_redone_automatically(self):
        # 1回目: 判断の保存後、電話の段階で止まる（電話が出たかわからない状態）
        with mock.patch.object(lambda_function, "request_call",
                               side_effect=RuntimeError("タイムアウトの模擬")):
            with self.assertRaises(RuntimeError):
                self.run_ctx(alarm_event("i-57", message="unknown"), "req-57")
        # 2回目（再試行）: 自動ではやり直さずにエラー → 再試行を使い切った後 DLQ へ
        with self.assertRaises(RuntimeError) as caught:
            self.run_ctx(alarm_event("i-57", message="unknown"), "req-57")
        self.assertIn("req-57", str(caught.exception))
        self.assertEqual(len(self.decision_items()), 1)
        self.assertEqual(len(self.call_items()), 0)

    def test_58_different_request_ids_are_both_processed(self):
        # コンソールのテストのように要求番号が違えば、同じアラームでも両方処理
        self.run_ctx(alarm_event("i-58"), "req-58a")
        self.run_ctx(alarm_event("i-58"), "req-58b")
        self.assertEqual(len(self.decision_items()), 2)
        # 印はアラーム履歴と別のキーなので、アラーム番号の照会に混ざらない
        lookup = self.run_ctx({"action": "get_history", "event_id": "i-58"}, "req-58c")
        self.assertEqual(len(lookup["items"]), 2)



# ---------- Slack の「対応完了」ボタン（2026-12-07） ----------
# 指示があるアラームはオペレーターが手順どおり対応し、終わったら Slack のボタンで報告する。
# ボタンの中にアラーム番号が入っているので、どのアラームの報告かを人が書く必要がない。

import time as _time  # noqa: E402

SIGNING_SECRET = "slack-signing-test"
SLACK_ENV = {"NOTIFY_MODE": "dry_run", "SLACK_MODE": "dry_run",
             "SLACK_SIGNING_SECRET": SIGNING_SECRET,
             "CALLBACK_URL": "https://abc.lambda-url.test/"}


def done_button(blocks):
    """メッセージの中の「対応完了」ボタンを探す"""
    for block in blocks:
        for element in block.get("elements", []):
            if element.get("action_id") == "operator_done":
                return element
    return None


def slack_click(event_id="r-1", attempt_id="A#1", user="U123", name="yamada",
                secret=SIGNING_SECRET, timestamp=None, base64_body=False):
    payload = {
        "type": "block_actions",
        "user": {"id": user, "username": name},
        "actions": [{"action_id": "operator_done", "value": _json.dumps(
            {"event_id": event_id, "attempt_id": attempt_id})}],
        "response_url": "https://hooks.slack.test/actions/RESPONSE-PATH",
    }
    body = _parse.urlencode({"payload": _json.dumps(payload)})
    ts = str(int(_time.time()) if timestamp is None else timestamp)
    signature = "v0=" + _hmac.new(secret.encode(), f"v0:{ts}:{body}".encode(),
                                  _hashlib.sha256).hexdigest()
    if base64_body:
        body = _b64.b64encode(body.encode()).decode()
    return {
        "requestContext": {"http": {"method": "POST"}},
        "rawQueryString": "",
        "headers": {"x-slack-signature": signature,
                    "x-slack-request-timestamp": ts},
        "body": body,
        "isBase64Encoded": base64_body,
    }


class SlackDoneButtonTests(BaseCase):
    def setUp(self):
        super().setUp()
        FakeAI.calls = []
        FakeAI.reply = "テスト要約です。"
        FakeAI.fail = None
        self.sent = []

    def fake_urlopen(self, request, timeout):
        self.sent.append({"url": request.full_url,
                          "body": _json.loads(request.data.decode())})
        return FakeResponse(b"ok")

    def run_env(self, env, event):
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(slack.urllib.request, "urlopen", self.fake_urlopen):
            return self.run_handler(event)

    def operator_items(self):
        return [i for i in self.history.items if i["actor"] == "operator"]

    def test_59_matched_rule_is_shared_with_instruction_and_button(self):
        # 指示あり（電話なし）でも Slack に指示とボタンを出す
        result = self.run_env(SLACK_ENV, alarm_event("r-59"))
        self.assertEqual(result["decision"], "RULE_MATCHED")
        self.assertNotIn("call", result)
        shared = result["slack"]
        self.assertEqual(shared["status"], "SLACK_DRY_RUN")
        self.assertIn("静観", shared["text"])            # 指示の内容
        self.assertIn("event_id: r-59", shared["text"])
        button = done_button(shared["blocks"])
        self.assertIsNotNone(button)
        self.assertEqual(_json.loads(button["value"]),
                         {"event_id": "r-59", "attempt_id": result["attempt_id"]})
        self.assertEqual(len(self.history.items), 1)     # 判断の記録だけ
        self.assertEqual(FakeAI.calls, [])               # 指示ありなら AI は使わない

    def test_60_call_message_also_has_button_when_live(self):
        env = dict(SLACK_ENV, SLACK_MODE="live", SLACK_WEBHOOK_URL=SLACK_URL)
        result = self.run_env(env, alarm_event("r-60", message="unknown"))
        self.assertEqual(result["call"]["slack_status"], "SLACK_SENT")
        posted = self.sent[0]["body"]
        self.assertIn("text", posted)                    # 通知のプレビュー用の文
        button = done_button(posted["blocks"])
        self.assertEqual(_json.loads(button["value"])["event_id"], "r-60")

    def test_61_click_saves_operator_done(self):
        env = dict(SLACK_ENV, SLACK_MODE="live")
        result = self.run_env(env, slack_click("r-61", "A#61", base64_body=True))
        self.assertEqual(result["statusCode"], 200)
        saved = self.operator_items()
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["decision"], "OPERATOR_DONE")
        self.assertEqual(saved[0]["event_id"], "r-61")
        self.assertEqual(saved[0]["related_attempt_id"], "A#61")
        self.assertEqual(saved[0]["slack_user_id"], "U123")
        self.assertNotIn("search_key", saved[0])
        # チャンネルにも「誰が完了したか」を返す（response_url）
        self.assertEqual(self.sent[0]["url"],
                         "https://hooks.slack.test/actions/RESPONSE-PATH")
        # 名前（メールアドレスの一部のことがある）は出さず、Slack のメンションで表示させる
        self.assertIn("<@U123>", self.sent[0]["body"]["text"])
        self.assertNotIn("yamada", self.sent[0]["body"]["text"])
        self.assertNotIn("yamada", str(saved[0]))

    def test_62_fake_signature_rejected_nothing_saved(self):
        result = self.run_env(SLACK_ENV, slack_click(secret="wrong-secret"))
        self.assertEqual(result["statusCode"], 403)
        self.assertEqual(self.history.items, [])

    def test_63_old_request_is_rejected(self):
        # 署名は正しくても 10 分前のリクエスト → 盗んだリクエストの再送を防ぐ
        old = int(_time.time()) - 600
        result = self.run_env(SLACK_ENV, slack_click(timestamp=old))
        self.assertEqual(result["statusCode"], 403)
        self.assertEqual(self.history.items, [])

    def test_64_double_click_saves_once(self):
        first = self.run_env(SLACK_ENV, slack_click("r-64", "A#64"))
        second = self.run_env(SLACK_ENV, slack_click("r-64", "A#64", user="U999"))
        self.assertEqual(first["statusCode"], 200)
        self.assertEqual(second["statusCode"], 200)
        saved = self.operator_items()
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["slack_user_id"], "U123")   # 最初に押した人

    def test_65_without_signing_secret_rejects(self):
        env = dict(SLACK_ENV, SLACK_SIGNING_SECRET="")
        result = self.run_env(env, slack_click())
        self.assertEqual(result["statusCode"], 403)
        self.assertEqual(self.history.items, [])



# ---------- 2026-12-07 レビューで見つかった穴の修正 ----------
# ① 担当者の電話の回答を Slack に流す  ② 電話の回答の重複を防ぐ  ③「連絡不要」で電話しない
# ④ 電話の失敗をエラー通知・DLQ に流す  ⑤ 出なかった・話し中を記録する  ＋完了報告を時刻順に並べる

def status_request(call_status, event_id="b-1", attempt_id="A#1",
                   call_sid="CAtest", signature=None):
    query = _parse.urlencode({"event_id": event_id, "attempt_id": attempt_id,
                              "kind": "status"})
    params = {"CallSid": call_sid, "CallStatus": call_status}
    if signature is None:
        signature = twilio_sign(BUTTON_ENV["CALLBACK_URL"] + "?" + query, params)
    return {
        "requestContext": {"http": {"method": "POST"}},
        "rawQueryString": query,
        "headers": {"x-twilio-signature": signature},
        "body": _parse.urlencode(params),
        "isBase64Encoded": False,
    }


LIVE_SLACK_BUTTON_ENV = dict(BUTTON_ENV, SLACK_MODE="live",
                             SLACK_WEBHOOK_URL=SLACK_URL)


class ReviewFixTests(BaseCase):
    def setUp(self):
        super().setUp()
        FakeAI.calls = []
        FakeAI.reply = "テスト要約です。"
        FakeAI.fail = None
        self.sent = []

    def fake_urlopen(self, request, timeout):
        self.sent.append({"url": request.full_url,
                          "body": _json.loads(request.data.decode())})
        return FakeResponse(b"ok")

    def run_env(self, env, event, context=None):
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(slack.urllib.request, "urlopen", self.fake_urlopen):
            return lambda_function.lambda_handler(event, context)

    def records(self, actor):
        return [i for i in self.history.items if i.get("actor") == actor]

    # ① 担当者の回答を Slack へ
    def test_66_phone_answer_is_posted_to_slack(self):
        result = self.run_env(LIVE_SLACK_BUTTON_ENV, button_request("1"))
        self.assertEqual(result["statusCode"], 200)
        self.assertEqual(len(self.sent), 1)
        text = self.sent[0]["body"]["text"]
        self.assertIn("担当者の回答", text)
        self.assertIn("対応", text)
        self.assertIn("event_id: b-1", text)
        # 完了ボタンは元の判断（A#1）を指す → 電話した件も同じボタンで完了を報告できる
        button = done_button(self.sent[0]["body"]["blocks"])
        self.assertEqual(_json.loads(button["value"]),
                         {"event_id": "b-1", "attempt_id": "A#1"})

    def test_67_slack_failure_does_not_break_phone_answer(self):
        def broken(request, timeout):
            raise slack.urllib.error.URLError("down")

        with mock.patch.dict(os.environ, LIVE_SLACK_BUTTON_ENV, clear=False), \
                mock.patch.object(slack.urllib.request, "urlopen", broken):
            result = self.run_handler(button_request("2"))
        self.assertEqual(result["statusCode"], 200)
        self.assertIn("静観で承知しました", result["body"])
        self.assertEqual(self.records("assignee")[0]["decision"], "ASSIGNEE_WATCH")

    # ② 同じ電話の回答が再送されても 1 件
    def test_68_same_call_answer_twice_saves_once(self):
        self.run_env(LIVE_SLACK_BUTTON_ENV, button_request("1"))
        second = self.run_env(LIVE_SLACK_BUTTON_ENV, button_request("1"))
        self.assertEqual(second["statusCode"], 200)        # Twilio には普通に返事する
        self.assertEqual(len(self.records("assignee")), 1)
        self.assertEqual(len(self.sent), 1)                 # Slack も 1 回だけ

    def test_69_different_calls_are_both_saved(self):
        self.run_env(BUTTON_ENV, button_request("1", call_sid="CA-a"))
        self.run_env(BUTTON_ENV, button_request("2", call_sid="CA-b"))
        self.assertEqual(len(self.records("assignee")), 2)

    # ③ 電話するかは指示の項目で決める（文の中の言葉に頼らない）
    def test_70_requires_call_field_and_negative_words(self):
        self.assertFalse(phone.should_call("RULE_MATCHED", [{"action": "連絡不要"}]))
        self.assertFalse(phone.should_call("RULE_MATCHED", [{"action": "담당자 연락 불필요"}]))
        self.assertFalse(phone.should_call(
            "RULE_MATCHED", [{"action": "担当者に連絡", "requires_call": False}]))
        self.assertTrue(phone.should_call(
            "RULE_MATCHED", [{"action": "静観", "requires_call": True}]))
        self.assertTrue(phone.should_call(
            "RULE_MATCHED", [{"action": "静観", "requires_call": "true"}]))
        # 項目がない古い指示は、これまでどおり「連絡」で判断
        self.assertTrue(phone.should_call("RULE_MATCHED", [{"action": "担当者に連絡"}]))

    def test_71_no_contact_rule_shares_on_slack_without_calling(self):
        self.rules.items.append(dict(RULE, keyword="disk full", action="連絡不要"))
        result = self.run_env(SLACK_ENV, alarm_event("f-71", message="DB disk full"))
        self.assertNotIn("call", result)
        self.assertEqual(result["slack"]["status"], "SLACK_DRY_RUN")
        self.assertEqual(FakeAI.calls, [])

    # ④ 電話の失敗は記録して Slack に出し、エラーにして通知・DLQ に流す
    def test_72_rejected_call_is_recorded_shared_and_raised(self):
        def rejected(request, timeout):
            if "twilio" in request.full_url:
                raise phone.urllib.error.HTTPError(
                    request.full_url, 400, "Bad Request", {},
                    io.BytesIO(b'{"code": 21211, "message": "invalid To"}'))
            return self.fake_urlopen(request, timeout)

        env = dict(LIVE_ENV, SLACK_MODE="live", SLACK_WEBHOOK_URL=SLACK_URL)
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(phone.urllib.request, "urlopen", rejected):
            with self.assertRaises(lambda_function.CallFailed) as caught:
                self.run_handler(alarm_event("f-72", message="unknown"))
        saved = self.records("shifty-caller")[0]
        self.assertEqual(saved["decision"], "CALL_FAILED")
        self.assertEqual(saved["call_failure"], "NOT_PLACED")   # 確実にかかっていない
        self.assertIn("f-72", str(caught.exception))
        self.assertIn("電話に失敗", self.sent[0]["body"]["text"])

    def test_73_network_error_is_unknown_not_rejected(self):
        def timeout(request, timeout):
            raise phone.urllib.error.URLError("timed out")

        with mock.patch.dict(os.environ, LIVE_ENV, clear=False), \
                mock.patch.object(phone.urllib.request, "urlopen", timeout):
            with self.assertRaises(lambda_function.CallFailed):
                self.run_handler(alarm_event("f-73", message="unknown"))
        # 通信エラーは「かかったかどうか分からない」→ 自動でかけ直さない理由
        self.assertEqual(self.records("shifty-caller")[0]["call_failure"], "UNKNOWN")

    def test_74_failed_call_is_not_retried_automatically(self):
        attempts = []

        def rejected(request, timeout):
            attempts.append(1)
            raise phone.urllib.error.HTTPError(
                request.full_url, 400, "Bad Request", {}, io.BytesIO(b"{}"))

        with mock.patch.dict(os.environ, LIVE_ENV, clear=False), \
                mock.patch.object(phone.urllib.request, "urlopen", rejected):
            with self.assertRaises(lambda_function.CallFailed):
                lambda_function.lambda_handler(
                    alarm_event("f-74", message="unknown"), FakeContext("req-74"))
            # 非同期の再試行（同じ要求番号）→ 電話はかけ直さずにエラー → DLQ へ
            with self.assertRaises(RuntimeError) as caught:
                lambda_function.lambda_handler(
                    alarm_event("f-74", message="unknown"), FakeContext("req-74"))
        self.assertEqual(len(attempts), 1)
        self.assertIn("電話に失敗", str(caught.exception))

    # ⑤ 出なかった・話し中を記録する
    def test_75_live_call_asks_twilio_for_call_status(self):
        sent = {}

        def fake_urlopen(request, timeout):
            sent["form"] = dict(_parse.parse_qsl(request.data.decode()))
            return FakeResponse(b'{"sid": "CA75"}')

        with mock.patch.dict(os.environ, LIVE_ENV, clear=False), \
                mock.patch.object(phone.urllib.request, "urlopen", fake_urlopen):
            self.run_handler(alarm_event("f-75", message="unknown"))
        status_url = sent["form"]["StatusCallback"]
        self.assertTrue(status_url.startswith("https://callback.example/shifty?"))
        self.assertIn("event_id=f-75", status_url)
        self.assertIn("kind=status", status_url)
        self.assertEqual(sent["form"]["StatusCallbackMethod"], "POST")

    def test_76_no_answer_is_recorded_and_shared_once(self):
        first = self.run_env(LIVE_SLACK_BUTTON_ENV, status_request("no-answer"))
        again = self.run_env(LIVE_SLACK_BUTTON_ENV, status_request("no-answer"))
        self.assertEqual(first["statusCode"], 200)
        self.assertEqual(again["statusCode"], 200)
        saved = self.records("twilio")
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["decision"], "CALL_NO_ANSWER")
        self.assertEqual(saved[0]["related_attempt_id"], "A#1")
        self.assertEqual(len(self.sent), 1)
        self.assertIn("出ませんでした", self.sent[0]["body"]["text"])

    def test_77_completed_call_without_button_is_hang_up(self):
        # ボタンの回答があった通話の「完了」→ 何も記録しない
        self.run_env(BUTTON_ENV, button_request("1", call_sid="CA-ok"))
        self.run_env(BUTTON_ENV, status_request("completed", call_sid="CA-ok"))
        self.assertEqual(self.records("twilio"), [])
        # 回答がないまま通話が終わった → 途中で切れたとして記録
        self.run_env(BUTTON_ENV, status_request("completed", call_sid="CA-cut"))
        self.assertEqual(self.records("twilio")[0]["decision"], "ASSIGNEE_HUNG_UP")

    def test_78_fake_status_signature_rejected(self):
        result = self.run_env(BUTTON_ENV, status_request("no-answer", signature="fake"))
        self.assertEqual(result["statusCode"], 403)
        self.assertEqual(self.history.items, [])

    # ＋ 完了報告は時刻順（重複防止は別の印で行う）
    def test_79_done_report_is_newest_in_history(self):
        # 判断 → 電話 → 完了報告 の順に起きたら、新しい順の照会は 完了 → 電話 → 判断
        decision = self.run_env(SLACK_ENV, alarm_event("f-79", message="unknown"))
        self.run_env(SLACK_ENV, slack_click("f-79", decision["attempt_id"]))
        self.run_env(SLACK_ENV, slack_click("f-79", decision["attempt_id"], user="U2"))
        lookup = self.run_env(SLACK_ENV, {"action": "get_history", "event_id": "f-79"})
        self.assertEqual([i["actor"] for i in lookup["items"]],
                         ["operator", "shifty-caller", "shifty"])
        self.assertEqual(lookup["items"][0]["slack_user_id"], "U123")

    def test_80_live_call_message_has_no_duplicate_button(self):
        # 実際に電話したときは、後から届く「担当者の回答」にボタンを付ける。
        # 「電話しました」にもボタンがあると同じ報告のボタンが 2 つ並ぶ（2026-12-07 AWS で発見）
        def twilio_or_slack(request, timeout):
            if "twilio" in request.full_url:
                return FakeResponse(b'{"sid": "CA80"}')
            return self.fake_urlopen(request, timeout)

        env = dict(LIVE_ENV, SLACK_MODE="live", SLACK_WEBHOOK_URL=SLACK_URL)
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(phone.urllib.request, "urlopen", twilio_or_slack):
            result = self.run_handler(alarm_event("f-80", message="unknown"))
        self.assertEqual(result["call"]["status"], "CALL_REQUESTED")
        self.assertIsNone(done_button(self.sent[0]["body"]["blocks"]))
        self.assertIn("担当者に電話しました", self.sent[0]["body"]["text"])


# ---------- 2026-12-07 2 回目のレビュー: 途中で失敗しても記録と連絡が抜けないか ----------
# これまでのテストは「成功した後に同じ要求がもう一度来たら？」が中心だった。
# ここでは「最初の保存だけ成功して、次の作業が失敗したら？」を確かめる。

class FakeLambdaClient:
    """boto3.client("lambda") の偽物。非同期呼び出し（再送の予約）を覚えておく"""

    def __init__(self):
        self.invocations = []

    def invoke(self, FunctionName, InvocationType, Payload):
        self.invocations.append({"FunctionName": FunctionName,
                                 "InvocationType": InvocationType,
                                 "Payload": _json.loads(Payload)})
        return {"StatusCode": 202}


QUEUE_ENV = dict(LIVE_SLACK_BUTTON_ENV, AWS_LAMBDA_FUNCTION_NAME="sherpa-rule-test")


class SecondReviewTests(BaseCase):
    def setUp(self):
        super().setUp()
        FakeAI.calls = []
        FakeAI.reply = "テスト要約です。"
        FakeAI.fail = None
        self.sent = []
        self.slack_down = False
        self.lambda_client = FakeLambdaClient()

    def fake_urlopen(self, request, timeout):
        if self.slack_down:
            raise slack.urllib.error.URLError("slack is down")
        self.sent.append({"url": request.full_url,
                          "body": _json.loads(request.data.decode())})
        return FakeResponse(b"ok")

    def run_env(self, env, event, context=None):
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(slack.urllib.request, "urlopen", self.fake_urlopen), \
                mock.patch.object(fake_boto3, "client",
                                  lambda service: self.lambda_client, create=True):
            return lambda_function.lambda_handler(event, context)

    def records(self, actor):
        return [i for i in self.history.items if i.get("actor") == actor]

    # ① 印と記録はいっしょに保存する（印だけ残って記録が消える、を防ぐ）
    def test_81_done_report_is_not_lost_when_saving_fails(self):
        self.history.fail_on = lambda item: item.get("actor") == "operator"
        with self.assertRaises(RuntimeError):
            self.run_env(SLACK_ENV, slack_click("g-81", "A#81"))
        self.assertEqual(self.history.items, [])       # 「1 回だけ」の印も残らない
        # もう一度押せば、今度は記録される（「すでに記録されています」と嘘をつかない）
        self.run_env(dict(SLACK_ENV, SLACK_MODE="live"), slack_click("g-81", "A#81"))
        self.assertEqual(len(self.records("operator")), 1)
        self.assertIn("対応完了を報告しました", self.sent[-1]["body"]["text"])

    def test_82_phone_answer_is_not_lost_when_saving_fails(self):
        self.history.fail_on = lambda item: item.get("actor") == "assignee"
        with self.assertRaises(RuntimeError):
            self.run_env(BUTTON_ENV, button_request("1", call_sid="CA82"))
        self.assertEqual(self.history.items, [])
        result = self.run_env(BUTTON_ENV, button_request("1", call_sid="CA82"))
        self.assertEqual(result["statusCode"], 200)
        self.assertEqual(len(self.records("assignee")), 1)

    def test_83_call_status_is_not_lost_when_saving_fails(self):
        self.history.fail_on = lambda item: item.get("actor") == "twilio"
        with self.assertRaises(RuntimeError):
            self.run_env(BUTTON_ENV, status_request("no-answer", call_sid="CA83"))
        self.assertEqual(self.history.items, [])
        self.run_env(BUTTON_ENV, status_request("no-answer", call_sid="CA83"))
        self.assertEqual(self.records("twilio")[0]["decision"], "CALL_NO_ANSWER")

    # ② Slack に送れなかった知らせは、非同期の再送に回す（再試行 2 回 → DLQ・エラーメール）
    def test_84_failed_answer_share_is_queued_and_resent(self):
        self.slack_down = True
        result = self.run_env(QUEUE_ENV, button_request("1", call_sid="CA84"))
        self.assertEqual(result["statusCode"], 200)        # 担当者への返事は止めない
        self.assertEqual(len(self.lambda_client.invocations), 1)
        queued = self.lambda_client.invocations[0]
        self.assertEqual(queued["InvocationType"], "Event")
        self.assertEqual(queued["FunctionName"], "sherpa-rule-test")
        # Slack が直ったら、再送の呼び出しで同じ知らせとボタンが届く
        self.slack_down = False
        resent = self.run_env(QUEUE_ENV, queued["Payload"], FakeContext("req-84"))
        self.assertEqual(resent["notice"], "SLACK_SENT")
        self.assertIn("担当者の回答", self.sent[0]["body"]["text"])
        button = done_button(self.sent[0]["body"]["blocks"])
        self.assertEqual(_json.loads(button["value"]),
                         {"event_id": "b-1", "attempt_id": "A#1"})

    def test_85_resend_failure_raises_for_lambda_retry_and_dlq(self):
        self.slack_down = True
        self.run_env(QUEUE_ENV, button_request("2", call_sid="CA85"))
        notice = self.lambda_client.invocations[0]["Payload"]
        with self.assertRaises(RuntimeError):
            self.run_env(QUEUE_ENV, notice, FakeContext("req-85"))
        # 再送は判断・電話をやり直さない（冪等性の印も、アラームの判断も増えない）
        self.assertEqual(self.records("shifty"), [])
        self.assertEqual([i for i in self.history.items
                          if i["event_id"].startswith("request#")], [])

    def test_86_failed_alarm_messages_are_queued(self):
        self.slack_down = True
        env = dict(QUEUE_ENV, NOTIFY_MODE="dry_run")
        called = self.run_env(env, alarm_event("g-86", message="unknown"))
        self.assertEqual(called["call"]["slack_status"], "SLACK_QUEUED")
        self.assertEqual(self.records("shifty-caller")[0]["slack_status"], "SLACK_QUEUED")
        notice = self.lambda_client.invocations[0]["Payload"]["shifty_notice"]
        self.assertIn("event_id: g-86", notice["text"])
        self.assertEqual(notice["attempt_id"], called["attempt_id"])
        # 指示があるアラーム（電話なし）の知らせも同じ
        matched = self.run_env(env, alarm_event("g-86b"))
        self.assertEqual(matched["slack"]["status"], "SLACK_QUEUED")
        self.assertEqual(len(self.lambda_client.invocations), 2)

    # ③ 届く順番が逆でも、最後は正しい状態にそろえる
    def test_87_late_answer_corrects_hang_up_notice(self):
        # ボタンの処理が遅れている間に「通話終了」が先に届いた
        self.run_env(LIVE_SLACK_BUTTON_ENV, status_request("completed", call_sid="CA87"))
        self.run_env(LIVE_SLACK_BUTTON_ENV, button_request("1", call_sid="CA87"))
        hang_up = self.records("twilio")[0]
        answer = self.records("assignee")[0]
        self.assertEqual(hang_up["decision"], "ASSIGNEE_HUNG_UP")
        self.assertEqual(answer["decision"], "ASSIGNEE_RESPOND")
        self.assertEqual(answer["corrects_attempt_id"], hang_up["attempt_id"])
        self.assertEqual(len(self.sent), 2)
        self.assertIn("訂正", self.sent[1]["body"]["text"])
        self.assertIn("対応する", self.sent[1]["body"]["text"])

    def test_88_answer_is_found_even_when_history_has_many_pages(self):
        self.history.page_size = 2
        for n in range(5):
            self.history.items.append({"event_id": "b-1", "actor": "shifty",
                                       "attempt_id": f"2000-01-01T00:00:0{n}#x"})
        self.run_env(BUTTON_ENV, button_request("1", call_sid="CA88"))
        self.run_env(BUTTON_ENV, status_request("completed", call_sid="CA88"))
        self.assertEqual(self.records("twilio"), [])       # 回答はあるので「途中で切れた」にしない

    def test_89_replay_finds_summary_on_a_later_page(self):
        self.history.page_size = 1
        self.history.items += [
            {"event_id": "b-1", "attempt_id": "2000-01-01T00:00:01#c",
             "actor": "shifty-caller", "related_attempt_id": "A#1", "summary": "要約89"},
            {"event_id": "b-1", "attempt_id": "2000-01-01T00:00:02#t", "actor": "twilio"},
            {"event_id": "b-1", "attempt_id": "2000-01-01T00:00:03#o", "actor": "operator"},
        ]
        result = self.run_env(BUTTON_ENV, button_request("9"))
        self.assertIn("要約89", result["body"])

    # ④ 設定の打ち間違いを「電話しない」と受け取らない
    def test_90_bad_requires_call_value_calls_and_warns(self):
        self.assertTrue(phone.should_call(
            "RULE_MATCHED", [{"action": "担当者に連絡", "requires_call": "tru"}]))
        self.assertTrue(phone.should_call(
            "RULE_MATCHED", [{"action": "静観", "requires_call": "yes"}]))
        self.assertFalse(phone.should_call(
            "RULE_MATCHED", [{"action": "担当者に連絡", "requires_call": " False "}]))
        self.rules.items.append(dict(RULE, keyword="disk full", action="担当者に連絡",
                                     requires_call="tru"))
        result = self.run_env(SLACK_ENV, alarm_event("g-90", message="DB disk full"))
        self.assertIn("call", result)                       # 安全側（電話する）
        self.assertTrue(result["rule_warnings"])
        self.assertIn("requires_call", result["call"]["slack_text"])   # オペレーターにも見える
        self.assertEqual(self.records("shifty")[0]["rule_warnings"], result["rule_warnings"])

    def test_91_negation_counts_only_right_after_contact(self):
        self.assertTrue(phone.should_call(
            "RULE_MATCHED", [{"action": "不要な作業をせず担当者へ連絡"}]))
        self.assertFalse(phone.should_call(
            "RULE_MATCHED", [{"action": "担当者への連絡は不要"}]))

    # ⑤ 更新前の形式で保存された完了報告も「記録済み」とみなす
    def test_92_old_style_done_record_is_respected(self):
        self.history.items.append({
            "event_id": "g-92", "attempt_id": "A#92#done", "actor": "operator",
            "decision": "OPERATOR_DONE", "related_attempt_id": "A#92"})
        self.run_env(SLACK_ENV, slack_click("g-92", "A#92"))
        self.assertEqual(len(self.records("operator")), 1)


if __name__ == "__main__":
    unittest.main()
