"""練習用のアラーム JSON ファイルを1つ読み、必須項目がすべてあるか検査する。

使い方:  python check_alarm.py <アラーム JSON ファイルのパス>
終了コード: 0 = 受付可能 / 1 = 項目エラー / 2 = ファイル・JSON の読み込みエラーまたは使い方のエラー
"""
import json
import sys

# この実習で必ず必要なフィールド（最終的な形式は次の実験で検討）
REQUIRED_FIELDS = ["event_id", "target", "severity", "message"]
ALLOWED_SEVERITIES = ["low", "moderate", "critical"]


# ① ファイルの読み込み: ファイル → Python のデータに変えることだけをする。検査はしない。
def load_alarm(path):
    """成功したら (データ, None)、失敗したら (None, エラーメッセージ) を返す。"""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f), None
    except FileNotFoundError:
        return None, f"ファイルが見つかりません: {path}"
    except UnicodeDecodeError:
        return None, f"UTF-8 で読めないファイル: {path}"
    except json.JSONDecodeError as e:
        return None, f"JSON の形式が壊れています: {e.lineno}行目 {e.colno}文字目 ({e.msg})"
    except OSError as e:
        return None, f"ファイルを開けません: {path} ({e.strerror})"


# ② 項目の検査: すでに読み込んだデータだけを見る。ファイルのことは知らない。
def check_fields(data):
    """問題の一覧を返す。空の一覧なら合格。"""
    if not isinstance(data, dict):
        return [f"(全体): JSON オブジェクト（{{...}}）であるべきところが {type(data).__name__} 型です"]

    problems = []
    for field in REQUIRED_FIELDS:
        if field not in data:
            problems.append(f"{field}: 項目がありません")
        elif not isinstance(data[field], str):
            problems.append(f"{field}: 文字列であるべきところが {type(data[field]).__name__} の値です")
        elif data[field].strip() == "":
            problems.append(f"{field}: 値が空です")
        elif field == "severity" and data[field] not in ALLOWED_SEVERITIES:
            problems.append(f"severity: 許可されていない値 '{data[field]}'")            
    return problems

def matches_rule(alarm, rule):
    same_host = alarm["target"] == rule["target"]
    contains_keyword = rule["keyword"] in alarm["message"]
    return same_host and contains_keyword
def main():
    if len(sys.argv) != 2:
        print("使い方: python check_alarm.py <アラーム JSON ファイルのパス>")
        return 2

    data, error = load_alarm(sys.argv[1])
    if error:
        print(f"[読み込みエラー] {error}")
        return 2

    problems = check_fields(data)
    if problems:
        print("[受付不可]")
        for p in problems:
            print(f"  - {p}")
        return 1

    print("受付可能")
    print("アラームの内容:", data["message"])
    rule, rule_error = load_alarm("response_rules.json")

    if rule_error:
        print("指示の照会に失敗:", rule_error)
        return 2

    if data["target"] == rule["target"] and rule["keyword"] in data["message"]:
        print("見つかった指示:", rule["action"])
    else:
        print("一致する指示なし")
    return 0


if __name__ == "__main__":
    sys.exit(main())
