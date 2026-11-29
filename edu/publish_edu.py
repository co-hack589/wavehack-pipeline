"""教育シリーズのリールを Instagram に投稿する（週次リールの publish_reels.IG を流用）。

第2弾（#11〜）は、運営者が Slack で許可した台本だけを wavehack-api のキュー（/social/ideas）から取って作る。
  python edu/publish_edu.py --next [--idea-id ID] [--dry-run]
      次に作る回を API から取り、edu/out/epNN.json（台本 + no）を書く。今日すでに教育リールを投稿済みなら何もしない。
      前日に予告したまま投稿しなかった回（status=preview）があれば、そちらを先に出す。
  python edu/publish_edu.py --preview --id ID --ep edu/out/ep11.json --video edu/out/ep11.mp4 --date 2026-11-16 [--now]
      動画を運営者が見られる URL に置き、POST /preview（予定時刻は当日 18:00 JST）。止められていれば previewed=false
  python edu/publish_edu.py --id ID --ep edu/out/ep11.json --video edu/out/ep11.mp4 [--story edu/out/story.jpg]
      投稿直前に GET /social/ideas/:id で状態を確かめ、preview のときだけ投稿 → POST /posted（失敗は POST /failed）
  python edu/publish_edu.py --ep edu/episodes/ep02.json --dry-run      # キャプションだけ表示
第1弾（edu/episodes/ep01〜10.json）は手本として残す。番号順に選ぶ仕組み（旧 --pick）は再投稿を防ぐため廃止した。
キャプションは ep*.json の caption から組み立てる。同じ1行目の投稿があれば投稿せず、その投稿を記録する。
環境変数: IG_USER_ID / IG_ACCESS_TOKEN / WAVEHACK_API_URL / WAVEHACK_CRON_SECRET
  FB_PAGE_TOKEN / FB_REELS_ENABLED — Instagram に出せたら同じ動画・キャプションを Facebook ページにも出す（social/fb_reels.py）
  THREADS_ACCESS_TOKEN / THREADS_ENABLED — 同じく Threads にも出す（social/threads_posts.py）
    FB / Threads は番号順に出す: その投稿先に前の回（#N-1）がまだ無い・threads-backfill が実行中なら出さずに保留し、
    Slack に知らせて threads-backfill を起動する（GH_TOKEN。バックフィルが後から番号順に出す）
  SLACK_BOT_TOKEN — あれば予告のあと、予告と同じスレッドに mp4 を直接上げる（Slack 内で再生できる。無い・失敗ならリンクのみ）
  EDU_PREVIEW_MODE — run（既定。GitHub Actions の実行ページ＝動画の artifact）/ r2（R2 social/ に mp4 を置き
                     https://wavehack.surf/api/social/<file> で配信。フロントの /api/social が mp4 に対応してから使う）
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "reel"))
sys.path.insert(0, str(HERE.parent / "social"))
import fb_reels  # noqa: E402
import slack_files  # noqa: E402
import threads_posts  # noqa: E402
from slack_files import share_video  # noqa: E402
from social_api import SocialApi  # noqa: E402
from publish_reels import COVER_BASE_URL, IG, publish_story  # noqa: E402

JST = datetime.timezone(datetime.timedelta(hours=9))
# シリーズごとの1行目の絵文字とハッシュタグ（Threads は先頭の1個だけ使うので、シリーズ名のタグを先頭に置く）。
# 番号はシリーズごとに #01 から（台本の script.series で決まる）。並びは threads_backfill.SERIES_ORDER と同じ（古い順）
OLD_SERIES = "波予報の読み方"
SERIES = {
    OLD_SERIES: {"emoji": "🌊", "tags": "#波予報の読み方 #波情報 #波予報 #サーフィン #サーフィン初心者 #サーフィン上達 #surfjapan #wavehack"},
    "サーフィンの基本": {"emoji": "🏄", "tags": "#サーフィンの基本 #サーフィン #サーフィン初心者 #サーフィン上達 #サーフボード #surfjapan #wavehack"},
}
TAGS = SERIES[OLD_SERIES]["tags"]
HEAD = "🌊 波予報の読み方 #"  # 旧シリーズの1行目の頭（互換のため残す）
HEADS = tuple(f"{v['emoji']} {k} #" for k, v in SERIES.items())


def series_of(ep: dict) -> str:
    s = ep.get("series") or OLD_SERIES
    if s not in SERIES:
        raise SystemExit(f"知らないシリーズ「{s}」（edu/publish_edu.SERIES に足す）")
    return s


def head_prefix(ep: dict) -> str:
    s = series_of(ep)
    return f"{SERIES[s]['emoji']} {s} #"


def head_line(ep: dict) -> str:
    return f"{head_prefix(ep)}{ep['no']:02d}｜{ep['title']}"
# rupload が一時的に 400 ProcessingFailedError を返すことが多い（教育リールは初回に多い）ので、間隔を伸ばして送り直す
RETRY_WAITS = (120, 300, 900)


def caption(ep: dict) -> str:
    head = head_line(ep)
    body = ep.get("caption") or "\n".join(s["say"] for s in ep["scenes"][:-1])
    if ep.get("next"):
        tail = f"次回 #{ep['no'] + 1:02d} は「{ep['next']}」。毎日18時に更新（木曜は週末の波予想）"
    elif series_of(ep) == OLD_SERIES and ep["no"] <= 10:
        tail = "シリーズ全10回、最後までありがとうございました。"
    else:  # 第2弾: 締めの呼びかけは下の「保存して、次の海選びに。」の1回だけ（フォローは動画の締め画面で見せる）
        tail = ""
    return "\n".join([head, "", body, "", tail, "保存して、次の海選びに。", f"※ {ep['source']}" if ep.get("source") else "", "", SERIES[series_of(ep)]["tags"]]).replace("\n\n\n", "\n\n")


def first_line(text: str) -> str:
    return text.split("\n", 1)[0]


class Held(Exception):
    """投稿の途中で運営者に止められた"""


def publish(ig: IG, video: Path, text: str, thumb_ms: int, waits: tuple[int, ...] = RETRY_WAITS,
            still_ok=None) -> str:
    # 同じファイルは何度送っても ProcessingFailedError になることがあるので、変換し直した版があれば交互に送る
    alt = video.with_name(video.stem + "-alt.mp4")
    files = [video, alt] if alt.exists() else [video]
    """still_ok: 公開の直前と送り直しの前に呼び、False なら Held を投げて公開しない。"""
    base = f"https://graph.facebook.com/{ig.v}"
    head = first_line(text)
    tries = len(waits) + 1
    for attempt in range(1, tries + 1):
        try:
            params = {"media_type": "REELS", "upload_type": "resumable", "caption": text, "share_to_feed": "true", "thumb_offset": str(thumb_ms)}
            container = ig._req("POST", f"{base}/{ig.user}/media", urllib.parse.urlencode(params).encode())["id"]
            f = files[(attempt - 1) % len(files)]
            print("送る動画:", f.name, flush=True)
            ig._req("POST", f"https://rupload.facebook.com/ig-api-upload/{ig.v}/{container}", f.read_bytes(),
                    {"offset": "0", "file_size": str(f.stat().st_size)})
            for _ in range(60):
                st = ig._req("GET", f"{base}/{container}?fields=status_code,status")
                if st.get("status_code") == "FINISHED":
                    break
                if st.get("status_code") in ("ERROR", "EXPIRED"):
                    raise SystemExit(f"container {container}: {st}")
                time.sleep(10)
            if still_ok and not still_ok():
                raise Held()
            return ig._req("POST", f"{base}/{ig.user}/media_publish", urllib.parse.urlencode({"creation_id": container}).encode())["id"]
        except SystemExit as e:
            print(f"投稿失敗 ({attempt}/{tries}):", str(e)[:300], flush=True)
            if attempt == tries:
                # 11/16: エラーで返ってきた試行が、少し遅れて公開されていたことがある。最後にもう一度確かめる
                time.sleep(180)
                if head in {first_line(c) for c in ig.recent_captions(10)}:
                    print("エラーで返ってきたが公開されていた", flush=True)
                    return "posted"
                raise
            print(f"{waits[attempt - 1]} 秒待って送り直す", flush=True)
            time.sleep(waits[attempt - 1])
            if still_ok and not still_ok():
                raise Held()
            if head in {first_line(c) for c in ig.recent_captions(10)}:
                return "posted"  # 応答だけ失敗して実は公開済みなら二重投稿しない
    raise SystemExit("unreachable")


# ---------------------------------------------------------------- Instagram の投稿の確認
def recent_media(ig: IG, limit: int = 100) -> list[dict]:
    return ig._req("GET", f"https://graph.facebook.com/{ig.v}/{ig.user}/media?fields=id,caption,timestamp,permalink&limit={limit}").get("data", [])


def posted_today(media: list[dict], now: datetime.datetime | None = None) -> bool:
    """今日（JST）すでに教育リールを投稿したか。Instagram の投稿日時で判定する（API 経由でない投稿も数える）。"""
    today = (now or datetime.datetime.now(JST)).date()
    for m in media:
        if first_line(m.get("caption") or "").startswith(HEADS):
            if datetime.datetime.strptime(m["timestamp"], "%Y-%m-%dT%H:%M:%S%z").astimezone(JST).date() == today:
                return True
    return False


def find_media(media: list[dict], head: str) -> tuple[str, str] | None:
    m = next((m for m in media if first_line(m.get("caption") or "") == head), None)
    return (m["id"], m.get("permalink", "")) if m else None


# ---------------------------------------------------------------- API の台本 → レンダリング用の ep JSON
def series_no(media: list[dict] | None, ep: dict) -> int:
    """旧シリーズ以外の回の番号（シリーズ内で #01 から）。Instagram の投稿から決める:
    同じシリーズ・同じ題が投稿済みならその番号（記録できていなかった回を二重に出さない）、無ければ最大の番号 + 1。"""
    if media is None:
        raise SystemExit(f"「{series_of(ep)}」の番号は Instagram の投稿一覧から決める（media が要る）")
    prefix = head_prefix(ep)
    nos = {}
    for m in media:
        h = first_line(m.get("caption") or "")
        mt = re.match(re.escape(prefix) + r"(\d{1,3})｜(.*)$", h)
        if mt:
            nos[mt.group(2).strip()] = int(mt.group(1))
    if ep.get("title", "").strip() in nos:
        return nos[ep["title"].strip()]
    return max(nos.values(), default=0) + 1


def episode(idea: dict, media: list[dict] | None = None) -> dict:
    """API の idea から render_edu.py 用の ep を作る。
    no は画面・キャプションの番号（シリーズ内の番号）。episode_no は API の通し番号（投稿直前の照合に使う）。
    旧シリーズ「波予報の読み方」は no = episode_no（これまでどおり）。新しいシリーズは series_no で #01 から数える。"""
    script = idea.get("script")
    if isinstance(script, str):
        script = json.loads(script)
    if not script or not idea.get("episode_no"):
        raise SystemExit(f"idea {idea.get('id')}: script か episode_no がありません")
    gno = int(idea["episode_no"])
    ep = {"no": gno, **{k: v for k, v in script.items() if k not in ("no", "episode_no")}, "episode_no": gno}
    if series_of(ep) != OLD_SERIES:
        ep["no"] = series_no(media, ep)
    sc = ep.get("scenes") or []
    if gno > 10 and sc and sc[-1].get("kind") == "next":
        from edu_rules import END_SAY
        sc[-1] = {**sc[-1], "say": END_SAY}
    return ep


