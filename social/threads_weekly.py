"""木曜の「週末の波予想」リール（9地点）と同じ内容を、Threads（@wavehack_jp）に地点ごとのテキスト投稿で出す（weekly-reel.yml）。

材料: reel/build_reel_data.py の出力（週次リールと同じ reel_data.json）。ベストの日・時刻・サイズ・うねり・風・
  エリアのおすすめ地点数はリールの台本（reel/narration_scenes.lines）・キャプション（reel/publish_reels.caption）と
  同じ選び方・同じ表現で書き、計算し直さない（サイズの言い回しは narration_scenes.size_words をそのまま使う）。

形: 地点ごとに独立した1投稿（9本、各 topic_tag=サーフィン）。1行目は「週末の波予報｜木崎浜（宮崎）12/5-6」。
  1行目で投稿済みかを判定するので、週と地点ごとに変わる。リンクは入れない。

投稿の時刻: 木曜 START（17:00 JST）から週次リールと同じ順に INTERVAL_MIN 分おき（17:00〜22:20）。
  - i 本目の予定 = 17:00 + i×間隔。ただし直前の投稿から間隔をあける（データが遅れた日は揃い次第すぐ始め、
    そこから間隔をあけて出す。まとめ出しはしない）
  - 土曜 9:00（週次リールと同じ期限）を過ぎたら出さない
  - Actions の1ジョブは最長6時間なので --budget 秒を超える待ちになる手前で止め、
    「残りあり」（GITHUB_OUTPUT more=true）を出して次のジョブに続きを任せる（weekly-reel.yml の threads-text-1〜3）
  - 失敗したら 60 秒待って1回だけ再試行（その前に投稿済みかを確かめる）。それでも駄目なら
    Slack #wave-hack-instagram に通知して次の地点へ進む。残った地点は次のジョブが続きから出す
  - THREADS_WEEKLY_TEXT_ENABLED=='true' と THREADS_ACCESS_TOKEN があるときだけ投稿（既定オフ）

  python social/threads_weekly.py --data reel_data.json --dry-run [--out FILE]
  python social/threads_weekly.py --data reel_data.json [--budget 秒] [--now] [--last-job]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / "reel"))
import slack_files  # noqa: E402
import threads_posts as T  # noqa: E402
from narration_scenes import size_words, surf_m  # noqa: E402

JST = timezone(timedelta(hours=9))
TOPIC_TAG = "サーフィン"
START = (17, 0)          # 木曜の投稿開始（JST）
INTERVAL_MIN = 40        # 9本 → 17:00〜22:20
DEADLINE = (9, 0)        # 土曜のこの時刻を過ぎたら出さない（reel/wait_until_post.py と同じ）
EARLY_HOURS = 12         # 開始のこれより前に起動したら何もしない（木曜以外の手動実行で3ジョブ待ち続けない）
STRONG_WIND = 8          # m/s。これ以上なら「風が強め」（threads_daily の「強め」と同じ）
GOOD = 55                # エリアのおすすめ地点 = 日中平均スコア 55 以上（リールと同じ）。「狙うなら」もベストがこれ以上のときだけ
DAYJ = {"sat": "土曜", "sun": "日曜"}
CLOSERS = ("週末どこ入るか決めた？", "入る人いたら様子教えてください。")
CLOSER_EVERY = 4         # 4本に1本だけ軽い一言（9本中2本）


def log(*a) -> None:
    print(*a, flush=True)


# ---------------------------------------------------------------- 本文
def period(data: dict) -> str:
    sat, sun = date.fromisoformat(data["saturday"]), date.fromisoformat(data["sunday"])
    return f"{sat.month}/{sat.day}-{sun.day}" if sat.month == sun.month else f"{sat.month}/{sat.day}-{sun.month}/{sun.day}"


def head(data: dict, P: dict) -> str:
    return f"週末の波予報｜{P['name']}（{P['group']}）{period(data)}"


def best(P: dict) -> tuple[str, dict, dict]:
    """(ベストの日, その日のベスト slot, もう一方の日のベスト slot)。narration_scenes.lines と同じ選び方。"""
    key, s = max(((k, x) for k in ("sat", "sun") for x in P["days"][k]), key=lambda kx: kx[1]["score"])
    other = "sun" if key == "sat" else "sat"
    return key, s, max(P["days"][other], key=lambda x: x["score"])


def short_size(m: float, per: float | None) -> str:
    """size_words（台本の言い回し）を表の形に縮める: 「腹から胸くらい」→「腹〜胸」。"""
    return size_words(m, per).replace("くらい", "").replace("から", "〜")


def band(t: str) -> str:
    h = int(t[:2])
    name = "朝" if h < 10 else "昼" if h < 14 else "夕方"
    return f"{name}（{h}時ごろ）"


def compose(data: dict, P: dict, index: int = 0) -> str:
    """推薦ではなく、主要ポイントの週末の予報を淡々と確認できる形（点が低くても違和感が出ないように）。
    土日それぞれのベスト slot（サイズ・m・スコア）、うねり・風はベストの slot の値。
    「狙うなら」はベストが GOOD 点以上のときだけ。低いときはデータで言える事実（土日とも風が強め）だけ。
    「エリア全体が穏やか」の言い回し（台本で使う）は実際とずれることがあるので出さない。"""
    key, s, _ = best(P)
    day_best = {k: max(P["days"][k], key=lambda x: x["score"]) for k in ("sat", "sun")}
    good = sum(1 for m in P["members"] if (m[key] or 0) >= GOOD)
    lines = [head(data, P), ""]
    for k in ("sat", "sun"):
        x = day_best[k]
        lines.append(f"{DAYJ[k]}　{short_size(x['h'], x.get('per'))}（約{surf_m(x['h'], x.get('per')):.1f}m）　スコア{x['score']}")
    lines.append(f"うねり {s['swell']}・周期{round(s['per'])}秒　風 {s['wms']:.0f}m/s {s['wind']}")
    if s["score"] >= GOOD:
        lines += ["", f"狙うなら{DAYJ[key]}の{band(s['t'])}。"]
    elif all(day_best[k]["wms"] >= STRONG_WIND for k in ("sat", "sun")):
        lines += ["", "土日とも風が強め。"]
    if good:
        lines += ["", f"{P['group']}エリアだと{len(P['members'])}地点中{good}地点がおすすめ（{DAYJ[key]}）。"]
    if index % CLOSER_EVERY == CLOSER_EVERY - 1:
        lines += ["", CLOSERS[(index // CLOSER_EVERY) % len(CLOSERS)]]
    return T.threads_text("\n".join(lines))


def texts(data: dict) -> list[tuple[str, str]]:
    """[(地点名, 本文)]（週次リールと同じ順）。"""
    return [(P["name"], compose(data, P, i)) for i, P in enumerate(data["points"])]


# ---------------------------------------------------------------- 時刻
def thursday_start(data: dict) -> datetime:
    sat = date.fromisoformat(data["saturday"])
    thu = sat - timedelta(days=2)
    return datetime(thu.year, thu.month, thu.day, *START, tzinfo=JST)


def deadline(data: dict) -> datetime:
    sat = date.fromisoformat(data["saturday"])
    return datetime(sat.year, sat.month, sat.day, *DEADLINE, tzinfo=JST)


def parse_ts(ts: str) -> datetime | None:
    try:
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S%z")
    except (TypeError, ValueError):
        try:
            return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        except ValueError:
            return None


def due_at(i: int, start: datetime, last_post: datetime | None, now_flag: bool, now: datetime) -> datetime:
    """i 本目（0始まり）を出してよい時刻。"""
    t = now if now_flag else start + timedelta(minutes=INTERVAL_MIN * i)
    if last_post:
        t = max(t, last_post + timedelta(minutes=INTERVAL_MIN))
    return t


# ---------------------------------------------------------------- 投稿
def enabled() -> bool:
    return (os.environ.get("THREADS_WEEKLY_TEXT_ENABLED", "").strip().lower() == "true"
            and bool(os.environ.get("THREADS_ACCESS_TOKEN", "").strip()))


def gh_output(key: str, value: str) -> None:
    p = os.environ.get("GITHUB_OUTPUT")
    if p:
        with open(p, "a", encoding="utf-8") as f:
            f.write(f"{key}={value}\n")


def gh_summary(text: str) -> None:
    p = os.environ.get("GITHUB_STEP_SUMMARY")
    if p:
        with open(p, "a", encoding="utf-8") as f:
            f.write(text + "\n")


def posted_state(th, heads: set[str]) -> tuple[set[str], datetime | None]:
    """(この週の投稿済みの1行目, そのうち最後に出した時刻)。"""
    done, last = set(), None
    for m in th.recent_posts():
        h = T.first_line(m.get("text") or "")
        if h in heads:
            done.add(h)
            t = parse_ts(m.get("timestamp") or "")
            if t and (last is None or t > last):
                last = t
    return done, last


def post_one(th, text: str, retry_after: int, sleep) -> str | None:
    """投稿 id / 既に出ていれば "posted" / 失敗なら None（Slack に通知）。"""
    h = T.first_line(text)
    reason = ""
    for attempt in (1, 2):
        try:
            if attempt == 2 and h in th.recent_heads(20):
                return "posted"
            return th.publish_text(text, TOPIC_TAG)
        except Exception as e:  # noqa: BLE001
            reason = T._sanitized(e)[:300]
            log(f"::warning::Threads への投稿に失敗（{attempt}/2）:", reason)
            if attempt == 1:
                sleep(retry_after)
    slack_files.notify(f"Threads週末予想（テキスト）の投稿失敗: {h} / {reason}（次のジョブで再試行）")
    return None


def run(data: dict, dry: bool = False, budget: float = 6 * 3600, now_flag: bool = False, last_job: bool = False,
        out: Path | None = None, clock=lambda: datetime.now(JST), sleep=time.sleep,
        retry_after: int = T.RETRY_AFTER_SEC) -> int:
    items = texts(data)
    if dry:
        start = thursday_start(data)
        for i, (name, text) in enumerate(items):
            at = start + timedelta(minutes=INTERVAL_MIN * i)
            log(f"===== {i + 1}/{len(items)} {name}（予定 {at:%m/%d %H:%M} JST）{T.tlen(text)}字 / topic_tag={TOPIC_TAG}")
            log(text)
            gh_summary(f"### {i + 1}. {name}（{at:%m/%d %H:%M}）\n\n```\n{text}\n```\n")
        if out:
            out.write_text("\n\n=====\n\n".join(t for _, t in items) + "\n", encoding="utf-8")
        gh_output("more", "false")
        return 0

    t0 = clock()
    job_end = t0 + timedelta(seconds=budget)
    if not enabled():
        log("THREADS_WEEKLY_TEXT_ENABLED が true でない（またはトークンなし）ので投稿しない")
        gh_output("more", "false")
        return 0
    if t0 >= deadline(data):
        log(f"{deadline(data):%m/%d %H:%M} を過ぎているので出さない")
        gh_output("more", "false")
        return 0

    if t0 < thursday_start(data) - timedelta(hours=EARLY_HOURS) and not now_flag:
        log(f"開始 {thursday_start(data):%m/%d %H:%M} まで {EARLY_HOURS} 時間以上あるので何もしない")
        gh_output("more", "false")
        return 0

    th = T.Threads()
    heads = {T.first_line(t) for _, t in items}
    done, last = posted_state(th, heads)
    if done:
        log(f"投稿済み {len(done)}/{len(items)}:", " / ".join(sorted(done)))
    start = thursday_start(data)
    failed: list[str] = []
    for i, (name, text) in enumerate(items):
        h = T.first_line(text)
        if h in done:
            continue
        now = clock()
        at = due_at(i, start, last, now_flag, now)
        if at >= deadline(data):
            log(f"{name}: 予定 {at:%m/%d %H:%M} が期限を過ぎるので出さない")
            break
        if at > job_end:
            left = [n for n, t in items[i:] if T.first_line(t) not in done]
            log(f"次（{name} {at:%H:%M}）はこのジョブの持ち時間を超えるので、残り {len(left)} 本は次のジョブで出す")
            gh_output("more", "true")
            if last_job:
                slack_files.notify(f"Threads週末予想（テキスト）: 最後のジョブでも出し切れず {len(left)} 本残り（{' '.join(left)}）")
            return 0
        if at > now:
            wait = (at - now).total_seconds()
            log(f"{name}: {at:%m/%d %H:%M} まで {wait / 60:.0f} 分待つ")
            sleep(wait)
        if clock() >= deadline(data):
            log("期限を過ぎたので出さない")
            break
        tid = post_one(th, text, retry_after, sleep)
        if tid:
            log(f"{name}: Threads published {tid} {clock():%H:%M}")
            done.add(h)
            last = clock()
        else:
            failed.append(name)
    if failed and not last_job and clock() < deadline(data):
        gh_output("more", "true")  # 失敗した地点は次のジョブで続きから
    else:
        gh_output("more", "false")
    if failed:
        log("投稿できなかった地点:", " ".join(failed))
    return 0  # 失敗は post_one が #wave-hack-instagram に知らせる（job は落とさず二重に通知しない）


def main() -> int:
    ap = argparse.ArgumentParser(description="週末の波予想を Threads に地点ごとのテキストで出す")
    ap.add_argument("--data", type=Path, required=True, help="reel/build_reel_data.py の出力")
    ap.add_argument("--dry-run", action="store_true", help="投稿せず本文を表示する")
    ap.add_argument("--out", type=Path, help="dry-run の本文を書き出すファイル")
    ap.add_argument("--budget", type=float, default=19800, help="このジョブで待てる秒数（超える分は次のジョブへ）")
    ap.add_argument("--now", action="store_true", help="17:00 を待たずに始める（間隔はあける）")
    ap.add_argument("--last-job", action="store_true", help="続きのジョブが無い。残りが出たら Slack に知らせる")
    a = ap.parse_args()
    data = json.loads(a.data.read_text(encoding="utf-8"))
    return run(data, a.dry_run, a.budget, a.now, a.last_job, a.out)


if __name__ == "__main__":
    raise SystemExit(main())
