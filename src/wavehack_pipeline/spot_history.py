"""スポットページ用の「この地点の最近の波（予報スコアの記録）」を、日ごとの要約アーカイブから集計する。

材料: daily_archive.py が毎回の予報で更新している archive/daily/YYYY/MM/DD.json の points[*].summary
      （各時刻をいちばん直前の予報で数えた日中の要約。確定済み = final の日だけ使う）

置き場所（R2 bucket wavehack-data）
  stats/spot_history_digest.json  日×地点の小さな控え（毎回すべての日のファイルを読み直さないため。内部用）
  stats/spot_history.json         地点ごとの集計（フロントの /spots/[id] が SSR で読む。数字だけで文章は持たない）

数字の決め方（フロントの文章はこの数字だけから作る）
  - 対象は確定した日だけ。最新の確定日（as_of）と同じ採点の版（scoring_version）の日だけを数える
    （採点の式が変わった日をまたいで平均を比べない）
  - recent  as_of までの直近 RECENT_DAYS 日。日ごとの最高点（best_score）から
            良い日（GOOD 点以上）の日数・いちばん良かった日・平均・直近7日の並び
  - season  as_of を含む季節（冬=12〜2月 / 春=3〜5月 / 夏=6〜8月 / 秋=9〜11月）の初日から as_of まで
  - time    直近の日の「その日の最高点が出た時刻」を 朝(〜9時台) / 昼(10〜13時台) / 夕方(14時〜) に分けた日数
            （全部の日と、良い日だけの2通り）
  - swell   直近の日の日中のうねりの向き（16方位、日中の平均の向き）の日数と、周期・高さの中央値

外部ライブラリ不要（標準ライブラリのみ）。予報モデルの提供元の名前は入れない。
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from statistics import median
from typing import Any, Callable, Iterable, Optional

JST = timezone(timedelta(hours=9))
SCHEMA_VERSION = 1
GOOD = 55  # design_regulation 5-B の「好条件」しきい値（daily_archive.GOOD と同じ）
RECENT_DAYS = 30
KEEP_DAYS = 120  # 控えに残す日数（季節の初日〜今日 + 直近30日が入る長さ）
ARCHIVE_PREFIX = "archive/daily"
ARCHIVE_INDEX_KEY = f"{ARCHIVE_PREFIX}/index.json"
DIGEST_KEY = "stats/spot_history_digest.json"
STATS_KEY = "stats/spot_history.json"

# アーカイブの地点 id（pipeline の名前）→ サイトの URL の id
CANONICAL_IDS = {"kisakihama": "kizakihama", "takanabe": "kakuchi"}

# 控えの1行: [最高点, 最高点の時刻, 平均点, 良い時間数, うねりの向き, 周期, 高さ]
ROW_FIELDS = ("best", "best_time", "avg", "good_hours", "swell_dir", "period_s", "height_m")

SEASONS = ((12, "冬"), (3, "春"), (6, "夏"), (9, "秋"))


def canonical_id(pid: str) -> str:
    return CANONICAL_IDS.get(pid, pid)


def season_of(d: date) -> tuple[str, date]:
    """その日を含む季節の名前と初日。"""
    m = d.month
    if m == 12:
        return "冬", date(d.year, 12, 1)
    if m <= 2:
        return "冬", date(d.year - 1, 12, 1)
    for start, name in ((9, "秋"), (6, "夏"), (3, "春")):
        if m >= start:
            return name, date(d.year, start, 1)
    raise AssertionError(m)


def time_bucket(hhmm: Optional[str]) -> Optional[str]:
    """最高点の時刻 "07:00" → 朝 / 昼 / 夕方。"""
    if not hhmm:
        return None
    try:
        h = int(hhmm.split(":")[0])
    except ValueError:
        return None
    if h < 10:
        return "朝"
    if h < 14:
        return "昼"
    return "夕方"


def day_key(d: date) -> str:
    return f"{ARCHIVE_PREFIX}/{d.year:04d}/{d.month:02d}/{d.day:02d}.json"


# ============================================================
# アーカイブの1日 → 控えの1日
# ============================================================
def digest_day(doc: dict) -> dict:
    """archive/daily の1日分から、地点ごとの小さな行を作る（summary が無い地点は入れない）。"""
    points: dict[str, list] = {}
    versions: dict[str, int] = {}
    for pid, pt in (doc.get("points") or {}).items():
        s = pt.get("summary")
        if not s or s.get("best_score") is None:
            continue
        sw = s.get("swell") or {}
        points[canonical_id(pid)] = [
            s.get("best_score"), s.get("best_time"), s.get("avg_score"), s.get("good_hours"),
            sw.get("dir_label"), sw.get("period_s"), sw.get("height_m"),
        ]
        v = str(pt.get("scoring_version"))
        versions[v] = versions.get(v, 0) + 1
    # 日の採点の版: 地点でいちばん多いもの（普通は全地点同じ）
    version = max(versions, key=lambda k: versions[k]) if versions else None
    return {"final": bool(doc.get("final")), "scoring_version": version, "points": dict(sorted(points.items()))}


def days_to_fetch(digest: Optional[dict], index: dict, *, today: date, keep_days: int = KEEP_DAYS) -> list[date]:
    """控えにまだ入っていない確定日（または前回は未確定で入れた日）。今日以降・古すぎる日は除く。"""
    have = (digest or {}).get("days") or {}
    oldest = today - timedelta(days=keep_days)
    out = []
    for ds, info in sorted((index.get("dates") or {}).items()):
        d = date.fromisoformat(ds)
        if d < oldest or d >= today or not info.get("final"):
            continue
        if (have.get(ds) or {}).get("final"):
            continue
        out.append(d)
    return out


def update_digest(digest: Optional[dict], index: dict, get_day: Callable[[date], Optional[dict]],
                  *, today: date, keep_days: int = KEEP_DAYS, log=print) -> tuple[dict, list[str]]:
    """控えに days_to_fetch の日を足し、古い日を落とす。

    get_day(d) はその日のアーカイブ（無ければ None）。返り値は (新しい控え, 読んだ日の一覧)。
    """
    digest = digest or {"schema_version": SCHEMA_VERSION, "days": {}}
    days: dict[str, dict] = dict(digest.get("days") or {})
    oldest = today - timedelta(days=keep_days)
    fetched: list[str] = []
    for d in days_to_fetch(digest, index, today=today, keep_days=keep_days):
        doc = get_day(d)
        if doc is None:
            log(f"[spot-history] {d.isoformat()} は index にあるのに読めません（飛ばします）")
            continue
        days[d.isoformat()] = digest_day(doc)
        fetched.append(d.isoformat())
    days = {k: v for k, v in sorted(days.items()) if date.fromisoformat(k) >= oldest}
    return {"schema_version": SCHEMA_VERSION, "days": days}, fetched


# ============================================================
# 控え → 地点ごとの集計
# ============================================================
def _row(r: list) -> dict:
    return dict(zip(ROW_FIELDS, r))


def _mean(vals: Iterable[float]) -> Optional[float]:
    v = [x for x in vals if x is not None]
    return round(sum(v) / len(v), 1) if v else None


def _median(vals: Iterable[Optional[float]]) -> Optional[float]:
    v = [x for x in vals if x is not None]
    return round(median(v), 1) if v else None


def _counts(vals: Iterable[Optional[str]]) -> dict[str, int]:
    out: dict[str, int] = {}
    for v in vals:
        if v:
            out[v] = out.get(v, 0) + 1
    return dict(sorted(out.items(), key=lambda kv: (-kv[1], kv[0])))


def point_stats(series: list[tuple[str, dict]], *, as_of: date, season_name: str, season_start: date,
                recent_days: int = RECENT_DAYS, good: int = GOOD) -> dict:
    """1地点の (日付, 行) の並び（古い順・同じ採点の版だけ）から集計する。"""
    recent_from = as_of - timedelta(days=recent_days - 1)
    recent = [(ds, r) for ds, r in series if recent_from <= date.fromisoformat(ds) <= as_of]
    season = [(ds, r) for ds, r in series if season_start <= date.fromisoformat(ds) <= as_of]
    out: dict[str, Any] = {}
    if recent:
        best_ds, best_r = max(recent, key=lambda x: (x[1]["best"], x[0]))  # 同点なら新しい日
        good_rows = [(ds, r) for ds, r in recent if r["best"] >= good]
        out["recent"] = {
            "from": recent[0][0], "to": recent[-1][0], "days": len(recent),
            "good_days": len(good_rows),
            "best": {"date": best_ds, "score": best_r["best"], "time": best_r["best_time"]},
            "avg_best": _mean(r["best"] for _, r in recent),
            "last7": [[ds, r["best"]] for ds, r in recent[-7:]],
        }
        out["time"] = {
            "all": _counts(time_bucket(r["best_time"]) for _, r in recent),
            "good": _counts(time_bucket(r["best_time"]) for _, r in good_rows),
        }
        out["swell"] = {
            "days": sum(1 for _, r in recent if r["swell_dir"]),
            "dir": _counts(r["swell_dir"] for _, r in recent),
            "good_dir": _counts(r["swell_dir"] for _, r in good_rows),
            "period_s": _median(r["period_s"] for _, r in recent),
            "height_m": _median(r["height_m"] for _, r in recent),
        }
    if season:
        out["season"] = {
            "name": season_name, "from": season[0][0], "to": season[-1][0], "days": len(season),
            "avg_best": _mean(r["best"] for _, r in season),
            "good_days": sum(1 for _, r in season if r["best"] >= good),
        }
    return out


def build_stats(digest: dict, *, now: Optional[datetime] = None) -> Optional[dict]:
    """控えから stats/spot_history.json の中身を作る。確定日が無ければ None。"""
    days = {k: v for k, v in (digest.get("days") or {}).items() if v.get("final")}
    if not days:
        return None
    as_of_s = max(days)
    as_of = date.fromisoformat(as_of_s)
    version = days[as_of_s].get("scoring_version")
    season_name, season_start = season_of(as_of)
    series: dict[str, list[tuple[str, dict]]] = {}
    for ds in sorted(days):
        if days[ds].get("scoring_version") != version:
            continue
        for pid, r in days[ds]["points"].items():
            row = _row(r)
            if row["best"] is None:
                continue
            series.setdefault(pid, []).append((ds, row))
    now = now or datetime.now(timezone.utc)
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": now.isoformat(timespec="seconds"),
        "as_of": as_of_s,
        "scoring_version": version,
        "good_threshold": GOOD,
        "recent_days": RECENT_DAYS,
        "season": {"name": season_name, "start": season_start.isoformat()},
        "basis": "各時刻をいちばん直前の予報で数えた日中の予報スコア（0〜100）の、日ごとの最高点",
        "points": {pid: point_stats(rows, as_of=as_of, season_name=season_name, season_start=season_start)
                   for pid, rows in sorted(series.items())},
    }


def dump(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def load_json(store, key: str) -> Optional[dict]:
    raw = store.get(key)
    return None if raw is None else json.loads(raw.decode("utf-8"))


def apply(store, *, today: Optional[date] = None, now: Optional[datetime] = None, log=print,
          prefetch: Optional[Callable[[list[str]], dict[str, Optional[bytes]]]] = None) -> dict:
    """控えを更新し、集計を書き出す。store は daily_archive.Store と同じ get/put。

    prefetch(keys) を渡すと、読む日のファイルをまとめて先に取る（R2 を並列で読むため）。"""
    now = now or datetime.now(timezone.utc)
    today = today or now.astimezone(JST).date()
    index = load_json(store, ARCHIVE_INDEX_KEY)
    if index is None:
        raise RuntimeError(f"{ARCHIVE_INDEX_KEY} がありません")
    digest = load_json(store, DIGEST_KEY)
    cache: dict[str, Optional[bytes]] = {}
    if prefetch:
        cache = prefetch([day_key(d) for d in days_to_fetch(digest, index, today=today)])

    def get_day(d: date) -> Optional[dict]:
        k = day_key(d)
        raw = cache[k] if k in cache else store.get(k)
        return None if raw is None else json.loads(raw.decode("utf-8"))

    digest, fetched = update_digest(digest, index, get_day, today=today, log=log)
    stats = build_stats(digest, now=now)
    if stats is None:
        raise RuntimeError("確定した日がまだありません")
    store.put(DIGEST_KEY, dump(digest))
    store.put(STATS_KEY, dump(stats))
    log(f"[spot-history] as_of={stats['as_of']} points={len(stats['points'])} fetched={len(fetched)}")
    return {"as_of": stats["as_of"], "points": len(stats["points"]), "fetched": fetched}