def choose(api: SocialApi, media: list[dict], idea_id: str | None = None, dry: bool = False) -> dict | None:
    """次に作る回（idea の全体）を返す。無ければ None。"""
    if not dry and posted_today(media):
        print("今日はすでに教育リールを投稿済み")
        return None
    if idea_id:
        return api.get_idea(idea_id)
    # 予告したのに投稿していない回（23時を過ぎて見送った・途中で止まった）を先に出す
    left = sorted((i for i in api.list_ideas() if i.get("kind") == "edu" and i.get("status") in ("preview", "failed")),
                  key=lambda i: (i.get("episode_no") or 0, i.get("seq") or 0))
    for lo in left:
        idea = api.get_idea(lo["id"])
        head = first_line(caption(episode(idea, media)))
        found = find_media(media, head)
        if found:  # 投稿はできていたが記録できていなかった
            print("投稿済みなので記録だけする:", head)
            if not dry:
                api.posted(idea["id"], *found)
            continue
        print("前回予告した回を出す:", head)
        return idea
    return api.next_idea("edu")


def gh_output(**kw) -> None:
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            for k, v in kw.items():
                f.write(f"{k}={v}\n")


# ---------------------------------------------------------------- 予告（Slack の予告文は API 側が出す。動画ファイルはここから上げる）
def preview_url(ep: dict, video: Path) -> str:
    mode = os.environ.get("EDU_PREVIEW_MODE", "run")
    if mode == "r2":
        key = f"edu-{int(ep.get('episode_no') or ep['no']):02d}-{os.environ.get('GITHUB_RUN_ID', datetime.datetime.now(JST).strftime('%Y%m%d%H%M'))}.mp4"
        subprocess.run(["npx", "-y", "wrangler@4", "r2", "object", "put", f"wavehack-data/social/{key}",
                        "--file", str(video), "--content-type", "video/mp4", "--remote"], check=True, capture_output=True)
        return f"{COVER_BASE_URL}/{key}"
    run = os.environ.get("GITHUB_RUN_ID")
    if not run:
        raise SystemExit("GITHUB_RUN_ID が無いため予告の URL を作れません（EDU_PREVIEW_MODE=r2 を使う）")
    return f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{run}"


