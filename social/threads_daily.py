"""毎朝、Threads（@wavehack_jp）に「今日いい波のポイント」をテキストで出す（threads-daily.yml）。

材料: R2 wavehack-data/dashboard.json（daily-update が書く本番データ）。スコアは slot の composite をそのまま使い
（アプリと同じ round(composite*100)）、ここで計算し直さない。
  - 今日（日本時間）の日中の slot（is_daylight、参考値 is_extended は除く）で、地点ごとの最高点を出す
  - 最高点が THRESHOLD 以上の地点を選ぶ。同じ格子で同じ点の地点（新島の5地点など）は1行にまとめ、
    1県 PER_AREA 行・全体 MAX_LINES 行まで
  - 1地点も無い日は、上位 FALLBACK_LINES 行を「全国的に小さめ／厳しめ」として出す
  - サイズはアプリの waveSizeLabel（wavehack-front src/app/_shared/wave-size.ts）と同じ式・区分
  - 狙い目の時間帯: 最高点の時刻を含み、最高点−5点以上が続く時間（朝・昼・夕方）
  - 風: 最高点の時刻の wind_label がオフショア/サイドオフのとき、または風速 2m/s 未満のときだけ書く

投稿の条件（本番）:
  - 予報が新しいこと: run_base_utc が「今日 0時 JST − 12時間」以降（＝前日 15時/21時 JST 発表回以降）。
    古ければ投稿しない（--last-try のときだけ Slack に知らせる。それ以外は次の起動を待つ）
  - --not-before（既定 06:00 JST）より前に起動したらそこまで待つ。--deadline（既定 10:00 JST）を過ぎたら出さない
  - 自分の最近の投稿の1行目に今日の日付の見出しがあれば何もしない（1行目は日付入りで毎日変わる）
  - THREADS_DAILY_ENABLED=='true' と THREADS_ACCESS_TOKEN があるときだけ投稿。失敗したら 60 秒後に1回だけ再試行し、
    それでも駄目なら Slack #wave-hack-instagram に通知（threads_posts.crosspost と同じ方針）

  python social/threads_daily.py --dashboard dashboard.json [--dry-run] [--date YYYY-MM-DD] [--sample-days N]
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import slack_files  # noqa: E402
import threads_posts as T  # noqa: E402

JST = timezone(timedelta(hours=9))
THRESHOLD = 75      # その日の最高点がこれ以上なら「良さそう」（2026-11-25〜12-03 の実データで、まとめた後 2〜19・中央値 8 行）
MAX_LINES = 6
PER_AREA = 2
FALLBACK_LINES = 3
GOOD_DROP = 5       # 狙い目 = 最高点 − この点以上が続く時間
TOPIC_TAG = "サーフィン"
FRESH_HOURS = 18    # run_base_utc が今日 0時 JST からこの時間前より新しければ「新しい」（前日朝9時の発表回も可。夜の更新が遅れた日も出すため）
WEEKDAYS = "月火水木金土日"
CLOSERS = ("今日入る人いますか？", "入ったら波の様子を教えてください。", "どこに行くか決まりましたか？")

# アプリの waveSizeLabel と同じ（reel/narration_scenes.py とも同じ式・閾値）
_PF = ((6, 0.8), (8, 1.05), (10, 1.5), (12, 1.65), (14, 1.8))


def log(*a) -> None:
    print(*a, flush=True)


# ---------------------------------------------------------------- 表記
def surf_m(m: float, per: float | None) -> float:
    m = max(0.0, m)
    if not per or per <= 0:
        return m
    if per <= _PF[0][0]:
        return m * _PF[0][1]
    for (t0, f0), (t1, f1) in zip(_PF, _PF[1:]):
        if per <= t1:
            return m * (f0 + (f1 - f0) * (per - t0) / (t1 - t0))
    return m * _PF[-1][1]


def wave_size_label(m: float, per: float | None) -> str:
    cm = math.floor(surf_m(m, per) * 10 + 0.5) * 10  # JS の Math.round と同じ丸め
    if cm < 50:
        return "スネ・ヒザ"
    if cm < 90:
        return "モモ・コシ"
    if cm < 130:
        return "ハラ・ムネ"
    if cm < 170:
        return "カタ・アタマ"
    return "オーバーヘッド"


def score(s: dict) -> int:
    return round(max(0.0, min(1.0, float(s.get("composite") or 0))) * 100)


def jst(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(JST)


def day_head(d: date) -> str:
    return f"{d.month}/{d.day}({WEEKDAYS[d.weekday()]}) 今日の波"


def area_label(area: str) -> str:
    """「東京(伊豆諸島)」→「伊豆諸島」。"""
    if "(" in area and area.endswith(")"):
        return area[area.index("(") + 1:-1]
    return area


def time_band(h0: int, h1: int) -> str:
    if h0 <= 9 and h1 >= 15:
        return "一日中"
    if h1 <= 10:
        name = "朝"
    elif h0 >= 14:
        name = "夕方"
    elif h0 >= 10 and h1 <= 13:
        name = "昼"
    elif h0 <= 9:
        name = "朝〜昼"
    else:
        name = "昼〜夕方"
    hours = f"{h0}時ごろ" if h0 == h1 else f"{h0}〜{h1}時"
    return f"{name}（{hours}）"


def wind_word(s: dict) -> str:
    label, ms = s.get("wind_label") or "", s.get("wind_ms")
    if label in ("オフショア", "サイドオフ"):
        return label + ("強め" if ms is not None and ms >= 8 else "")
    if ms is not None and ms < 2:
        return "風弱め"
    return ""


# ---------------------------------------------------------------- 選定
def day_slots(point: dict, day: date) -> list[dict]:
    key = day.isoformat()
    sl = [s for s in point.get("slots", []) if s.get("timestamp_jst", "")[:10] == key and s.get("is_daylight")]
    return sorted((s for s in sl if not s.get("is_extended")), key=lambda s: s["timestamp_jst"])


def point_day(point: dict, day: date) -> dict | None:
    sl = day_slots(point, day)
    if not sl:
        return None
    best_i = max(range(len(sl)), key=lambda i: (score(sl[i]), -i))
    best = sl[best_i]
    floor = score(best) - GOOD_DROP
    lo = hi = best_i
    while lo > 0 and score(sl[lo - 1]) >= floor:
        lo -= 1
    while hi < len(sl) - 1 and score(sl[hi + 1]) >= floor:
        hi += 1
    h0, h1 = jst(sl[lo]["timestamp_jst"]).hour, jst(sl[hi]["timestamp_jst"]).hour
    wave = best.get("htsgw_m") if best.get("htsgw_m") is not None else best.get("swell1_m")
    return {
        "name": point["point_name"], "area": point.get("area") or "",
        "grid": (point.get("grid_lat"), point.get("grid_lon")),
        "score": score(best), "hours": hi - lo + 1,
        "size": wave_size_label(float(wave or 0), best.get("perpw_s")),
        "surf_m": surf_m(float(wave or 0), best.get("perpw_s")),
        "band": time_band(h0, h1), "wind": wind_word(best),
    }


def rank(dashboard: dict, day: date) -> list[dict]:
    rows = [r for p in dashboard.get("points", []) if (r := point_day(p, day))]
    return sorted(rows, key=lambda r: (-r["score"], -r["hours"], r["area"], r["name"]))


def group_same(rows: list[dict]) -> list[list[dict]]:
    """同じ県・同じ格子・同じ点の地点は1行にまとめる（並びは rows の順）。"""
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        groups.setdefault((r["area"], r["grid"], r["score"]), []).append(r)
    return list(groups.values())


def pick(rows: list[dict], threshold: int = THRESHOLD) -> tuple[list[list[dict]], bool]:
    """(行, 閾値以上が無くて上位を出したか)。"""
    good = [r for r in rows if r["score"] >= threshold]
    fallback = not good
    groups = group_same(good or rows)
    out: list[list[dict]] = []
    per: dict[str, int] = {}
    limit = FALLBACK_LINES if fallback else MAX_LINES
    for g in groups:
        a = g[0]["area"]
        if per.get(a, 0) >= PER_AREA:
            continue
        per[a] = per.get(a, 0) + 1
        out.append(g)
        if len(out) >= limit:
            break
    return out, fallback


def names(g: list[dict]) -> str:
    if len(g) == 1:
        return g[0]["name"]
    if len(g) == 2:
        return f"{g[0]['name']}・{g[1]['name']}"
    return f"{g[0]['name']}ほか{len(g) - 1}地点"


def compose(day: date, rows: list[dict], threshold: int = THRESHOLD) -> str:
    groups, fallback = pick(rows, threshold)
    n_good = sum(r["score"] >= threshold for r in rows)
    if fallback:
        small = groups and sum(g[0]["surf_m"] for g in groups) / len(groups) < 0.5
        head = day_head(day) + (" 全国的に小さめ" if small else " 全国的に厳しめ")
        lead = f"{threshold}点以上の地点はなし。その中で良さそうなのはここ。"
    else:
        head = day_head(day) + "が良さそうなポイント"
        lead = f"全国{len(rows)}地点のうち、{threshold}点以上は{n_good}地点。"
    blocks = []
    for g in groups:
        r = g[0]
        detail = " / ".join(x for x in (r["size"], r["band"], r["wind"]) if x)
        blocks.append(f"{area_label(r['area'])} {names(g)} {r['score']}点\n{detail}")
    closer = CLOSERS[day.toordinal() % len(CLOSERS)]
    text = "\n\n".join([head, lead, *blocks, f"スコアは100点満点の予報値です。{closer}"])
    return T.threads_text(text)


# ---------------------------------------------------------------- 投稿の条件
def is_fresh(dashboard: dict, day: date) -> tuple[bool, str]:
    run = dashboard.get("run_base_utc") or ""
    try:
        run_t = jst(run)
    except ValueError:
        return False, f"run_base_utc が読めない: {run!r}"
    need = datetime(day.year, day.month, day.day, tzinfo=JST) - timedelta(hours=FRESH_HOURS)
    info = f"予報 {run_t:%m/%d %H:%M} JST 発表回（generated_at {dashboard.get('generated_at')}）"
    return run_t >= need, info


def already_posted(heads: set[str], day: date) -> bool:
    prefix = day_head(day)
    return any(h.startswith(prefix) for h in heads)


def parse_hm(s: str) -> tuple[int, int]:
    h, m = s.split(":")
    return int(h), int(m)


def at(day: date, hm: str) -> datetime:
    h, m = parse_hm(hm)
    return datetime(day.year, day.month, day.day, h, m, tzinfo=JST)


def gh_summary(text: str) -> None:
    p = os.environ.get("GITHUB_STEP_SUMMARY")
    if p:
        with open(p, "a", encoding="utf-8") as f:
            f.write(text + "\n")


def enabled() -> bool:
    return (os.environ.get("THREADS_DAILY_ENABLED", "").strip().lower() == "true"
            and bool(os.environ.get("THREADS_ACCESS_TOKEN", "").strip()))


def post(text: str, day: date, retry_after: int = T.RETRY_AFTER_SEC) -> str | None:
    """投稿 id / 既に出ていれば "posted" / 失敗なら None（Slack に通知）。"""
    head = T.first_line(text)
    reason = ""
    for attempt in (1, 2):
        try:
            th = T.Threads()
            if already_posted(th.recent_heads(), day):
                log("今日の分は投稿済みのためスキップ:", head)
                return "posted"
            tid = th.publish_text(text, TOPIC_TAG)
            log("Threads published", tid)
            return tid
        except Exception as e:  # noqa: BLE001
            reason = T._sanitized(e)[:300]
            log(f"::warning::Threads への投稿に失敗（{attempt}/2）:", reason)
            if attempt == 1:
                time.sleep(retry_after)
    slack_files.notify(f"Threads毎朝の投稿失敗: {head} / {reason}")
    return None


def run(dashboard: dict, now: datetime, dry: bool, not_before: str, deadline: str, last_try: bool,
        sample_days: int = 1, day: date | None = None, out: Path | None = None,
        sleep=time.sleep) -> int:
    today = day or now.date()
    if dry:
        texts = []
        for k in range(max(1, sample_days)):
            d = today + timedelta(days=k)
            ok, info = is_fresh(dashboard, d)
            text = compose(d, rank(dashboard, d))
            texts.append(text)
            log(f"===== {d}（{info}{'' if ok else '・この日の朝に出すには古い'}）{T.tlen(text)}字 / topic_tag={TOPIC_TAG}")
            log(text)
            gh_summary(f"### {d}\n\n```\n{text}\n```\n")
        if out:
            out.write_text("\n\n=====\n\n".join(texts) + "\n", encoding="utf-8")
        return 0

    if now >= at(today, deadline):
        log(f"{deadline} JST を過ぎたので出さない（朝の情報のため）")
        return 0
    ok, info = is_fresh(dashboard, today)
    log(info)
    if not ok:
        msg = f"Threads毎朝の投稿: 予報データが古いため {today} 分は出していません（{info}）"
        if last_try:
            slack_files.notify(msg)
        log("::warning::" + msg)
        return 0
    if not enabled():
        log("THREADS_DAILY_ENABLED が true でない（またはトークンなし）ので投稿しない")
        return 0
    try:
        if already_posted(T.Threads().recent_heads(), today):
            log("今日の分は投稿済み")
            return 0
    except Exception as e:  # noqa: BLE001  ここで落とさず、投稿の直前にもう一度確かめる
        log("::warning::投稿済みかの確認に失敗（投稿の直前にもう一度確かめる）:", T._sanitized(e)[:200])
    start = at(today, not_before)
    if now < start:
        wait = (start - now).total_seconds()
        log(f"{not_before} JST まで {wait / 60:.0f} 分待つ")
        sleep(wait)
    text = compose(today, rank(dashboard, today))
    log(text)
    post(text, today)  # 失敗は post() が #wave-hack-instagram に知らせる（job は落とさず二重に通知しない）
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Threads に毎朝「今日いい波のポイント」を出す")
    ap.add_argument("--dashboard", type=Path, required=True)
    ap.add_argument("--dry-run", action="store_true", help="投稿せず本文を表示する")
    ap.add_argument("--date", help="対象日 YYYY-MM-DD（既定: 今日 JST。dry-run の確認用）")
    ap.add_argument("--sample-days", type=int, default=1, help="dry-run で何日分作るか（対象日から）")
    ap.add_argument("--not-before", default="06:00", help="この時刻（JST）より前なら待ってから出す")
    ap.add_argument("--deadline", default="10:00", help="この時刻（JST）を過ぎたら出さない")
    ap.add_argument("--last-try", action="store_true", help="最後の起動。データが古ければ Slack に知らせる")
    ap.add_argument("--out", type=Path, help="dry-run の本文を書き出すファイル")
    a = ap.parse_args()
    dashboard = json.loads(a.dashboard.read_text(encoding="utf-8"))
    day = date.fromisoformat(a.date) if a.date else None
    return run(dashboard, datetime.now(JST), a.dry_run, a.not_before, a.deadline, a.last_try,
               a.sample_days, day, a.out)


if __name__ == "__main__":
    raise SystemExit(main())
