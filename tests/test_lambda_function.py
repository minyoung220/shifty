# lambda_function.py 로컬 검증
# AWS에 접속하지 않도록 boto3 대신 가짜 DynamoDB를 끼워 넣고 실행한다.
# 실행: 프로젝트 폴더에서  python -m unittest discover -s tests -v

import sys
import types
import unittest
from pathlib import Path


# ---------- 가짜 DynamoDB ----------

class FakeKey:
    def __init__(self, name):
        self.name = name

    def eq(self, value):
        return ("eq", self.name, value)


class ConditionalCheckFailed(Exception):
    pass


class FakeTable:
    def __init__(self, name, partition_key, sort_key=None):
        self.name = name
        self.partition_key = partition_key
        self.sort_key = sort_key
        self.items = []
        self.query_calls = []
        self.put_calls = 0

    def scan(self, **kwargs):
        raise AssertionError("Scan을 쓰면 안 됩니다.")

    def put_item(self, Item, ConditionExpression=None):
        self.put_calls += 1
        for old in self.items:
            same_pk = old[self.partition_key] == Item[self.partition_key]
            same_sk = old[self.sort_key] == Item[self.sort_key]
            if ConditionExpression and same_pk and same_sk:
                raise ConditionalCheckFailed("이미 있는 기록")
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

        _, key_name, key_value = KeyConditionExpression
        assert key_name == self.partition_key

        rows = [i for i in self.items if i[key_name] == key_value]
        if self.sort_key:
            rows.sort(key=lambda i: i[self.sort_key],
                      reverse=not ScanIndexForward)

        # 지난 페이지 마지막 항목 "다음"부터
        if ExclusiveStartKey:
            start = ExclusiveStartKey[self.sort_key]
            if ScanIndexForward:
                rows = [r for r in rows if r[self.sort_key] > start]
            else:
                rows = [r for r in rows if r[self.sort_key] < start]

        result = {"Items": rows}

        # 실제 DynamoDB처럼 Limit에 닿으면 남은 게 없어도
        # LastEvaluatedKey를 줄 수 있다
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

    # 색인(GSI) search_key-index: 파티션 search_key, 정렬 processed_at
    # 검색 열쇠가 없는 항목은 색인에 들어가지 않음 (실제 GSI와 같음)
    def query_index(self, index_name, condition, limit,
                    forward, consistent, start_key):
        assert index_name == "search_key-index"
        if consistent:
            raise AssertionError("GSI는 ConsistentRead를 지원하지 않습니다.")
        _, key_name, key_value = condition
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

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import lambda_function  # noqa: E402


# ---------- 공통 준비 ----------

RULE = {
    "target": "test-db-01",
    "keyword": "suspend down",
    "action": "静観",
    "valid_from": "2026-11-26T22:00:00+09:00",
    "valid_until": "2026-11-26T23:00:00+09:00",
}


