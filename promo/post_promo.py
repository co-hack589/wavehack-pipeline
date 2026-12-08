"""紹介リールを promo/schedule.json の日付どおりに投稿する（動画は R2 wavehack-data/promo-src/ に置いてある）。

  python promo/post_promo.py --pick            # 今日（JST）の投稿があり未投稿なら動画名を出力
  python promo/post_promo.py --video promo2.mp4 --file work/promo2.mp4

crosspost: ["facebook", "threads"] を持つ投稿は、Instagram に出したあと同じ動画を Facebook ページ・Threads にも出す
（その投稿だけは FB_REELS_ENABLED / THREADS_ENABLED に関係なく出す。Threads の本文は threads_caption があればそれ、無ければ caption を 500 字に縮めたもの）。

after_app_version を持つ投稿は、date 以降で App Store の公開中の版がその版以上になった最初の日に投稿する
（iTunes lookup API で確認。例: 新機能の紹介リールを、その機能が入った版の公開後に出す）。
選ぶのは date から AFTER_VERSION_WINDOW_DAYS 日まで。投稿済みかは Instagram の直近 POSTED_LOOKBACK 件のキャプション1行目で見る。
（2026-12-08: 直近30件だけを見ていたため、投稿数が増えて11月末の2本が30件より古くなり、同じリールを再投稿した）
"""
from __future__ import annotations

import argparse
import datetime
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "edu"))
sys.path.insert(0, str(HERE.parent / "reel"))
from publish_edu import publish  # noqa: E402
from publish_reels import IG  # noqa: E402
sys.path.insert(0, str(HERE.parent / "social"))
import os  # noqa: E402
import fb_reels  # noqa: E402
import threads_posts  # noqa: E402

JST = datetime.timezone(datetime.timedelta(hours=9))
AFTER_VERSION_WINDOW_DAYS = 30
POSTED_LOOKBACK = 300  # 30日分の投稿（週次・平日リール各9本＋教育・波レポートなど）より十分多く
APP_ID = "6793724234"


def live_app_version() -> tuple[int, ...] | None:
    """App Store（日本）で公開中の版。取れなければ None（投稿しない側に倒す）"""
    import urllib.request
    try:
        with urllib.request.urlopen(f"https://itunes.apple.com/lookup?id={APP_ID}&country=jp", timeout=20) as r:
            v = json.load(r)["results"][0]["version"]
        return tuple(int(x) for x in v.split("."))
    except Exception as e:  # noqa: BLE001
        print(f"app version lookup failed: {e}", file=sys.stderr)
        return None


def due(p: dict, today: str) -> bool:
    # done: true は投稿を終えた印。Instagram から消した投稿は投稿済み判定に出てこないので、これで二度と選ばない
    if p.get("done"):
        return False
    if "after_app_version" not in p:
        return p["date"] == today
    if today < p["date"]:
        return False
    last = datetime.date.fromisoformat(p["date"]) + datetime.timedelta(days=AFTER_VERSION_WINDOW_DAYS)
    if today > last.isoformat():
        return False
    live = live_app_version()
    return live is not None and live >= tuple(int(x) for x in p["after_app_version"].split("."))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pick", action="store_true")
    ap.add_argument("--video")
    ap.add_argument("--file", type=Path)
    a = ap.parse_args()
    posts = json.loads((HERE / "schedule.json").read_text(encoding="utf-8"))["posts"]
    ig = IG()
    posted = {c.split("\n", 1)[0] for c in ig.recent_captions(POSTED_LOOKBACK)}
    if a.pick:
        today = datetime.datetime.now(JST).date().isoformat()
        # crosspost を持つ投稿は Instagram に出たあとも選ぶ（Facebook・Threads は各自で投稿済みかを見て二重投稿しない）
        print(next((p["video"] for p in posts if (p["caption"].split("\n", 1)[0] not in posted or p.get("crosspost")) and due(p, today)), ""))
        return 0
    p = next(p for p in posts if p["video"] == a.video)
    if p["caption"].split("\n", 1)[0] in posted:
        print("Instagram は投稿済み")
    else:
        print("published", publish(ig, a.file, p["caption"], 2500))
    cross = p.get("crosspost") or []
    if "facebook" in cross:
        os.environ["FB_REELS_ENABLED"] = "true"
        print("facebook", fb_reels.crosspost(a.file, p["caption"]))
    if "threads" in cross:
        os.environ["THREADS_ENABLED"] = "true"
        print("threads", threads_posts.crosspost(a.file, p.get("threads_caption") or p["caption"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
