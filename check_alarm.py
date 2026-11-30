"""연습용 알람 JSON 파일 하나를 읽고, 필수 항목이 다 있는지 검사한다.

사용법:  python check_alarm.py <알람 JSON 파일 경로>
종료 코드: 0 = 접수 가능 / 1 = 항목 오류 / 2 = 파일·JSON 읽기 오류 또는 사용법 오류
"""
import json
import sys

# 이번 실습에서 반드시 있어야 하는 필드 (최종 형식은 다음 실험에서 검토)
REQUIRED_FIELDS = ["event_id", "target", "severity", "message"]
ALLOWED_SEVERITIES = ["low", "moderate", "critical"]


# ① 파일 읽기: 파일 → 파이썬 데이터로 바꾸는 일만 한다. 검사는 안 한다.
def load_alarm(path):
    """성공하면 (데이터, None), 실패하면 (None, 오류메시지)를 돌려준다."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f), None
    except FileNotFoundError:
        return None, f"파일을 찾을 수 없음: {path}"
    except UnicodeDecodeError:
        return None, f"UTF-8로 읽을 수 없는 파일: {path}"
    except json.JSONDecodeError as e:
        return None, f"JSON 형식이 깨짐: {e.lineno}번째 줄 {e.colno}번째 글자 ({e.msg})"
    except OSError as e:
        return None, f"파일을 열 수 없음: {path} ({e.strerror})"


# ② 항목 검사: 이미 읽어 온 데이터만 본다. 파일은 모른다.
def check_fields(data):
    """문제 목록을 돌려준다. 빈 목록이면 통과."""
    if not isinstance(data, dict):
        return [f"(전체): JSON 객체({{...}})여야 하는데 {type(data).__name__} 형태임"]

    problems = []
    for field in REQUIRED_FIELDS:
        if field not in data:
            problems.append(f"{field}: 항목이 없음")
        elif not isinstance(data[field], str):
            problems.append(f"{field}: 문자열이어야 하는데 {type(data[field]).__name__} 값임")
        elif data[field].strip() == "":
            problems.append(f"{field}: 값이 비어 있음")
        elif field == "severity" and data[field] not in ALLOWED_SEVERITIES:
            problems.append(f"severity: 허용하지 않는 값 '{data[field]}'")            
    return problems

def matches_rule(alarm, rule):
    same_host = alarm["target"] == rule["target"]
    contains_keyword = rule["keyword"] in alarm["message"]
    return same_host and contains_keyword
def main():
    if len(sys.argv) != 2:
        print("사용법: python check_alarm.py <알람 JSON 파일 경로>")
        return 2

    data, error = load_alarm(sys.argv[1])
    if error:
        print(f"[읽기 오류] {error}")
        return 2

    problems = check_fields(data)
    if problems:
        print("[접수 불가]")
        for p in problems:
            print(f"  - {p}")
        return 1

    print("접수 가능")
    print("알람 내용:", data["message"])
    rule, rule_error = load_alarm("response_rules.json")

    if rule_error:
        print("지시 조회 실패:", rule_error)
        return 2

    if data["target"] == rule["target"] and rule["keyword"] in data["message"]:
        print("찾은 지시:", rule["action"])
    else:
        print("일치하는 지시 없음")
    return 0


if __name__ == "__main__":
    sys.exit(main())
