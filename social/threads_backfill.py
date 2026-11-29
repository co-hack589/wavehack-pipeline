"""Instagram に投稿済みの教育シリーズ「波予報の読み方」リールを、#01 から番号順に Threads（@wavehack_jp）へ出し直す。

  python social/threads_backfill.py --dry-run                  # 対象一覧（番号・1行目）だけ表示
  python social/threads_backfill.py --max-posts 1              # 1本だけ投稿
  python social/threads_backfill.py --interval-minutes 60 --deadline 2026-11-30T17:30:00+09:00 --budget-minutes 320

流れ（1本ごとに毎回やり直す。途中で落ちても再実行で続きから・重複なし）:
  1. IG Graph API で自分のメディア一覧を全ページ取る（id,caption,media_type,media_product_type,media_url,timestamp）
  2. 1行目に「波予報の読み方 #NN」があるリール（REELS・VIDEO）だけ。同じ番号が複数あれば古い方の1件
     （ストーリーズ・週次リール・紹介リールは1行目の形が違うので入らない）
  3. Threads の自分の投稿の本文1行目と照らし、まだ無いものを番号順に
  4. media_url から mp4 を落とし、threads_posts と同じ経路（R2 → https://wavehack.surf/api/social/threads-<hash>.mp4）で投稿
     本文は IG のキャプションを threads_posts.threads_text で Threads 用に（500字・タグ1個）
  失敗したら60秒待って1回だけ再試行。それでも駄目なら Slack に知らせて止まる（番号を飛ばさない）。

間隔: 既定60分。--deadline があれば、残りの本数が締め切りまでに収まるよう間隔を自動で詰める。
--budget-minutes（ジョブの持ち時間）を超えそうなら次を出さずに終わり、残り本数を GITHUB_OUTPUT の remaining に書く
（ワークフローがそれを見て自分自身をもう一度起動する）。

THREADS_ENABLED（通常投稿の停止スイッチ）には依存しない。投稿するかどうかは --dry-run で決める。
環境変数: IG_USER_ID / IG_ACCESS_TOKEN / IG_API_VERSION、THREADS_ACCESS_TOKEN、CLOUDFLARE_*（R2）、SLACK_BOT_TOKEN
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import slack_files  # noqa: E402
import threads_posts as T  # noqa: E402

EDU_RE = re.compile(r"波予報の読み方\s*#(\d{1,3})")
IG_FIELDS = "id,caption,media_type,media_product_type,media_url,timestamp"
MARGIN_SEC = 20 * 60  # 締め切りの手前に残す余裕（最後の1本の処理時間ぶん）
MIN_INTERVAL_SEC = 5 * 60


def log(*a) -> None:
    print(*a, flush=True)


# ---------------------------------------------------------------- Instagram
def _ig_get(url: str, token: str) -> dict:
    req = urllib.request.Request(url, headers={"Authorization": f"OAuth {token}"})
    last: Exception | None = None
    for wait in (0, 20, 60):
        if wait:
            time.sleep(wait)
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:  # エラー本文にトークンは含まれない。URL はクエリを落として出す
            last = RuntimeError(f"GET {url.split('?')[0]} -> {e.code}: {e.read().decode(errors='replace')[:300]}")
            if e.code < 500:
                break
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = RuntimeError(f"GET {url.split('?')[0]} -> {e}")
    raise last  # type: ignore[misc]


def ig_media(max_pages: int = 20) -> list[dict]:
    user = os.environ["IG_USER_ID"].strip()
    token = os.environ["IG_ACCESS_TOKEN"].strip()
    v = os.environ.get("IG_API_VERSION", "v26.0")
    url = f"https://graph.facebook.com/{v}/{user}/media?" + urllib.parse.urlencode({"fields": IG_FIELDS, "limit": "100"})
    out: list[dict] = []
    for _ in range(max_pages):
        d = _ig_get(url, token)
        out += d.get("data", [])
        url = (d.get("paging") or {}).get("next") or ""
        if not url:
            break
    return out


def edu_no(caption: str) -> int | None:
    m = EDU_RE.search(T.first_line(caption))
    return int(m.group(1)) if m else None


def edu_reels(media: list[dict]) -> list[dict]:
    """教育リールを番号順に。同じ番号は古い方の1件。各要素に no / head を足す。"""
    by_no: dict[int, dict] = {}
    for m in sorted(media, key=lambda m: m.get("timestamp") or ""):
        if m.get("media_product_type") != "REELS" or m.get("media_type") != "VIDEO":
            continue
        no = edu_no(m.get("caption") or "")
        if no is None or no in by_no:
            continue
        by_no[no] = {**m, "no": no, "head": T.first_line(m.get("caption") or "")}
    return [by_no[k] for k in sorted(by_no)]


# ---------------------------------------------------------------- Threads
def threads_heads(th: T.Threads, max_pages: int = 10) -> set[str]:
    """自分の Threads 投稿の本文1行目（全ページ）。"""
    heads: set[str] = set()
    params = {"fields": "id,text,timestamp", "limit": "100"}
    for _ in range(max_pages):
        d = th._req("GET", "me/threads", params)
        heads |= {T.first_line(m.get("text") or "") for m in d.get("data", [])}
        after = ((d.get("paging") or {}).get("cursors") or {}).get("after")
        if not after or not (d.get("paging") or {}).get("next"):
            break
        params = {**params, "after": after}
    return heads - {""}


def pending(media: list[dict], heads: set[str]) -> list[dict]:
    return [m for m in edu_reels(media) if m["head"] not in heads]


def permalink(th: T.Threads, tid: str) -> str:
    try:
        return th._req("GET", tid, {"fields": "permalink"}).get("permalink") or ""
    except T.ThreadsError:
        return ""


def download(url: str, dest: Path) -> Path:
    req = urllib.request.Request(url, headers={"User-Agent": "wavehack-pipeline"})
    with urllib.request.urlopen(req, timeout=300) as r, open(dest, "wb") as f:
        while chunk := r.read(1 << 20):
            f.write(chunk)
    if dest.stat().st_size < 10_000:
        raise RuntimeError(f"動画が小さすぎる（{dest.stat().st_size} bytes）")
    return dest


def post_one(th: T.Threads, item: dict, workdir: Path) -> str:
    """1本投稿して Threads の id を返す（既に出ていれば "posted"）。失敗は例外。"""
    body = T.threads_text(item.get("caption") or "")
    if T.first_line(body) in th.recent_heads(25):
        return "posted"
    video = download(item["media_url"], workdir / f"edu{item['no']:02d}.mp4")
    url = T.upload_video(video)
    if not T.serves_video(url):
        raise T.ThreadsError(0, f"動画 URL が動画を返さない: {url}")
    return th.publish_video(url, body)


def post_with_retry(item: dict, workdir: Path, retry_after: int = T.RETRY_AFTER_SEC) -> str | None:
    reason = ""
    for attempt in (1, 2):
        try:
            # media_url は期限つきなので、再試行では IG から取り直す
            if attempt == 2:
                fresh = next((m for m in ig_media() if m.get("id") == item["id"]), None)
                if fresh and fresh.get("media_url"):
                    item = {**item, "media_url": fresh["media_url"]}
            return post_one(T.Threads(), item, workdir)
        except Exception as e:  # noqa: BLE001
            reason = T._sanitized(e)[:300]
            log(f"::warning::Threads バックフィル #{item['no']:02d} 失敗（{attempt}/2）:", reason)
            if attempt == 1:
                time.sleep(retry_after)
    slack_files.notify(f"Threads バックフィル失敗: {item['head']} / {reason}")
    return None


# ---------------------------------------------------------------- 間隔
def next_wait(interval_sec: float, remaining: int, now: float, deadline: float | None) -> float:
    """次の1本までの待ち。締め切りがあれば、残り remaining 本が締め切り（の手前 MARGIN）までに収まるよう詰める。"""
    if remaining <= 0:
        return 0
    wait = interval_sec
    if deadline is not None:
        room = deadline - MARGIN_SEC - now
        wait = min(wait, max(room / remaining, MIN_INTERVAL_SEC))  # 間に合わなくても最低5分は空ける
    return wait


def gh_output(**kw) -> None:
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            for k, v in kw.items():
                f.write(f"{k}={v}\n")


def run(dry: bool, max_posts: int, interval_min: float, deadline: float | None, budget_min: float,
        sleep=time.sleep, clock=time.time) -> int:
    start = clock()
    th = T.Threads()
    todo = pending(ig_media(), threads_heads(th))
    log(f"Threads 未投稿の教育リール: {len(todo)}件")
    for m in todo:
        log(f"  #{m['no']:02d} {m['head']}  ({m.get('timestamp', '')[:10]})")
    if dry:
        gh_output(remaining=len(todo), posted=0)
        return 0
    posted = 0
    with tempfile.TemporaryDirectory() as tmp:
        while todo and (max_posts <= 0 or posted < max_posts):
            item = todo[0]
            tid = post_with_retry(item, Path(tmp))
            if tid is None:
                gh_output(remaining=0, posted=posted)  # 失敗したら続きは人が確かめてから
                return 1
            link = permalink(T.Threads(), tid) if tid != "posted" else ""
            log(f"Threads 投稿 #{item['no']:02d}: {tid} {link}".rstrip(), time.strftime("%H:%M"))
            posted += 1
            # 投稿済みの判定は毎回 Threads に聞き直す（他の実行と重なっても二重に出さない）
            todo = pending(ig_media(), threads_heads(T.Threads()))
            if not todo or (0 < max_posts <= posted):
                break
            wait = next_wait(interval_min * 60, len(todo), clock(), deadline)
            elapsed = clock() - start
            if elapsed + wait > budget_min * 60:
                log(f"持ち時間（{budget_min:.0f}分）を超えるのでここで終わる。残り {len(todo)}件")
                break
            log(f"次（#{todo[0]['no']:02d}）まで {wait / 60:.0f}分待つ（残り {len(todo)}件）")
            sleep(wait)
    remaining = len(todo) if not (0 < max_posts <= posted) else 0
    gh_output(remaining=remaining, posted=posted)
    log(f"今回 {posted}本投稿、残り {len(todo)}件")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="教育リールを Threads に番号順で出し直す")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max-posts", type=int, default=0, help="この実行で出す最大本数（0 = 制限なし）")
    ap.add_argument("--interval-minutes", type=float, default=60)
    ap.add_argument("--deadline", default="", help="全部出し終える締め切り（ISO 8601、例 2026-11-30T17:30:00+09:00）")
    ap.add_argument("--budget-minutes", type=float, default=320, help="この実行で使ってよい時間（ジョブの上限の手前）")
    a = ap.parse_args()
    deadline = datetime.datetime.fromisoformat(a.deadline).timestamp() if a.deadline.strip() else None
    tok = os.environ.get("THREADS_ACCESS_TOKEN", "").strip()
    if not tok:
        log("::error::THREADS_ACCESS_TOKEN がありません")
        return 1
    return run(a.dry_run, a.max_posts, a.interval_minutes, deadline, a.budget_minutes)


if __name__ == "__main__":
    raise SystemExit(main())