def scheduled_at(date: str, now: bool = False) -> str:
    if now:
        return datetime.datetime.now(JST).replace(microsecond=0).isoformat()
    return datetime.datetime.combine(datetime.date.fromisoformat(date), datetime.time(18, 0), JST).isoformat()


def do_preview(api: SocialApi, idea_id: str, ep: dict, video: Path, date: str, now: bool = False) -> bool:
    ok = api.preview(idea_id, preview_url(ep, video), scheduled_at(date, now))
    if not ok:
        # 前日に予告した回の出し直し・再試行の重複は 409 になりうる。状態が preview のままなら予定どおり進める
        status = api.get_idea(idea_id).get("status")
        print(f"予告が受け付けられなかった（409, status={status}）", flush=True)
        ok = status == "preview"
    if ok:
        share_preview_video(api, idea_id, ep, video)
    return ok


def share_preview_video(api: SocialApi, idea_id: str, ep: dict, video: Path) -> bool:
    """予告と同じスレッド（idea の slack_channel / slack_parent_ts）に動画を上げる。失敗しても予告は進める。"""
    if not os.environ.get("SLACK_BOT_TOKEN", "").strip():
        return share_video(video, None, None, "")  # 「トークンなし」とだけ出して何もしない
    try:
        idea = api.get_idea(idea_id)
    except SystemExit as e:
        print("Slack の宛先を取れず動画は上げない:", str(e)[:200], flush=True)
        return False
    title = head_line(ep)
    return share_video(video, idea.get("slack_channel"), idea.get("slack_parent_ts"), title,
                       f"🎞 #{ep['no']:02d}『{ep['title']}』の動画（ここで再生できます）")


