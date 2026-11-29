"""予報の「地点×日（日本時間）」の要約を、毎回の予報から更新して残す（内部用アーカイブ）。

目的: 季節・台風・「この冬 70 点以上の日は何日」などの集計記事と、毎週の「今週の波の振り返り」の材料。
dashboard.json は毎回上書きされるので、その日のうちに残さないと（git 履歴以外からは）戻らない。

置き場所（R2 bucket wavehack-data、公開ルートからは参照しない）
  archive/daily/YYYY/MM/DD.json   1日1ファイル。全地点ぶん
  archive/daily/index.json        どの日があるか・確定済みか（読み込み失敗と「まだ無い」を区別するため）

1日のファイルの中身（地点ごと）
  hourly   その日の各時刻について「いちばん新しい予報回」の値（＝いちばん直前の予報。fhour 最小）。
           列ごとの配列（{"hour": [0, 1, ...], "composite": [...], ...}）。hourly_from_cols() で行に戻せる
           新しい予報回が来るたびに時刻単位で上書きする。数値は後でスコアを計算し直せるように素の値を残す
  summary  hourly から作った日中の要約（最高点とその時刻、55 点以上の時間数、平均点、うねり・風の代表値、潮）
           その日になってから最後に出た予報で確定する（日付が過ぎると新しい予報回はその日を含まないので動かない）
  by_lead  何日前の予報だったか別の要約。"1" は前日に出た予報回のうち最新のもの、"2" は2日前…（当たり外れの検証用）

予報回の日付（lead の基準）は run_base_utc を日本時間にした日付。18UTC 発表回は翌日 03 時 JST なので「当日の予報」扱い。

このファイルは内部用。予報モデルの提供元の名前は入れない（公開物に出さない方針）。
外部ライブラリ不要（標準ライブラリのみ）。
"""
from __future__ import annotations

import json
import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from typing import Any, Iterable, Protocol

JST = timezone(timedelta(hours=9))
SCHEMA_VERSION = 1
GOOD = 55  # design_regulation 5-B の「好条件」しきい値。weekly_recap.py と同じ
MAX_LEAD_DAYS = 8
PREFIX = "archive/daily"
INDEX_KEY = f"{PREFIX}/index.json"

# hourly に残す素の値（dashboard.json の slot と同じ名前）
HOURLY_FIELDS = (
    "fhour", "is_extended", "is_daylight", "composite", "rank",
    "htsgw_m", "perpw_s", "dirpw_deg", "swell1_m", "swdir1_deg",
    "wind_ms", "wdir_deg", "wind_label", "tide_m", "tide_phase",
    "swell_score", "wind_score", "tide_score", "size_score",
)

# hourly は時刻を「時」（0〜23、日本時間）で持つ。予報回は 時刻 − fhour で戻せるので持たない
HOURLY_COLUMNS = ("hour",) + HOURLY_FIELDS
# by_lead に残す項目（検証に要るものだけ。ファイルを小さく保つ）
LEAD_FIELDS = ("best_score", "best_time", "good_hours", "avg_score", "swell", "wind", "fhour_max")
LEAD_AT_BEST = ("htsgw_m", "perpw_s", "dirpw_deg", "wind_ms", "wdir_deg", "wind_label", "is_extended")

DIR16 = ("北", "北北東", "北東", "東北東", "東", "東南東", "南東", "南南東",
         "南", "南南西", "南西", "西南西", "西", "西北西", "北西", "北北西")


# ============================================================
# 小物
# ============================================================
def score_of(composite: float | None) -> int | None:
    """weekly_recap.py と同じ: round(composite*100)、0〜100 に丸める。"""
    if composite is None:
        return None
    return round(max(0.0, min(1.0, float(composite))) * 100)


