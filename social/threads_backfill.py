"""Instagram に投稿済みの教育シリーズ（「波予報の読み方」→「サーフィンの基本」の順。各シリーズ #01 から番号順）のリールを、 Threads（@wavehack_jp）と
Facebook ページ「Wave Hack」へ出し直す。

  python social/threads_backfill.py --dry-run --targets threads,facebook     # 対象一覧（番号・1行目・投稿先）だけ表示
  python social/threads_backfill.py --max-posts 1 --targets threads,facebook # 1回分（#01 を両方に）だけ投稿
  python social/threads_backfill.py --targets threads,facebook --interval-minutes 60 \
      --deadline 2026-11-30T17:30:00+09:00 --budget-minutes 320

流れ（1回ごとに毎回やり直す。途中で落ちても再実行で続きから・重複なし）:
  1. IG Graph API で自分のメディア一覧を全ページ取る（id,caption,media_type,media_product_type,media_url,timestamp）
  2. 1行目に「波予報の読み方 #NN」「サーフィンの基本 #NN」があるリール（REELS・VIDEO）だけ。同じシリーズ・番号が複数あれば古い方の1件。
     並びは SERIES_ORDER のシリーズ順（旧シリーズを先）、その中で番号順
     （ストーリーズ・週次リール・紹介リールは1行目の形が違うので入らない）
  3. 投稿先ごとに本文1行目で「まだ無いもの」を判定し、どこかに無い回を番号順に
  4. media_url から mp4 を1回落とし、無い投稿先にだけ出す
     Threads: threads_posts と同じ経路（R2 → https://wavehack.surf/api/social/threads-<hash>.mp4）、本文は threads_text（500字・タグ1個）
     Facebook: fb_reels と同じ（video_reels start → rupload → finish）、本文は IG のキャプションそのまま
  投稿先ごとに、失敗したら60秒待って1回だけ再試行。駄目なら Slack に知らせ、この実行ではその投稿先だけやめる
  （番号を飛ばさない。もう一方は続ける）。終了コードは 1。

間隔: 既定60分。--deadline があれば、残りの回数が締め切りまでに収まるよう間隔を自動で詰める（最低5分）。
--budget-minutes（ジョブの持ち時間）を超えそうなら次を出さずに終わり、残り件数を GITHUB_OUTPUT の remaining に書く
（ワークフローがそれを見て自分自身をもう一度起動する）。

対象一覧は1本ごとに Instagram から取り直すので、実行中に Instagram に出た新しい回も番号順の最後に入る。
通常投稿（edu/publish_edu.py）は、前の回がまだ無い・この実行が動いている間は FB / Threads に出さず保留し、
このワークフローを起動する（実行中ならその後に並ぶ）。保留された回はこちらが番号順に出す。

THREADS_ENABLED / FB_REELS_ENABLED（通常投稿の停止スイッチ）には依存しない。投稿するかどうかは --dry-run で決める。
環境変数: IG_USER_ID / IG_ACCESS_TOKEN / IG_API_VERSION、THREADS_ACCESS_TOKEN、FB_PAGE_TOKEN、CLOUDFLARE_*（R2）、SLACK_BOT_TOKEN
Facebook の制限: 3〜90秒の動画、API 投稿は24時間で30本まで（通常の投稿と合算）。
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
import fb_reels as F  # noqa: E402
import threads_posts as T  # noqa: E402

# 教育シリーズ（古い順）。edu/publish_edu.SERIES と同じ名前にする
SERIES_ORDER = ("波予報の読み方", "サーフィンの基本")
EDU_RE = re.compile(r"(" + "|".join(map(re.escape, SERIES_ORDER)) + r")\s*#(\d{1,3})")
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


def edu_key(caption: str) -> tuple[str, int] | None:
    """1行目の（シリーズ名, 番号）。教育リールでなければ None。"""
    m = EDU_RE.search(T.first_line(caption))
    return (m.group(1), int(m.group(2))) if m else None


def edu_no(caption: str) -> int | None:
    k = edu_key(caption)
    return k[1] if k else None


def edu_reels(media: list[dict]) -> list[dict]:
    """教育リールをシリーズ順（SERIES_ORDER）→ 番号順に。同じシリーズ・番号は古い方の1件。各要素に series / no / head を足す。"""
    by_key: dict[tuple[int, int], dict] = {}
    for m in sorted(media, key=lambda m: m.get("timestamp") or ""):
        if m.get("media_product_type") != "REELS" or m.get("media_type") != "VIDEO":
            continue
        k = edu_key(m.get("caption") or "")
        if k is None:
            continue
        key = (SERIES_ORDER.index(k[0]), k[1])
        if key in by_key:
            continue
        by_key[key] = {**m, "series": k[0], "no": k[1], "head": T.first_line(m.get("caption") or "")}
    return [by_key[k] for k in sorted(by_key)]


# ---------------------------------------------------------------- 投稿先
def download(url: str, dest: Path) -> Path:
    req = urllib.request.Request(url, headers={"User-Agent": "wavehack-pipeline"})
    with urllib.request.urlopen(req, timeout=300) as r, open(dest, "wb") as f:
        while chunk := r.read(1 << 20):
            f.write(chunk)
    if dest.stat().st_size < 10_000:
        raise RuntimeError(f"動画が小さすぎる（{dest.stat().st_size} bytes）")
    return dest


class ThreadsTarget:
    name = "threads"
    label = "Threads"

    def heads(self, max_pages: int = 10) -> set[str]:
        """自分の Threads 投稿の本文1行目（全ページ）。"""
        th = T.Threads()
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

    def post(self, video: Path, caption: str) -> str:
        th = T.Threads()
        body = T.threads_text(caption)
        if T.first_line(body) in th.recent_heads(25):
            return "posted"
        url = T.upload_video(video)
        if not T.serves_video(url):
            raise T.ThreadsError(0, f"動画 URL が動画を返さない: {url}")
        return th.publish_video(url, body)

    def link(self, pid: str) -> str:
        try:
            return T.Threads()._req("GET", pid, {"fields": "permalink"}).get("permalink") or ""
        except Exception:  # noqa: BLE001
            return ""

    def sanitize(self, e: Exception) -> str:
        return T._sanitized(e)


class FacebookTarget:
    name = "facebook"
    label = "Facebook"

    def heads(self, max_pages: int = 10) -> set[str]:
        """ページのリールの description 1行目（全ページ）。"""
        fb = F.FBReels()
        url = f"https://graph.facebook.com/{fb.v}/{fb.page}/video_reels?fields=description&limit=100"
        heads: set[str] = set()
        for _ in range(max_pages):
            d = fb._req("GET", url)
            heads |= {F.first_line(m.get("description") or "") for m in d.get("data", [])}
            url = (d.get("paging") or {}).get("next") or ""
            if not url:
                break
        return heads - {""}

    def post(self, video: Path, caption: str) -> str:
        fb = F.FBReels()
        if F.first_line(caption) in fb.recent_heads(25):
            return "posted"
        return fb.publish_reel(video, caption)

    def link(self, pid: str) -> str:
        try:
            fb = F.FBReels()
            u = fb._req("GET", f"https://graph.facebook.com/{fb.v}/{pid}?fields=permalink_url").get("permalink_url") or ""
            return ("https://www.facebook.com" + u) if u.startswith("/") else u
        except Exception:  # noqa: BLE001
            return ""

    def sanitize(self, e: Exception) -> str:
        return F._sanitized(e)


TARGETS = {"threads": ThreadsTarget, "facebook": FacebookTarget}


def plan(media: list[dict], heads: dict[str, set[str]]) -> list[dict]:
    """番号順に、まだ出ていない投稿先（missing）がある回だけ。投稿先ごとに「まだ無いもの」を判定する。"""
    out = []
    for m in edu_reels(media):
        missing = [t for t, h in heads.items() if m["head"] not in h]
        if missing:
            out.append({**m, "missing": missing})
    return out


def backfill_caption(caption: str) -> str:
    """まとめて出すので「次回 #NN は…毎日18時に更新」の予告行は外す（1行目は重複判定に使うので残す）。"""
    lines = caption.split("\n")
    keep = lines[:1] + [l for l in lines[1:] if not l.lstrip().startswith("次回")]
    return "\n".join(keep).replace("\n\n\n", "\n\n").strip()