# ---------------------------------------------------------------- 投稿
def do_publish(api: SocialApi, ig: IG, idea_id: str, ep: dict, video: Path, thumb_ms: int) -> str:
    """published（投稿した）/ recorded（投稿済みを記録しただけ）/ skipped（止められていた）を返す。"""
    idea = api.get_idea(idea_id)
    if idea.get("status") != "preview":
        print(f"状態が {idea.get('status')} のため投稿しない（運営者が止めた等）:", idea.get("title"))
        return "skipped"
    if int(idea.get("episode_no") or 0) != int(ep.get("episode_no") or ep["no"]):
        raise SystemExit(f"番号が合わない（API #{idea.get('episode_no')} / 動画 #{ep.get('episode_no') or ep['no']}）")
    text = caption(ep)
    head = first_line(text)
    found = find_media(recent_media(ig), head)
    if found:
        print("投稿済みのためスキップ（記録だけする）:", head)
        api.posted(idea_id, *found)
        crosspost_in_order(video, text, ep["no"])  # 前回 Instagram の後で止まっていた分（投稿済みの投稿先は何もしない）
        return "recorded"
    try:
        media_id = publish(ig, video, text, thumb_ms,
                           still_ok=lambda: api.get_idea(idea_id).get("status") == "preview")
    except Held:
        print("投稿の途中で止められたため公開しない:", head, flush=True)
        return "skipped"
    except SystemExit as e:
        api.failed(idea_id, f"Instagram への投稿に失敗: {str(e)[:400]}")
        raise
    permalink = ""
    if media_id == "posted":
        media_id, permalink = find_media(recent_media(ig, 20), head) or ("", "")
    else:
        try:
            permalink = ig._req("GET", f"https://graph.facebook.com/{ig.v}/{media_id}?fields=permalink").get("permalink", "")
        except SystemExit as e:  # URL が取れなくても投稿は成功しているので記録は続ける
            print("permalink を取れず:", str(e)[:200], flush=True)
    for attempt in range(3):
        try:
            api.posted(idea_id, media_id, permalink)
            break
        except SystemExit as e:  # 投稿は済んでいる。記録だけ送り直す（残っても翌日の確認で記録される）
            print(f"記録に失敗 ({attempt + 1}/3):", str(e)[:200], flush=True)
            if attempt == 2:
                raise
            time.sleep(60)
    print("published", media_id, permalink, time.strftime("%H:%M"), flush=True)
    crosspost_in_order(video, text, ep["no"])  # 失敗しても警告だけ（Instagram の結果は変えない）
    return "published"


