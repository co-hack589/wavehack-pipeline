"""週次リールの投稿開始時刻まで待つ。
  週末版（既定）: 対象の土曜の2日前＝木曜 18:00 JST から。土曜 9:00 を過ぎていれば publish=false
  平日版（--mode weekday）: 対象の火曜の前日＝月曜 17:30 JST から。火曜 9:00 を過ぎていれば publish=false
時刻の決まりは reel/reel_mode.py の post_window にまとめてある。

GitHub Actions の1ジョブは最長6時間なので、朝に動画を作ってから投稿開始（18:00 / 17:30）まで待つときは
--cap で1ジョブ内の待ち時間を区切り、次のジョブで残りを待つ。

  python reel/wait_until_post.py --saturday 2026-10-17 [--cap 秒] [--now]
  python reel/wait_until_post.py --mode weekday --first-day 2026-12-08 [--cap 秒] [--now]
"""
from __future__ import annotations

import argparse
import datetime
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reel_mode as RM  # noqa: E402

JST = RM.JST


def decide(mode: str, first: datetime.date, now: datetime.datetime, post_now: bool = False) -> tuple[bool, float]:
    """(投稿してよいか, 待つ秒数)。期限を過ぎていれば (False, 0)。"""
    start, deadline = RM.post_window(mode, first)
    if now >= deadline:
        return False, 0.0
    if now < start and not post_now:
        return True, (start - now).total_seconds()
    return True, 0.0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=RM.MODES, default=RM.WEEKEND)
    ap.add_argument("--saturday", help="週末版の土曜 YYYY-MM-DD")
    ap.add_argument("--first-day", help="平日版の火曜 YYYY-MM-DD")
    ap.add_argument("--cap", type=float, help="このジョブで待つ最大秒数（残りは次のジョブで待つ）")
    ap.add_argument("--now", action="store_true", help="待たずに投稿する（手動実行の post_now）")
    a = ap.parse_args()
    given = a.saturday if a.mode == RM.WEEKEND else a.first_day
    if not given:
        ap.error("--saturday（週末版）か --first-day（平日版）が必要です")
    first = datetime.date.fromisoformat(given)
    start, deadline = RM.post_window(a.mode, first)
    now = datetime.datetime.now(JST)
    ok, wait = decide(a.mode, first, now, a.now)
    if not ok:
        print(f"{now:%m/%d %H:%M} は投稿期限 {deadline:%m/%d %H:%M} を過ぎているので投稿しない")
    elif wait > 0:
        if a.cap is not None:
            wait = min(wait, a.cap)
        print(f"{start:%m/%d %H:%M} に向けて {wait:.0f} 秒待つ（開始まで残り {(start - now).total_seconds():.0f} 秒）", flush=True)
        time.sleep(wait)
    else:
        print("待たずに投稿する")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"publish={'true' if ok else 'false'}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