def post_with_retry(target, item: dict, workdir: Path, retry_after: int = T.RETRY_AFTER_SEC) -> str | None:
    """1つの投稿先に1本。失敗したら retry_after 待って1回だけ再試行（動画は IG から取り直す）。駄目なら Slack に知らせて None。"""
    reason = ""
    for attempt in (1, 2):
        try:
            if attempt == 2 or not item.get("_video"):
                url = item.get("media_url")
                if attempt == 2:  # media_url は期限つき
                    fresh = next((m for m in ig_media() if m.get("id") == item["id"]), None)
                    url = (fresh or {}).get("media_url") or url
                if not url:
                    raise RuntimeError("IG の media_url が無い（著作権のある音源などで取れない可能性）")
                item["_video"] = download(url, workdir / f"edu{SERIES_ORDER.index(item.get('series') or SERIES_ORDER[0])}-{item['no']:02d}.mp4")
            return target.post(item["_video"], backfill_caption(item.get("caption") or ""))
        except Exception as e:  # noqa: BLE001  片方の投稿先の失敗で他方を止めない
            reason = target.sanitize(e)[:300]
            log(f"::warning::{target.label} バックフィル #{item['no']:02d} 失敗（{attempt}/2）:", reason)
            if attempt == 1:
                time.sleep(retry_after)
    slack_files.notify(f"{target.label} バックフィル失敗: {item['head']} / {reason}")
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
        targets: list[str] | None = None, sleep=time.sleep, clock=time.time) -> int:
    start = clock()
    active = {n: TARGETS[n]() for n in (targets or ["threads"])}
    failed: list[str] = []

    def todo_now() -> list[dict]:
        return plan(ig_media(), {n: t.heads() for n, t in active.items()})

    todo = todo_now()
    log(f"未投稿の教育リール（{', '.join(active)}）: {len(todo)}件")
    for m in todo:
        log(f"  #{m['no']:02d} {m['head']}  ({m.get('timestamp', '')[:10]})  → {', '.join(m['missing'])}"
            + ("" if m.get("media_url") else "  ※media_url なし"))
    for n in active:
        log(f"  {n}: {sum(n in m['missing'] for m in todo)}件")
    if dry:
        gh_output(remaining=len(todo), posted=0, failed="")
        return 0
    posted = 0
    with tempfile.TemporaryDirectory() as tmp:
        while todo and (max_posts <= 0 or posted < max_posts):
            item = todo[0]
            for n in item["missing"]:
                pid = post_with_retry(active[n], item, Path(tmp))
                if pid is None:  # この実行ではこの投稿先をやめる（番号を飛ばさない）。他の投稿先は続ける
                    failed.append(n)
                    del active[n]
                    continue
                link = active[n].link(pid) if pid != "posted" else ""
                log(f"{active[n].label} 投稿 #{item['no']:02d}: {pid} {link}".rstrip(), time.strftime("%H:%M"))
            posted += 1
            if not active:
                break
            # 投稿済みの判定は毎回聞き直す（他の実行と重なっても二重に出さない）
            todo = todo_now()
            if not todo or (0 < max_posts <= posted):
                break
            wait = next_wait(interval_min * 60, len(todo), clock(), deadline)
            if clock() - start + wait > budget_min * 60:
                log(f"持ち時間（{budget_min:.0f}分）を超えるのでここで終わる。残り {len(todo)}件")
                break
            log(f"次（#{todo[0]['no']:02d}）まで {wait / 60:.0f}分待つ（残り {len(todo)}件）")
            sleep(wait)
            # 投稿直後は Facebook の一覧に出るのが遅れることがある（11/29 実測で1分弱）。待った後に聞き直してから出す
            todo = todo_now()
    remaining = 0 if (0 < max_posts <= posted) or not active else len(todo)
    gh_output(remaining=remaining, posted=posted, failed=",".join(failed))
    log(f"今回 {posted}回分を投稿、残り {len(todo)}件" + (f"、失敗で止めた投稿先: {', '.join(failed)}" if failed else ""))
    return 1 if failed else 0