# ---------------------------------------------------------------- Threads / Facebook は番号順に出す
BACKFILL_WORKFLOW = "threads-backfill.yml"
# (名前, モジュール, 表示名)。名前は threads_backfill.TARGETS のキー（一覧の取り方を共有する）
CROSSPOST_TARGETS = (("facebook", fb_reels, "Facebook"), ("threads", threads_posts, "Threads"))


def _gh(args: list[str], timeout: int = 60) -> subprocess.CompletedProcess | None:
    """gh を GITHUB_TOKEN で呼ぶ（Actions の中だけ）。使えなければ None。"""
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not repo or not (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")):
        return None
    try:
        return subprocess.run(["gh", *args, "--repo", repo], check=True, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        err = getattr(e, "stderr", "") or ""
        print("::warning::gh に失敗:", (str(e) + " " + err)[:300], flush=True)
        return None


def backfill_active() -> bool:
    """threads-backfill が実行中・待機中か（そのときはバックフィルに任せ、通常投稿からは出さない）。分からなければ False。"""
    r = _gh(["run", "list", "--workflow", BACKFILL_WORKFLOW, "--limit", "20", "--json", "status"])
    if r is None:
        return False
    try:
        return any(x.get("status") != "completed" for x in json.loads(r.stdout or "[]"))
    except (ValueError, AttributeError):
        return False


def dispatch_backfill() -> bool:
    """保留した回を後から番号順に出すため threads-backfill を起動する（実行中なら concurrency でその後に並ぶ）。
    バックフィルは毎回 Instagram から一覧を取り直し、投稿先ごとに無い回を番号順に出す。"""
    ref = os.environ.get("GITHUB_REF_NAME", "").strip() or "main"
    return _gh(["workflow", "run", BACKFILL_WORKFLOW, "--ref", ref, "-f", "dry_run=false", "-f", "targets=threads,facebook",
                "-f", "max_posts=0", "-f", "interval_minutes=60", "-f", "deadline="]) is not None


def order_block(name: str, no: int, active: bool, series: str = OLD_SERIES) -> str | None:
    """その投稿先にシリーズ series の #no を今出してはいけない理由。出してよい（または投稿済みで出す必要がない）なら None。
    前の回はシリーズ名＋番号で探す（新しいシリーズの #01 は前の回なしで出せる）。"""
    import threads_backfill  # 一覧（全ページ）の取り方と「シリーズ #NN」の読み方を共有する
    try:
        keys = {threads_backfill.edu_key(h) for h in threads_backfill.TARGETS[name]().heads()}
    except Exception as e:  # noqa: BLE001  確かめられないときは順番を崩さないよう出さない（バックフィルに任せる）
        return f"投稿済みの一覧を取れない（{str(e)[:120]}）"
    if (series, no) in keys:
        return None  # 投稿済み（crosspost が重複を見て何もしない）
    if active:
        return "バックフィル実行中"
    if no > 1 and (series, no - 1) not in keys:
        return f"{'' if series == OLD_SERIES else series + ' '}#{no - 1:02d} がまだ無い"
    return None


def crosspost_in_order(video: Path, text: str, no: int) -> dict[str, str]:
    """Facebook / Threads に出す。ただしその投稿先に同じシリーズの前の回（#no-1）がまだ無ければ出さずに保留し、
    Slack に知らせて threads-backfill を起動する（バックフィルが番号順に後から出す）。Instagram には影響しない。
    シリーズと番号はキャプションの1行目から読む（読めなければ旧シリーズの no）。
    投稿先ごとに "sent"（crosspost に渡した）/ "held"（保留）を返す。"""
    import threads_backfill
    series, no = threads_backfill.edu_key(first_line(text)) or (OLD_SERIES, no)
    enabled = [(n, m, label) for n, m, label in CROSSPOST_TARGETS if m.enabled()]
    active = backfill_active() if enabled else False
    result: dict[str, str] = {}
    held: list[tuple[str, str]] = []
    for name, mod, label in CROSSPOST_TARGETS:
        if (name, mod, label) in enabled:
            why = order_block(name, no, active, series)
            if why:
                print(f"::warning::{label}: #{no:02d} は保留（{why}）。バックフィルで後から番号順に出す", flush=True)
                held.append((label, why))
                result[name] = "held"
                continue
        mod.crosspost(video, text)  # 無効なら crosspost 自身が何もしない
        result[name] = "sent"
    if held:
        started = dispatch_backfill()
        detail = " / ".join(f"{label}: {why}" for label, why in held)
        follow = "threads-backfill を起動した" if started else "threads-backfill を起動できなかったので手動で起動してください"
        slack_files.notify(f"{first_line(text)} は {'・'.join(l for l, _ in held)} への投稿を保留（前の回から番号順に出すため）。"
                           f"バックフィルで後から出す（{detail}。{follow}）")
    return result


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--next", action="store_true", help="次に作る回を API から取って edu/out/epNN.json を書く")
    ap.add_argument("--idea-id", help="--next で回を指定する（確認用）")
    ap.add_argument("--preview", action="store_true", help="動画を予告として API に送る")
    ap.add_argument("--id", help="API の idea id")
    ap.add_argument("--date", help="投稿日（JST、YYYY-MM-DD）")
    ap.add_argument("--now", action="store_true", help="予定時刻を今にする（手動実行の post_now）")
    ap.add_argument("--video", type=Path)
    ap.add_argument("--ep", type=Path)
    ap.add_argument("--out-dir", type=Path, default=HERE / "out")
    ap.add_argument("--thumb-ms", type=int, default=2500, help="カバーに使うコマ（問いかけの画面）")
    ap.add_argument("--story", type=Path, help="リール投稿後にストーリーズへ出す画像（render_story.py --edu の出力）")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    if a.next:
        media = recent_media(IG())
        idea = choose(SocialApi(), media, a.idea_id, a.dry_run)
        if not idea:
            print("作る回なし（許可済みの台本が無い、または今日は投稿済み）")
            return 0
        ep = episode(idea, media)
        a.out_dir.mkdir(parents=True, exist_ok=True)
        path = a.out_dir / f"ep{ep['episode_no']:02d}.json"  # 通し番号（シリーズが違っても重ならない）
        path.write_text(json.dumps(ep, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"対象: {ep.get('series')} #{ep['no']:02d} {ep['title']}（通し #{ep['episode_no']:02d}, idea {idea['id']}, status={idea.get('status')}）")
        gh_output(id=idea["id"], ep=str(path.relative_to(HERE.parent)) if path.is_relative_to(HERE.parent) else str(path), name=path.stem)
        return 0

    ep = json.loads(a.ep.read_text(encoding="utf-8"))
    text = caption(ep)
    if a.dry_run:
        # 公開リポジトリの実行ログに残るので、1行目と字数だけ出す（全文は artifact の ep JSON で確認）
        print(first_line(text), f"（キャプション {len(text)}字）")
        return 0
    if a.preview:
        ok = do_preview(SocialApi(), a.id, ep, a.video, a.date, a.now)
        print("予告:", "送った" if ok else "止められているため投稿しない")
        gh_output(previewed="true" if ok else "false")
        return 0
    if not a.id:
        ap.error("投稿には --id（API の idea id）が必要です（第1弾の回を直接投稿する経路は廃止）")
    done = do_publish(SocialApi(), IG(), a.id, ep, a.video, a.thumb_ms)
    if a.story and done == "published" and a.story.exists():
        try:  # ストーリーズの失敗でリール投稿を失敗扱いにしない
            print("story", publish_story(a.story, f"story-edu-{int(ep.get('episode_no') or ep['no']):02d}.jpg"), flush=True)
        except Exception as e:  # noqa: BLE001
            print("ストーリーズは投稿できず:", str(e)[:200], flush=True)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
