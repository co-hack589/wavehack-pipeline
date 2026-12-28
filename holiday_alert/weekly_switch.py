"""木曜の週末リール（weekly-reel.yml）を連休版に切り替える週かどうか。正本は holidays.json。

その週の土日のどちらかが enabled な連休版の days に入っていれば、木曜リールは投稿しない（連休版が代わりに出る）。

  python holiday_alert/weekly_switch.py check --saturday 2027-01-02     # 重なる版の key を空白区切りで出す（なければ空）
  python holiday_alert/weekly_switch.py notify --saturday 2027-01-02    # 止めたことを #wave-hack-report に一言（週に1回だけ）

notify は R2 の holiday-reels/weekly-switch-<土曜>.json で出し済みを覚える（木曜に3回起動しても1回だけ）。
環境変数（notify）: CLOUDFLARE_ACCOUNT_ID / CLOUDFLARE_API_TOKEN / SLACK_BOT_TOKEN
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for d in ("holiday_alert", "swell_alert", "reel", "social"):
    sys.path.insert(0, str(ROOT / d))
import holiday_judge as H  # noqa: E402


def switch_keys(saturday: date, cfg: dict | None = None) -> list[str]:
    return [e["key"] for e in H.weekend_switch(cfg or H.load_config(), saturday)]


def marker_key(saturday: date) -> str:
    return f"holiday-reels/weekly-switch-{saturday:%Y%m%d}.json"


def message(saturday: date, cfg: dict | None = None) -> str:
    eds = H.weekend_switch(cfg or H.load_config(), saturday)
    names = "、".join(f"{e['title']}（{e['key']}・{date.fromisoformat(e['publish']):%-m/%-d} にカード）" for e in eds)
    sunday = saturday + timedelta(days=1)
    return (f":arrows_counterclockwise: 今週の木曜の週末リール（{saturday:%-m/%-d}〜{sunday:%-m/%-d} の週末）は"
            f"連休版と重なるので投稿しません。代わりに連休版: {names}")


def notify(saturday: date) -> str:
    import swell_job as SJ
    if not switch_keys(saturday):
        return "none"
    work = Path(tempfile.mkdtemp(prefix="weekly-switch-"))
    key = marker_key(saturday)
    if SJ.r2_json(key, work):
        print("今週はもう知らせ済み", flush=True)
        return "already"
    channel = os.environ.get("HOLIDAY_REEL_CHANNEL", "").strip() or SJ.REPORT_CHANNEL
    ts = SJ.post(channel, message(saturday), mention=True)
    SJ.r2_put_json({"saturday": saturday.isoformat(), "keys": switch_keys(saturday), "ts": ts,
                    "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}, key, work)
    return "posted"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["check", "notify"])
    ap.add_argument("--saturday", required=True, help="週末リールの土曜 YYYY-MM-DD")
    a = ap.parse_args()
    sat = date.fromisoformat(a.saturday)
    if a.cmd == "check":
        print(" ".join(switch_keys(sat)))
    else:
        print(notify(sat))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