def alarm_event(event_id, message="DB 서버 suspend down",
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


# ---------- 기존 기능: 판단·저장 (회귀 확인) ----------

class DecideAndSaveTests(BaseCase):
    def test_1_match_saves_history(self):
        result = self.run_handler(alarm_event("e-1"))
        self.assertEqual(result["decision"], "RULE_MATCHED")
        self.assertTrue(result["history_saved"])
        self.assertEqual(len(self.history.items), 1)
        saved = self.history.items[0]
        self.assertEqual(saved["alarm"]["message"], "DB 서버 suspend down")
        self.assertEqual(saved["matched_rules"][0]["action"], "静観")

    def test_2_message_mismatch_saves_history(self):
        result = self.run_handler(
            alarm_event("e-2", message="DB 서버 connection failed"))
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


# ---------- 새 기능: 알람 번호로 이력 조회 ----------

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
        # 다른 알람 이력은 섞이지 않음
        self.assertTrue(all(i["event_id"] == "e-5" for i in result["items"]))
        # 최신 처리 시도가 먼저
        self.assertEqual(result["items"][0]["attempt_id"],
                         "2026-11-30T02:00:00+00:00#b")
        # 저장 0회, 규칙 보관함은 열지 않음
        self.assertEqual(self.history.put_calls, 0)
        self.assertEqual(len(self.history.items), before)
        self.assertEqual(self.db.opened, ["shifty-history"])
        # 기본 조회 건수 10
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
            self.assertLess(pages, 10, "페이지가 끝나지 않음")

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


# ---------- 새 기능: 검색 열쇠 만들기 (② 식별자 + ④ 예비 문구) ----------

MAIL = "test-mail-01"


def key_of(message, target=MAIL):
    return lambda_function.make_search_key(
        {"target": target, "message": message})


class SearchKeyTests(unittest.TestCase):
    def test_10_id_is_extracted(self):
        self.assertEqual(
            key_of("jp1 job testjob231 지연메일발송 JOB이 이상종료되었습니다. 9:00"),
            "id:testjob231")

    def test_11_id_case_and_japanese_same_key(self):
        variants = [
            "JOB testjob231 이상종료",
            "Job: TESTJOB231 이상종료",
            "ジョブ testjob231 が異常終了しました",
            "ジョブ：testjob231 異常終了",
        ]
        for message in variants:
            with self.subTest(message=message):
                self.assertEqual(key_of(message), "id:testjob231")

    def test_12_same_id_different_numbers_same_key(self):
        self.assertEqual(key_of("job testjob231 디스크 91% 12:21"),
                         key_of("job testjob231 디스크 93% 13:05"))

    def test_13_no_id_uses_message_without_time(self):
        self.assertEqual(key_of("DB 서버 suspend down · 12:21", "test-db-01"),
                         "msg:test-db-01|DB 서버 suspend down")

    def test_14_no_id_percent_normalized(self):
        a = key_of("디스크 사용률 91% 초과 9:00")
        b = key_of("디스크 사용률 93.5 % 초과 10:30:15")
        self.assertEqual(a, b)
        self.assertEqual(a, f"msg:{MAIL}|디스크 사용률 N% 초과")

    def test_15_words_like_job_are_not_ids(self):
        # "JOB이"(한글 붙음), "jobnet"(공백 없음)은 식별자가 아님
        self.assertTrue(key_of("JOB이 이상종료되었습니다").startswith("msg:"))
        self.assertTrue(key_of("jobnet abc123 지연").startswith("msg:"))

    def test_16_same_message_other_host_is_different(self):
        self.assertNotEqual(key_of("suspend down", "db-01"),
                            key_of("suspend down", "db-02"))

    def test_17_long_message_is_cut(self):
        key = key_of("가" * 1000)
        self.assertEqual(len(key), len(f"msg:{MAIL}|") + 300)


# ---------- 새 기능: 비슷한 알람 찾기 ----------

class FindSimilarTests(BaseCase):
    def save(self, event_id, message, target=MAIL):
        return self.run_handler(alarm_event(event_id, message, target=target))

    def find(self, message, target=MAIL, **extra):
        event = {"action": "find_similar",
                 "alarm": {"target": target, "message": message}}
        event.update(extra)
        return self.run_handler(event)

    def test_18_saved_history_has_search_key(self):
        result = self.save("e-18", "job testjob231 이상종료 9:00")
        self.assertEqual(result["search_key"], "id:testjob231")
        self.assertEqual(self.history.items[0]["search_key"], "id:testjob231")

    def test_19_finds_other_alarms_with_same_id(self):
        self.save("e-a", "job testjob231 디스크 91% 9:00")
        self.save("e-b", "job testjob231 디스크 93% 10:00")
        self.save("e-c", "job zzz999 이상종료 11:00")
        puts_before = self.history.put_calls

        result = self.find("JOB TESTJOB231 지연메일발송 이상종료 12:00")

        self.assertEqual(result["search_key"], "id:testjob231")
        self.assertEqual(result["count"], 2)
        # 알람 번호가 달라도 함께 찾음, 최신 먼저
        self.assertEqual([i["event_id"] for i in result["items"]],
                         ["e-b", "e-a"])
        # 조회만 하고 저장 안 함, 규칙 보관함 안 엶
        self.assertFalse(result["history_saved"])
        self.assertEqual(self.history.put_calls, puts_before)
        self.assertEqual(self.history.query_calls[-1]["IndexName"],
                         "search_key-index")

    def test_20_no_id_alarm_found_by_message(self):
        self.save("e-d", "DB 서버 suspend down · 12:21", target="test-db-01")
        result = self.find("DB 서버 suspend down · 23:59", target="test-db-01")
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["items"][0]["event_id"], "e-d")

    def test_21_pagination_over_index(self):
        for n in range(3):
            self.save(f"e-p{n}", f"job pagejob1 지연 {n}:00")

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
            self.assertLess(pages, 10, "페이지가 끝나지 않음")

        self.assertEqual(seen, ["e-p2", "e-p1", "e-p0"])

    def test_22_token_from_other_search_is_rejected(self):
        self.save("e-x1", "job aaa111 지연")
        self.save("e-x2", "job aaa111 지연")
        token = self.find("job aaa111", limit=1)["next_token"]
        self.assertIsNotNone(token)
        with self.assertRaises(ValueError):
            self.find("job bbb222", next_token=token)
        with self.assertRaises(ValueError):
            self.find("job aaa111", next_token="엉터리")

    def test_23_unknown_returns_empty(self):
        result = self.find("job neverseen1 이상종료")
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
        event["action"] = "find_similer"   # 오타
        with self.assertRaises(ValueError):
            self.run_handler(event)
        self.assertEqual(self.history.put_calls, 0)


