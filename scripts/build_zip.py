# デプロイ用の zip を作る（Lambda のコンソールの「アップロード元 → .zip ファイル」で使う）
# テストが 1 件でも失敗したら zip を作らない → テストしていないコードをデプロイしない
# 使い方: python scripts/build_zip.py 2026-12-07-second-review
#   → build/shifty-function-2026-12-07-second-review.zip
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"  # 関数のコードの置き場所
FILES = ["lambda_function.py", "phone.py", "ai_summary.py", "slack.py"]


def main():
    label = sys.argv[1] if len(sys.argv) > 1 else "latest"
    tests = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests"], cwd=ROOT)
    if tests.returncode != 0:
        sys.exit("テストが失敗したので zip を作りません。")

    out = ROOT / "build" / f"shifty-function-{label}.zip"
    out.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as package:
        for name in FILES:
            # zip の一番上に置く → ハンドラー名 lambda_function.lambda_handler は変わらない
            package.write(SRC / name, name)
    print(f"作成: {out}")


if __name__ == "__main__":
    main()