def dir16(deg: float | None) -> str | None:
    if deg is None:
        return None
    return DIR16[int(((deg % 360) + 11.25) // 22.5) % 16]


def circular_mean(degs: Iterable[float | None], weights: Iterable[float] | None = None) -> float | None:
    vals = list(degs)
    ws = list(weights) if weights is not None else [1.0] * len(vals)
    x = y = 0.0
    for d, w in zip(vals, ws):
        if d is None:
            continue
        x += w * math.cos(math.radians(d))
        y += w * math.sin(math.radians(d))
    if abs(x) < 1e-9 and abs(y) < 1e-9:
        return None
    return round(math.degrees(math.atan2(y, x)) % 360, 1)


def to_cols(rows: list[dict], fields: Iterable[str]) -> dict[str, list]:
    """行の並びを列ごとの配列にする（同じ名前を何千回も書かずに済み、ファイルが数分の一になる）。"""
    return {f: [r.get(f) for r in rows] for f in fields} if rows else {}


def from_cols(cols: dict[str, list]) -> list[dict]:
    if not cols:
        return []
    names = list(cols)
    return [dict(zip(names, vals)) for vals in zip(*(cols[n] for n in names))]


def hourly_to_cols(rows: list[dict]) -> dict[str, list]:
    return to_cols([{**r, "hour": jst(r["timestamp_jst"]).hour} for r in rows], HOURLY_COLUMNS)


def hourly_from_cols(cols: dict[str, list], d: date) -> list[dict]:
    out = []
    for r in from_cols(cols):
        t = datetime(d.year, d.month, d.day, r.pop("hour"), tzinfo=JST)
        run = (t - timedelta(hours=r["fhour"])).astimezone(timezone.utc)
        out.append({"timestamp_jst": t.isoformat(), "run_base_utc": run.isoformat(), **r})
    return out


def _r(v: float | None, nd: int = 2) -> float | None:
    return None if v is None else round(float(v), nd)


def _median(vals: list[float]) -> float | None:
    vals = [v for v in vals if v is not None]
    return round(median(vals), 2) if vals else None


def _mode(vals: list[Any]) -> Any:
    vals = [v for v in vals if v]
    if not vals:
        return None
    counts: dict[Any, int] = {}
    for v in vals:
        counts[v] = counts.get(v, 0) + 1
    return max(counts, key=lambda k: (counts[k], -vals.index(k)))


def jst(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(JST)


def run_issue_date(run_base_utc: str) -> date:
    """予報回の日付（日本時間）。lead_days の基準。"""
    return jst(run_base_utc).date()


def day_key(d: date) -> str:
    return f"{PREFIX}/{d.year:04d}/{d.month:02d}/{d.day:02d}.json"


# ============================================================
# 潮回り（月齢から。日本の潮汐表で使われる月齢→潮名の対応）
# ============================================================
_TIDE_NAMES = (
    "大潮", "大潮", "大潮", "中潮", "中潮", "中潮", "中潮", "小潮", "小潮", "小潮",
    "長潮", "若潮", "中潮", "中潮", "大潮", "大潮", "大潮", "大潮", "中潮", "中潮",
    "中潮", "中潮", "小潮", "小潮", "小潮", "長潮", "若潮", "中潮", "中潮", "大潮",
)


def _new_moon_jde(k: int) -> float:
    """Meeus『Astronomical Algorithms』49章の新月時刻（主要な補正項のみ。誤差は数分）。"""
    T = k / 1236.85
    jde = (2451550.09766 + 29.530588861 * k + 0.00015437 * T**2
           - 0.000000150 * T**3 + 0.00000000073 * T**4)
    E = 1 - 0.002516 * T - 0.0000074 * T**2
    rad = math.radians
    M = rad(2.5534 + 29.10535670 * k - 0.0000014 * T**2 - 0.00000011 * T**3)
    Mp = rad(201.5643 + 385.81693528 * k + 0.0107582 * T**2 + 0.00001238 * T**3
             - 0.000000058 * T**4)
    F = rad(160.7108 + 390.67050284 * k - 0.0016118 * T**2 - 0.00000227 * T**3
            + 0.000000011 * T**4)
    Om = rad(124.7746 - 1.56375588 * k + 0.0020672 * T**2 + 0.00000215 * T**3)
    s = math.sin
    jde += (-0.40720 * s(Mp) + 0.17241 * E * s(M) + 0.01608 * s(2 * Mp) + 0.01039 * s(2 * F)
            + 0.00739 * E * s(Mp - M) - 0.00514 * E * s(Mp + M) + 0.00208 * E * E * s(2 * M)
            - 0.00111 * s(Mp - 2 * F) - 0.00057 * s(Mp + 2 * F) + 0.00056 * E * s(2 * Mp + M)
            - 0.00042 * s(3 * Mp) + 0.00042 * E * s(M + 2 * F) + 0.00038 * E * s(M - 2 * F)
            - 0.00024 * E * s(2 * Mp - M) - 0.00017 * s(Om))
    return jde


def moon_age(d: date) -> float:
    """その日の正午（日本時間）の月齢。"""
    noon = datetime(d.year, d.month, d.day, 12, tzinfo=JST).astimezone(timezone.utc)
    jd = noon.timestamp() / 86400.0 + 2440587.5
    k = math.floor((jd - 2451550.09766) / 29.530588861)
    while _new_moon_jde(k) > jd:
        k -= 1
    while _new_moon_jde(k + 1) <= jd:
        k += 1
    return round(jd - _new_moon_jde(k), 1)


def tide_name(d: date) -> str:
    return _TIDE_NAMES[min(int(moon_age(d)), 29)]


# ============================================================
# 要約
# ============================================================
def _weights(times: list[datetime]) -> list[float]:
    """各時刻が代表する時間（時間単位）。次の時刻までの間隔、最大 3 時間。最後は前の間隔。"""
    if not times:
        return []
    if len(times) == 1:
        return [1.0]
    gaps = [min((b - a).total_seconds() / 3600.0, 3.0) for a, b in zip(times, times[1:])]
    return gaps + [gaps[-1]]


def summarize_day(hourly: list[dict], tide_series: list[tuple[datetime, float]], d: date) -> dict | None:
    """その日の slot 群（時刻順でなくてよい）から日中の要約を作る。日中の値が無ければ None。"""
    rows = sorted((r for r in hourly if r.get("composite") is not None), key=lambda r: r["timestamp_jst"])
    if not rows:
        return None
    times = [jst(r["timestamp_jst"]) for r in rows]
    weights = _weights(times)
    day = [(r, t, w) for r, t, w in zip(rows, times, weights) if r.get("is_daylight")]
    if not day:
        return None
    top_r, top_t, _ = max(day, key=lambda x: (x[0]["composite"], -x[1].timestamp()))
    total_h = sum(w for _, _, w in day)
    scores = [(score_of(r["composite"]), w) for r, _, w in day]
    good_h = sum(w for s, w in scores if s is not None and s >= GOOD)
    swell_dir = circular_mean([r.get("dirpw_deg") for r, _, _ in day])
    wind_dir = circular_mean([r.get("wdir_deg") for r, _, _ in day],
                             [max(r.get("wind_ms") or 0.0, 0.0) for r, _, _ in day])
    runs = sorted({r["run_base_utc"] for r, _, _ in day if r.get("run_base_utc")})
    newest = runs[-1] if runs else None

    tide_vals = [v for t, v in tide_series if t.date() == d and v is not None]
    tide: dict[str, Any] = {"name": tide_name(d), "moon_age": moon_age(d)}
    if tide_vals:
        tide.update(range_m=_r(max(tide_vals) - min(tide_vals)), max_m=_r(max(tide_vals)),
                    min_m=_r(min(tide_vals)))

    return {
        "best_score": score_of(top_r["composite"]),
        "best_time": top_t.strftime("%H:%M"),
        "best_composite": _r(top_r["composite"], 3),
        "best_rank": top_r.get("rank"),
        "good_hours": round(good_h, 1),
        "avg_score": round(sum(s * w for s, w in scores if s is not None) / total_h, 1) if total_h else None,
        "daylight_hours": round(total_h, 1),
        "daylight_from": day[0][1].strftime("%H:%M"),
        "daylight_to": day[-1][1].strftime("%H:%M"),
        "at_best": {
            "htsgw_m": top_r.get("htsgw_m"), "perpw_s": top_r.get("perpw_s"),
            "dirpw_deg": top_r.get("dirpw_deg"), "swell_dir_label": dir16(top_r.get("dirpw_deg")),
            "wind_ms": top_r.get("wind_ms"), "wdir_deg": top_r.get("wdir_deg"),
            "wind_dir_label": dir16(top_r.get("wdir_deg")), "wind_label": top_r.get("wind_label"),
            "tide_m": top_r.get("tide_m"), "tide_phase": top_r.get("tide_phase"),
            "is_extended": bool(top_r.get("is_extended")),
            "fhour": top_r.get("fhour"), "run_base_utc": top_r.get("run_base_utc"),
        },
        # 日中の代表値: 高さ・周期は中央値、向きはベクトル平均（風は風速で重み付け）
        "swell": {
            "height_m": _median([r.get("htsgw_m") for r, _, _ in day]),
            "height_max_m": _r(max((r.get("htsgw_m") or 0.0) for r, _, _ in day)),
            "primary_m": _median([r.get("swell1_m") for r, _, _ in day]),
            "period_s": _median([r.get("perpw_s") for r, _, _ in day]),
            "dir_deg": swell_dir, "dir_label": dir16(swell_dir),
        },
        "wind": {
            "speed_ms": _median([r.get("wind_ms") for r, _, _ in day]),
            "speed_max_ms": _r(max((r.get("wind_ms") or 0.0) for r, _, _ in day), 1),
            "dir_deg": wind_dir, "dir_label": dir16(wind_dir),
            "label": _mode([r.get("wind_label") for r, _, _ in day]),
        },
        "tide": tide,
        "source_runs": runs,
        "newest_run_base_utc": newest,
        "lead_days": (d - run_issue_date(newest)).days if newest else None,
        "fhour_max": max((r.get("fhour") or 0) for r, _, _ in day),
    }


# ============================================================
# 予報回（dashboard.json）→ 地点×日の素材
# ============================================================
def point_id_of(p: dict, aliases: dict[str, str] | None = None) -> str | None:
    pid = (p.get("tide_station") or {}).get("point_id")
    if pid:
        return pid
    name_en = p.get("name_en") or ""
    if aliases and name_en in aliases:
        return aliases[name_en]
    slug = "".join(c if c.isalnum() else "-" for c in name_en.lower()).strip("-")
    return slug or None


def extract_run(dashboard: dict, aliases: dict[str, str] | None = None) -> dict:
    """dashboard.json 1回分を {date: {point_id: {"meta":…, "slots":[…], "tide":[…]}}} にする。"""
    run = dashboard.get("run_base_utc")
    if not run:
        raise ValueError("run_base_utc が無い dashboard.json は保存しない")
    run_dt = datetime.fromisoformat(run.replace("Z", "+00:00")).astimezone(timezone.utc)
    run = run_dt.isoformat()
    out: dict[date, dict[str, dict]] = {}
    for p in dashboard.get("points", []):
        pid = point_id_of(p, aliases)
        if not pid:
            continue
        meta = {"point_name": p.get("point_name"), "area": p.get("area") or "",
                "name_en": p.get("name_en")}
        for s in p.get("slots", []):
            ts = s.get("timestamp_jst")
            if not ts or s.get("composite") is None:
                continue
            d = jst(ts).date()
            slot = {"timestamp_jst": jst(ts).isoformat(), "run_base_utc": run}
            slot.update({k: s.get(k) for k in HOURLY_FIELDS})
            # fhour は時刻と予報回から計算し直す（保存時は fhour から予報回を戻すので、必ず一致させる）
            slot["fhour"] = round((jst(ts) - run_dt).total_seconds() / 3600)
            out.setdefault(d, {}).setdefault(pid, {"meta": meta, "slots": [], "tide": []})["slots"].append(slot)
        tide_src = p.get("tide_hourly") or [{"timestamp_jst": s.get("timestamp_jst"), "tide_m": s.get("tide_m")}
                                            for s in p.get("slots", [])]
        for t in tide_src:
            if t.get("timestamp_jst") and t.get("tide_m") is not None:
                d = jst(t["timestamp_jst"]).date()
                if d in out and pid in out[d]:
                    out[d][pid]["tide"].append({"timestamp_jst": jst(t["timestamp_jst"]).isoformat(),
                                                "tide_m": t["tide_m"]})
    return out


def _tide_series(rows: list[dict]) -> list[tuple[datetime, float]]:
    return [(jst(r["timestamp_jst"]), r["tide_m"]) for r in rows if r.get("tide_m") is not None]


def new_day_doc(d: date) -> dict:
    return {"schema_version": SCHEMA_VERSION, "date": d.isoformat(), "final": False,
            "good_threshold": GOOD, "score": "round(composite*100)、日中（is_daylight）のみ",
            "runs": [], "points": {}}


def merge_run_into_day(doc: dict, d: date, per_point: dict[str, dict], run: dict) -> bool:
    """1回の予報回を1日の文書へ取り込む。新しい予報回（run_base_utc が大きい方）が時刻ごとに勝つので、
    取り込む順番に関係なく同じ結果になる。変化があれば True。"""
    run_base = run["run_base_utc"]
    lead = (d - run_issue_date(run_base)).days
    before = json.dumps(doc, sort_keys=True, ensure_ascii=False)
    if run_base not in [r["run_base_utc"] for r in doc["runs"]]:
        doc["runs"].append({"run_base_utc": run_base, "generated_at": run.get("generated_at"),
                            "scoring_version": run.get("scoring_version"), "lead_days": lead})
        doc["runs"].sort(key=lambda r: r["run_base_utc"])
    for pid, src in per_point.items():
        pt = doc["points"].setdefault(pid, {"hourly": {}, "tide_hourly": {}, "by_lead": {}})
        newer_meta = run_base >= pt.get("meta_run", "")
        if newer_meta:
            pt.update(src["meta"])
            pt["meta_run"] = run_base
            pt["scoring_version"] = run.get("scoring_version")
        # 時刻ごとに新しい予報回を採る
        by_ts = {h["timestamp_jst"]: h for h in hourly_from_cols(pt["hourly"], d)}
        for s in src["slots"]:
            cur = by_ts.get(s["timestamp_jst"])
            if cur is None or s["run_base_utc"] > cur["run_base_utc"]:
                by_ts[s["timestamp_jst"]] = s
        hourly = [by_ts[k] for k in sorted(by_ts)]
        pt["hourly"] = hourly_to_cols(hourly)
        if src["tide"] and (newer_meta or not pt["tide_hourly"]):
            pt["tide_hourly"] = to_cols(sorted(src["tide"], key=lambda t: t["timestamp_jst"]),
                                        ("timestamp_jst", "tide_m"))
        tide = _tide_series(from_cols(pt["tide_hourly"])) or _tide_series(hourly)
        pt["summary"] = summarize_day(hourly, tide, d)
        # 何日前の予報だったか（前日以前に出た回だけ。当日の回は途中からしか無いので summary が担う）
        if 1 <= lead <= MAX_LEAD_DAYS:
            key = str(lead)
            cur = pt["by_lead"].get(key)
            if cur is None or run_base >= cur["run_base_utc"]:
                lead_sum = summarize_day(src["slots"], tide, d)
                if lead_sum is not None:
                    pt["by_lead"][key] = {"run_base_utc": run_base,
                                          "scoring_version": run.get("scoring_version"),
                                          **{k: lead_sum[k] for k in LEAD_FIELDS},
                                          "at_best": {k: lead_sum["at_best"][k] for k in LEAD_AT_BEST}}
    doc["points"] = dict(sorted(doc["points"].items()))
    return json.dumps(doc, sort_keys=True, ensure_ascii=False) != before


# ============================================================
# 置き場所（R2 / ローカル）
# ============================================================
class Store(Protocol):
    def get(self, key: str) -> bytes | None: ...  # 無ければ None。読めないときは例外
    def put(self, key: str, body: bytes) -> None: ...


class LocalStore:
    """ローカルのフォルダを R2 の代わりに使う（過去分の取り込み・テスト用）。"""

    def __init__(self, root: Path):
        self.root = Path(root)

    def get(self, key: str) -> bytes | None:
        p = self.root / key
        return p.read_bytes() if p.exists() else None

    def put(self, key: str, body: bytes) -> None:
        p = self.root / key
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_bytes(body)
        tmp.replace(p)


def _dump(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def load_json(store: Store, key: str) -> dict | None:
    raw = store.get(key)
    if raw is None:
        return None
    return json.loads(raw.decode("utf-8"))


def apply_dashboard(store: Store, dashboard: dict, *, aliases: dict[str, str] | None = None,
                    now: datetime | None = None, log=print) -> dict:
    """1回の予報回を保存先に反映する。返り値は書いた日付などの記録。

    安全策: index.json に載っている日が読めない／壊れている場合は例外にして何も書かない
    （読めないのを「まだ無い」と取り違えて、それまでの要約を消さないため）。
    """
    now = now or datetime.now(timezone.utc)
    raw_run = dashboard.get("run_base_utc")
    if raw_run:
        raw_run = datetime.fromisoformat(raw_run.replace("Z", "+00:00")).astimezone(timezone.utc).isoformat()
    run = {"run_base_utc": raw_run, "generated_at": dashboard.get("generated_at"),
           "scoring_version": dashboard.get("scoring_version")}
    days = extract_run(dashboard, aliases)
    if not days:
        raise ValueError("保存できる slot がありません")
    index = load_json(store, INDEX_KEY) or {"schema_version": SCHEMA_VERSION, "dates": {}}
    first_day = min(days)

    pending: dict[str, bytes] = {}
    written, finalized = [], []
    for d in sorted(days):
        key = day_key(d)
        known = d.isoformat() in index["dates"]
        doc = load_json(store, key)
        if doc is None:
            if known:
                raise RuntimeError(f"{key} は index にあるのに読めません。上書きを止めます")
            doc = new_day_doc(d)
        if merge_run_into_day(doc, d, days[d], run):
            doc["updated_at"] = now.isoformat(timespec="seconds")
            pending[key] = _dump(doc)
            written.append(d.isoformat())
        index["dates"][d.isoformat()] = {
            "final": doc.get("final", False), "points": len(doc["points"]),
            "newest_run_base_utc": doc["runs"][-1]["run_base_utc"] if doc["runs"] else None,
        }
    # この予報回より前の日は、もう新しい予報が来ないので確定にする
    for ds, info in sorted(index["dates"].items()):
        if info.get("final") or date.fromisoformat(ds) >= first_day:
            continue
        key = day_key(date.fromisoformat(ds))
        doc = load_json(store, key)
        if doc is None:
            raise RuntimeError(f"{key} は index にあるのに読めません。確定処理を止めます")
        doc["final"] = True
        doc["finalized_at"] = now.isoformat(timespec="seconds")
        pending[key] = _dump(doc)
        info["final"] = True
        finalized.append(ds)

    index["updated_at"] = now.isoformat(timespec="seconds")
    index["dates"] = dict(sorted(index["dates"].items()))
    for key, body in pending.items():  # 日のファイルを先に、index を最後に書く
        store.put(key, body)
    store.put(INDEX_KEY, _dump(index))
    log(f"[daily-archive] run={run['run_base_utc']} written={written} finalized={finalized}")
    return {"run_base_utc": run["run_base_utc"], "written": written, "finalized": finalized}