def main() -> int:
    ap = argparse.ArgumentParser(description="教育リールを Threads に番号順で出し直す")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max-posts", type=int, default=0, help="この実行で出す最大本数（0 = 制限なし）")
    ap.add_argument("--interval-minutes", type=float, default=60)
    ap.add_argument("--deadline", default="", help="全部出し終える締め切り（ISO 8601、例 2026-11-30T17:30:00+09:00）")
    ap.add_argument("--budget-minutes", type=float, default=320, help="この実行で使ってよい時間（ジョブの上限の手前）")
    ap.add_argument("--targets", default="threads", help="投稿先（カンマ区切り）: threads,facebook")
    a = ap.parse_args()
    targets = [t.strip() for t in a.targets.split(",") if t.strip()]
    if not targets or any(t not in TARGETS for t in targets):
        log(f"::error::--targets は {', '.join(TARGETS)} から選ぶ: {a.targets}")
        return 2
    deadline = datetime.datetime.fromisoformat(a.deadline).timestamp() if a.deadline.strip() else None
    need = {"threads": "THREADS_ACCESS_TOKEN", "facebook": "FB_PAGE_TOKEN"}
    for t in targets:
        if not os.environ.get(need[t], "").strip():
            log(f"::error::{need[t]} がありません")
            return 1
    return run(a.dry_run, a.max_posts, a.interval_minutes, deadline, a.budget_minutes, targets)


if __name__ == "__main__":
    raise SystemExit(main())