# ---------- 새 기능: AI 요약 + 담당자 전화 ----------
# 실제 AI·실제 전화는 쓰지 않는다. 가짜 anthropic 모듈과 가짜 urlopen을 끼운다.

import io  # noqa: E402
import json as _json  # noqa: E402
import os  # noqa: E402
from unittest import mock  # noqa: E402

import phone  # noqa: E402


class FakeAI:
    """가짜 Claude. 받은 요청을 기억하고, 정해진 답이나 오류를 돌려준다."""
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

CONTACT_RULE = dict(RULE, keyword="disk full", action="담당자 연락")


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
        self.assertTrue(phone.should_call("RULE_MATCHED", [{"action": "담당자 연락"}]))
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
        # 판단 기록 1 + 전화 기록 1. 전화 기록은 검색 열쇠가 없어 비슷한 알람 검색에 안 섞임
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
        # 알람 문구가 。로 끝나도 예비 문장에 。。이 생기지 않아야 함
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

        with mock.patch.object(phone.urllib.request, "urlopen", fake_urlopen):
            result = self.run_with_env(
                LIVE_ENV, alarm_event("c-35", message="unknown"))
        self.assertTrue(result["history_saved"])
        self.assertEqual(result["call"]["status"], "CALL_FAILED")
        self.assertIn("21219", result["call"]["error"])
        self.assertNotIn("819000000000", result["call"]["error"])
        self.assertNotIn("819000000000", str(self.call_items()[0]))

    def test_36_live_without_settings_fails_safely(self):
        env = {"NOTIFY_MODE": "live", "TWILIO_ACCOUNT_SID": "",
               "TWILIO_AUTH_TOKEN": "", "TWILIO_FROM_NUMBER": "",
               "ONCALL_PHONE_NUMBER": ""}

        def no_network(*args, **kwargs):
            raise AssertionError("설정이 없으면 네트워크를 쓰면 안 됩니다.")

        with mock.patch.object(phone.urllib.request, "urlopen", no_network):
            result = self.run_with_env(
                env, alarm_event("c-36", message="unknown"))
        self.assertEqual(result["call"]["status"], "CALL_FAILED")
        self.assertIn("TWILIO_ACCOUNT_SID", result["call"]["error"])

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


# ---------- 담당자 버튼 결과 받기 ----------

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
                   signature=None, base64_body=False):
    query = _parse.urlencode({"event_id": event_id, "attempt_id": attempt_id})
    params = {"CallSid": "CAtest", "Digits": digits}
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
        # 진짜 도장을 받은 뒤 알람 번호만 바꿔치기 → 거절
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
        # 인터넷 주소로 알람을 넣어도 판단·저장으로 가지 않음
        event = button_request("2", signature="fake")
        event.update(alarm_event("x-1"))
        self.assertEqual(self.press(event)["statusCode"], 403)
        self.assertEqual(self.history.items, [])

    def test_47_gather_reports_no_input(self):
        twiml = phone.build_twiml("要約", "https://x/", "e", "a", "ja-JP")
        self.assertIn('actionOnEmptyResult="true"', twiml)

    def test_48_callback_url_spaces_are_removed(self):
        # 2026-12-02 실제 실수 재현: 환경변수 끝에 빈칸 → 11100 Invalid URL
        env = dict(BUTTON_ENV, CALLBACK_URL=" https://abc.lambda-url.test/ ")
        with mock.patch.dict(os.environ, env, clear=False):
            self.assertEqual(lambda_function.read_notify_settings()["callback_url"],
                             "https://abc.lambda-url.test/")
            result = self.run_handler(button_request("2"))
        self.assertEqual(result["statusCode"], 200)
        self.assertEqual(self.history.items[-1]["decision"], "ASSIGNEE_WATCH")


# ---------- 비밀값 금고(Secrets Manager) (2026-12-05) ----------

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
        self.assertEqual(client.calls, ["shifty/twilio"])  # 금고는 한 번만 엶

    def test_50_without_secret_name_uses_env(self):
        def no_client(service):
            raise AssertionError("금고 이름이 없으면 금고를 열면 안 됩니다.")

        with mock.patch.dict(os.environ, {"TWILIO_AUTH_TOKEN": "token-env"},
                             clear=False), \
                mock.patch.object(fake_boto3, "client", no_client, create=True):
            os.environ.pop("TWILIO_SECRET_NAME", None)
            self.assertEqual(phone.get_setting("TWILIO_AUTH_TOKEN"), "token-env")


# ---------- 운영자 Slack 공유 (2026-12-05) ----------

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
            raise AssertionError("dry_run에서는 Slack으로 보내면 안 됩니다.")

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


if __name__ == "__main__":
    unittest.main()
