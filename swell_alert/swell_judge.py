"""うねり速報: 2〜4日後に「ふだんより明らかに大きいうねり」か「めったにない良い条件」が来るエリアを決める。

標準ライブラリだけで書く（GitHub Actions の素の python3 でも、過去の検証 scripts/backtest_swell_alert.py でも同じ判定を使う）。

材料（どれも pipeline が作っているもの）
  予報      R2 dashboard.json の slots。日ごとに daily_archive.summarize_day で「日中の要約」にする
            （archive/daily の by_lead と同じ作り方なので、過去の検証と本番の判定が同じ数字になる）
  ふだん    R2 stats/spot_history.json の points[id].swell.height_m（直近30日の「日中の波高の中央値」の中央値）

地点の判定（その日の日中）
  big   予報の波高（日中の中央値）が ふだんの RATIO 倍以上（ふだんは FLOOR_M 未満を FLOOR_M とみなす）
        かつ 周期（日中の中央値）PERIOD_S 秒以上、かつ いちばん良い時間のサイズ MIN_SURF_M 以上、
        かつ その日の最高点 MIN_SCORE 以上（荒れて入れない日は知らせない）
  good  その日の最高点 GOOD_SCORE 以上（採点 v0.7 以降だけ。点の付き方が違う古い版では数えない）
エリアの判定（nationwide_points の area_name。宮崎の初期9地点は「宮崎」）
  big  の地点が NEED_BIG 以上（エリアの地点数がそれより少なければ全部）→ 大きいうねり
  good の地点が NEED_GOOD 以上（同上）→ 良い条件

同じうねりで何度も出さない
  - 同じエリアで、前に知らせた日の前後 SAME_DAYS 日以内は出さない
  - 同じ海（太平洋 / 日本海 / 東シナ海）で、SAME_COAST_RUN_DAYS 日以内に知らせた速報と日が前後 SAME_DAYS 日以内なら
    同じうねりとみなして出さない（台風のうねりが数日かけて各地に届くときに、毎日別のエリアで出さないため）
  - 1回の判定で出すのは1件だけ。同じ海で同じ日（前後1日）に条件を満たしたほかのエリアは「ほかにも」として同じ速報に載せる
  - 前に知らせた速報は、その日の前日まで見直し、サイズの区分が UPDATE_CLASSES 段以上変わったか、
    大きいうねりの条件を満たさなくなって1段以上小さくなったときだけ「更新」を1回だけ出す
数値の根拠は scripts/backtest_swell_alert.py（2026-10〜12 の実データで月に何件出るか）。
"""
from __future__ import annotations

import importlib.util
import json
import statistics
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

ROOT = Path(__file__).resolve().parent.parent
JST = timezone(timedelta(hours=9))


def _load(name: str, rel: str):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# パッケージの __init__ は yaml などを読むので、ファイルを直接読み込む（素の python3 で動かすため）
daily_archive = _load("daily_archive", "src/wavehack_pipeline/daily_archive.py")

# ---------------------------------------------------------------- 基準（scripts/backtest_swell_alert.py で決めた）
RATIO = 2.5          # ふだん（直近30日の中央値）の何倍
FLOOR_M = 0.4        # ふだんがこれより小さい地点は、これを「ふだん」とみなす（ふだん 0.2m の地点が 0.5m で 2.5倍、を拾わない）
PERIOD_S = 10.0      # 周期（日中の中央値）
MIN_SURF_M = 1.2     # いちばん良い時間のサイズ（アプリの「割れる波の大きさ」。ハラ・ムネ以上）
MIN_SCORE = 40       # 大きくても、その日の最高点がこれ未満（荒れて入れない）なら知らせない
GOOD_SCORE = 90      # 良い条件（v0.7 の点）
GOOD_SCORING = 0.7   # good を数える採点の版（これより古い版は点の付き方が違う）
NEED_BIG = 2
NEED_GOOD = 3
LEADS = (2, 3, 4)    # 何日後を知らせるか
SAME_DAYS = 1
SAME_COAST_RUN_DAYS = 3
UPDATE_CLASSES = 2
OVERHEAD_M = 1.7     # これ以上は「上級者向け・無理をしない」を入れる（アプリのオーバーヘッドの境目）
MIN_BASE_DAYS = 15   # ふだんの値に使う日数がこれより少ない地点は判定しない

SEA = {"北海道": "日本海", "日本海北部": "日本海", "日本海西部": "日本海", "福岡周辺": "日本海", "東シナ海": "東シナ海"}
MIYAZAKI_PORTS = {"MG", "AB"}  # 宮崎の初期9地点は nationwide_points に無いので潮位港で判定（reel/build_reel_data.py と同じ）

# アプリの「割れる波の大きさ」（front の src/app/_shared/wave-size.ts・reel/narration_scenes.surf_m と同じ式）
_PF = [(6, 0.8), (8, 1.05), (10, 1.5), (12, 1.65), (14, 1.8)]
SIZE_STEPS = ((0.5, "スネ・ヒザ"), (0.9, "モモ・コシ"), (1.3, "ハラ・ムネ"), (1.7, "カタ・アタマ"))


def surf_m(m: Optional[float], per: Optional[float] = None) -> float:
    m = float(m or 0.0)
    if not per or per <= 0:
        return m
    if per <= _PF[0][0]:
        return m * _PF[0][1]
    for (t0, f0), (t1, f1) in zip(_PF, _PF[1:]):
        if per <= t1:
            return m * (f0 + (f1 - f0) * (per - t0) / (t1 - t0))
    return m * _PF[-1][1]


def _cm(s: float) -> int:
    return int(s * 10 + 0.5) * 10  # 表示する小数1桁の値で区分（JS の Math.round と同じ丸め）


def size_class(s: float) -> int:
    """0: スネ・ヒザ / 1: モモ・コシ / 2: ハラ・ムネ / 3: カタ・アタマ / 4: オーバーヘッド"""
    cm = _cm(s)
    return sum(1 for lim, _ in SIZE_STEPS if cm >= lim * 100)


def size_label(s: float) -> str:
    c = size_class(s)
    return SIZE_STEPS[c][1] if c < len(SIZE_STEPS) else "オーバーヘッド"


def size_text(s: float) -> str:
    """画面・キャプション用の大きさ。3m を超える予報は数字を出しすぎない（「3m以上」）。"""
    return "3m以上" if s >= 3.0 else f"約{s:.1f}m"


def coast(area: str) -> str:
    return SEA.get(area, "太平洋")


# ---------------------------------------------------------------- 地点×日の材料
@dataclass
class PointDay:
    pid: str
    name: str
    area: str
    h: Optional[float]            # 日中の波高の中央値
    per: Optional[float]          # 日中の周期の中央値
    best: Optional[int]           # 日中の最高点
    best_time: Optional[str]
    ab_h: Optional[float]         # 最高点の時間の波高・周期
    ab_p: Optional[float]
    swell_dir: Optional[str]
    wind: Optional[str]
    scoring: Optional[float]
    base: Optional[float] = None  # ふだん（直近30日の中央値）

    @property
    def surf(self) -> float:
        return surf_m(self.ab_h, self.ab_p)

    @property
    def ratio(self) -> Optional[float]:
        if self.h is None or self.base is None:
            return None
        return self.h / max(self.base, FLOOR_M)

    def is_big(self) -> bool:
        r = self.ratio
        return (r is not None and r >= RATIO and (self.per or 0) >= PERIOD_S and self.surf >= MIN_SURF_M
                and (self.best or 0) >= MIN_SCORE)

    def is_good(self) -> bool:
        return (self.scoring or 0) >= GOOD_SCORING and (self.best or 0) >= GOOD_SCORE

    def view(self) -> dict:
        s = self.surf
        return {"pid": self.pid, "name": self.name, "h": self.h, "per": self.per, "best": self.best,
                "best_time": self.best_time, "surf": round(s, 2), "size": size_label(s), "size_text": size_text(s),
                "ratio": None if self.ratio is None else round(self.ratio, 2), "base": self.base,
                "swell_dir": self.swell_dir, "wind": self.wind, "big": self.is_big(), "good": self.is_good()}


def point_day_from_summary(pid: str, name: str, area: str, s: dict, scoring: Optional[float]) -> PointDay:
    """daily_archive.summarize_day の結果（または archive の by_lead[n]）から。"""
    sw, ab = s.get("swell") or {}, s.get("at_best") or {}
    return PointDay(pid=pid, name=name, area=area, h=sw.get("height_m"), per=sw.get("period_s"),
                    best=s.get("best_score"), best_time=s.get("best_time"), ab_h=ab.get("htsgw_m"), ab_p=ab.get("perpw_s"),
                    swell_dir=sw.get("dir_label"), wind=(s.get("wind") or {}).get("label") or ab.get("wind_label"),
                    scoring=scoring)


# ---------------------------------------------------------------- エリアの判定
def area_of(point_name: str, tide_port: Optional[str], pref: Optional[str], area_names: dict[str, str]) -> Optional[str]:
    if point_name in area_names:
        return area_names[point_name]
    if tide_port in MIYAZAKI_PORTS or not pref:
        return "宮崎"
    return None


def evaluate_area(points: list[PointDay], n_points: int) -> dict:
    """1エリア×1日。kind は "big" / "good" / None。top は見せる主役の地点（big はサイズ、good は点がいちばん）。"""
    have = [p for p in points if p.h is not None]
    if not have:
        return {"kind": None, "points": [], "top": None, "max_surf": 0.0, "max_best": 0, "strength": 0.0}
    big = [p for p in have if p.is_big()]
    good = [p for p in have if p.is_good()]
    kind = None
    if len(big) >= min(NEED_BIG, n_points):
        kind = "big"
    elif len(good) >= min(NEED_GOOD, n_points):
        kind = "good"
    if kind == "big":
        hits = sorted(big, key=lambda p: (-p.surf, -(p.best or 0), p.name))
        # 大きさは 3m で頭打ちにして点を重く見る（台風で全国が大きい日に、荒れて点の低いエリアを主役にしない）
        strength = min(hits[0].surf, 3.0) + (hits[0].best or 0) / 50
    elif kind == "good":
        hits = sorted(good, key=lambda p: (-(p.best or 0), -p.surf, p.name))
        strength = (hits[0].best or 0) / 100
    else:
        hits, strength = [], 0.0
    return {"kind": kind, "points": hits, "top": hits[0] if hits else None,
            "max_surf": round(max(p.surf for p in have), 2), "max_best": max((p.best or 0) for p in have),
            "strength": round(strength, 3)}


def evaluate_day(points: Iterable[PointDay], n_by_area: dict[str, int]) -> dict[str, dict]:
    by: dict[str, list[PointDay]] = {}
    for p in points:
        by.setdefault(p.area, []).append(p)
    return {a: evaluate_area(lst, n_by_area.get(a, len(lst))) for a, lst in sorted(by.items())}


# ---------------------------------------------------------------- 同じうねりで何度も出さない
def alert_id(day: date, area_code: str, update: bool = False) -> str:
    return f"{day:%Y%m%d}-a{area_code}" + ("-u" if update else "")


def _d(s: str) -> date:
    return date.fromisoformat(s)


def suppressed(state: dict, area: str, day: date, run_date: date) -> Optional[str]:
    """前に知らせた速報と同じうねりなら理由を返す。"""
    for al in state.get("alerts", []):
        if al.get("is_update"):
            continue
        near = abs((day - _d(al["day"])).days) <= SAME_DAYS
        if not near:
            continue
        if al["area"] == area:
            return f"{al['id']} と同じうねり（同じエリア）"
        if area in (al.get("others") or []):
            return f"{al['id']} で「ほかにも」として知らせ済み"
        if coast(al["area"]) == coast(area) and (run_date - _d(al["run_date"])).days <= SAME_COAST_RUN_DAYS:
            return f"{al['id']} と同じうねり（同じ海で{SAME_COAST_RUN_DAYS}日以内）"
    return None


def needs_update(al: dict, ev: dict) -> Optional[str]:
    """前の速報から予報が大きく変わったか。変わっていれば理由。"""
    old, new = al["max_surf"], ev["max_surf"]
    oc, nc = size_class(old), size_class(new)
    if abs(nc - oc) >= UPDATE_CLASSES:
        return f"サイズの予報が{size_label(old)}→{size_label(new)}に変わった"
    if al["kind"] == "big" and ev["kind"] is None and nc < oc:
        return f"大きいうねりの条件を満たさなくなった（{size_label(old)}→{size_label(new)}）"
    return None


@dataclass
class Decision:
    new: Optional[dict]
    updates: list[dict]
    skipped: list[dict]


def decide(days: dict[date, dict[str, dict]], run_date: date, state: dict, area_codes: dict[str, str],
           update_days: Optional[dict[date, dict[str, dict]]] = None) -> Decision:
    """days: {対象日: evaluate_day の結果}（run_date から LEADS 日後）。update_days: 前の速報の見直し用（1日後〜）。
    state は R2 swell-alerts/state.json（{"alerts": [...]}）。state は書き換えない（呼び出し側が record で足す）。"""
    skipped: list[dict] = []
    updates: list[dict] = []
    look = {**(update_days or {}), **days}
    for al in state.get("alerts", []):
        if al.get("is_update") or al.get("updated"):
            continue
        d = _d(al["day"])
        lead = (d - run_date).days
        if not (1 <= lead < al["lead"]) or d not in look:
            continue
        ev = look[d].get(al["area"])
        if not ev:
            continue
        why = needs_update(al, ev)
        if why:
            updates.append(_alert(al["area"], d, run_date, ev, area_codes, kind=ev["kind"] or "down", update_of=al, reason=why))
    cands = []
    for d, by_area in sorted(days.items()):
        if (d - run_date).days not in LEADS:
            continue
        for a, ev in by_area.items():
            if not ev["kind"]:
                continue
            why = suppressed(state, a, d, run_date)
            if why:
                skipped.append({"area": a, "day": d.isoformat(), "kind": ev["kind"], "reason": why})
                continue
            cands.append((a, d, ev))
    new = None
    if cands:
        cands.sort(key=lambda c: (c[2]["kind"] != "big", -c[2]["strength"], c[1], c[0]))
        a, d, ev = cands[0]
        others = []
        for a2, d2, ev2 in cands[1:]:
            if a2 != a and a2 not in others and coast(a2) == coast(a) and abs((d2 - d).days) <= SAME_DAYS:
                others.append(a2)
        new = _alert(a, d, run_date, ev, area_codes, kind=ev["kind"], others=others)
    return Decision(new=new, updates=updates[:1], skipped=skipped)


def _alert(area: str, d: date, run_date: date, ev: dict, area_codes: dict[str, str], *, kind: str,
           others: Optional[list[str]] = None, update_of: Optional[dict] = None, reason: Optional[str] = None) -> dict:
    pts = [p.view() for p in ev["points"]] if ev["points"] else []
    top = ev["top"].view() if ev["top"] else None
    rec = {
        "id": alert_id(d, area_codes.get(area, "00"), update=update_of is not None),
        "area": area, "coast": coast(area), "day": d.isoformat(), "run_date": run_date.isoformat(),
        "lead": (d - run_date).days, "kind": kind, "max_surf": ev["max_surf"], "max_best": ev["max_best"],
        "strength": ev["strength"], "others": others or [], "top": top, "points": pts[:6],
        "caution": max([ev["max_surf"]] + [p["surf"] for p in pts]) >= OVERHEAD_M,
        "is_update": update_of is not None,
    }
    if update_of is not None:
        rec.update(update_of=update_of["id"], reason=reason, prev_max_surf=update_of["max_surf"], prev_kind=update_of["kind"])
    return rec


def record(state: dict, alert: dict, status: str, now: Optional[datetime] = None) -> dict:
    """state に速報を足した新しい state（元の state は変えない）。更新を出したら元の速報に updated を付ける。"""
    out = json.loads(json.dumps(state or {"alerts": []}))
    out.setdefault("alerts", [])
    keep = {k: alert[k] for k in ("id", "area", "coast", "day", "run_date", "lead", "kind", "max_surf", "others", "is_update")}
    keep.update(status=status, created_at=(now or datetime.now(timezone.utc)).isoformat(timespec="seconds"))
    if alert.get("update_of"):
        keep["update_of"] = alert["update_of"]
        for al in out["alerts"]:
            if al["id"] == alert["update_of"]:
                al["updated"] = True
    out["alerts"] = [al for al in out["alerts"] if al["id"] != alert["id"]] + [keep]
    return out


def prune(state: dict, today: date, keep_days: int = 60) -> dict:
    """古い速報を落とす（判定に使うのは前後数日だけ）。"""
    out = dict(state or {})
    out["alerts"] = [al for al in out.get("alerts", []) if (today - _d(al["day"])).days <= keep_days]
    return out


# ---------------------------------------------------------------- 本番: dashboard.json + spot_history.json から
def load_areas(path: Optional[Path] = None) -> tuple[dict[str, str], dict[str, str], dict[str, list[str]]]:
    """(地点名→エリア名, エリア名→エリアコード, エリア名→都道府県)"""
    nw = json.loads((path or ROOT / "reel/assets/nationwide_points.json").read_text(encoding="utf-8"))
    names = {p["name"]: p["area_name"] for p in nw["points"]}
    codes = {a["name"]: a["code"] for a in nw["areas"]}
    prefs = {a["name"]: a.get("prefectures") or [] for a in nw["areas"]}
    return names, codes, prefs


def baselines(spot_history: Optional[dict]) -> dict[str, float]:
    out = {}
    for pid, st in ((spot_history or {}).get("points") or {}).items():
        sw, rc = st.get("swell") or {}, st.get("recent") or {}
        if sw.get("height_m") is not None and (rc.get("days") or 0) >= MIN_BASE_DAYS:
            out[pid] = float(sw["height_m"])
    return out


def run_date_of(dashboard: dict) -> date:
    return daily_archive.run_issue_date(dashboard["run_base_utc"])


def dashboard_days(dashboard: dict, spot_history: Optional[dict], area_names: dict[str, str],
                   targets: Iterable[date]) -> tuple[dict[date, dict[str, dict]], dict[date, dict[str, list[PointDay]]]]:
    """予報1回分から {日: evaluate_day} と、見せるための地点の材料 {日: {エリア: [PointDay]}}。"""
    base = baselines(spot_history)
    run = dashboard.get("run_base_utc")
    scoring = dashboard.get("scoring_version")
    try:
        scoring = float(scoring) if scoring is not None else None
    except (TypeError, ValueError):
        scoring = None
    targets = sorted(set(targets))
    per_day: dict[date, list[PointDay]] = {d: [] for d in targets}
    n_by_area: dict[str, int] = {}
    for p in dashboard.get("points", []):
        a = area_of(p.get("point_name", ""), p.get("tide_port"), p.get("area"), area_names)
        if not a:
            continue
        n_by_area[a] = n_by_area.get(a, 0) + 1
        pid = daily_archive.point_id_of(p)
        if not pid:
            continue
        pid = {"kisakihama": "kizakihama", "takanabe": "kakuchi"}.get(pid, pid)  # spot_history.canonical_id と同じ
        for d in targets:
            slots = [{**s, "run_base_utc": run} for s in p.get("slots", [])
                     if s.get("timestamp_jst", "")[:10] == d.isoformat() and s.get("composite") is not None]
            s = daily_archive.summarize_day(slots, [], d) if slots else None
            if not s:
                continue
            pd = point_day_from_summary(pid, p.get("point_name", pid), a, s, scoring)
            pd.base = base.get(pid)
            per_day[d].append(pd)
    evals = {d: evaluate_day(lst, n_by_area) for d, lst in per_day.items()}
    grouped = {d: {} for d in targets}
    for d, lst in per_day.items():
        for pd in lst:
            grouped[d].setdefault(pd.area, []).append(pd)
    return evals, grouped


def judge(dashboard: dict, spot_history: Optional[dict], state: dict, *, today: Optional[date] = None,
          area_path: Optional[Path] = None) -> tuple[Decision, date]:
    """today（JST）を基準に何日後かを数える。夜の予報回（21時 JST 基準）は翌朝4時の判定で読むので、
    予報回の日付ではなく判定した日から数える（「2日後」が実は翌日、にならないように）。"""
    names, codes, _ = load_areas(area_path)
    rd = max(run_date_of(dashboard), today) if today else run_date_of(dashboard)
    lead_days = [rd + timedelta(days=n) for n in LEADS]
    upd_days = [rd + timedelta(days=n) for n in range(1, min(LEADS))]
    evals, _ = dashboard_days(dashboard, spot_history, names, lead_days + upd_days)
    days = {d: evals[d] for d in lead_days}
    upd = {d: evals[d] for d in upd_days}
    return decide(days, rd, state or {"alerts": []}, codes, update_days=upd), rd


def hourly_for(dashboard: dict, point_name: str, d: date) -> list[dict]:
    """主役の地点のその日の日中（リールのグラフ用）。時刻・波高・周期・サイズ・点。"""
    p = next((x for x in dashboard.get("points", []) if x.get("point_name") == point_name), None)
    if not p:
        return []
    out = []
    for s in p.get("slots", []):
        if s.get("timestamp_jst", "")[:10] != d.isoformat() or not s.get("is_daylight"):
            continue
        sm = surf_m(s.get("htsgw_m"), s.get("perpw_s"))
        out.append({"t": s["timestamp_jst"][11:16], "h": s.get("htsgw_m"), "per": round(s.get("perpw_s") or 0, 1),
                    "surf": round(sm, 2), "score": daily_archive.score_of(s.get("composite")),
                    "swell": s.get("swell_dir_label") or daily_archive.dir16(s.get("dirpw_deg")),
                    "wind": s.get("wind_label")})
    return out


# ---------------------------------------------------------------- 過去の検証: archive/daily の by_lead から
def archive_point_days(docs: dict[str, dict], d: date, lead: int, area_names: dict[str, str]) -> tuple[list[PointDay], dict[str, int]]:
    """archive/daily/<d>.json の by_lead[lead] を PointDay に。ふだんは d−lead 日の前日までの30日（spot_history と同じ）。"""
    doc = docs.get(d.isoformat())
    if not doc:
        return [], {}
    issue = d - timedelta(days=lead)
    out, n = [], {}
    for pid, pt in doc["points"].items():
        name = pt.get("point_name") or pid
        a = area_names.get(name) or ("宮崎" if not pt.get("area") or pt.get("area") == "宮崎" else None)
        if not a:
            continue
        n[a] = n.get(a, 0) + 1
        x = (pt.get("by_lead") or {}).get(str(lead))
        if not x:
            continue
        pd = point_day_from_summary(pid, name, a, x, x.get("scoring_version"))
        pd.base = archive_baseline(docs, pid, issue)
        out.append(pd)
    return out, n


_BASE_CACHE: dict[tuple[int, str, date], Optional[float]] = {}


def archive_baseline(docs: dict[str, dict], pid: str, issue: date) -> Optional[float]:
    key = (id(docs), pid, issue)
    if key in _BASE_CACHE:
        return _BASE_CACHE[key]
    vals = []
    for i in range(1, 31):
        doc = docs.get((issue - timedelta(days=i)).isoformat())
        s = ((doc or {}).get("points", {}).get(pid) or {}).get("summary") if doc else None
        h = ((s or {}).get("swell") or {}).get("height_m")
        if h is not None:
            vals.append(h)
    v = statistics.median(vals) if len(vals) >= MIN_BASE_DAYS else None
    _BASE_CACHE[key] = v
    return v


def backtest(docs: dict[str, dict], start: date, end: date, area_path: Optional[Path] = None) -> list[dict]:
    """毎日1回（その日に出た最新の予報）判定したら、どの速報が出たか。docs は {YYYY-MM-DD: archive の1日}。"""
    names, codes, _ = load_areas(area_path)
    state: dict[str, Any] = {"alerts": []}
    out = []
    rd = start
    while rd <= end:
        days, upd = {}, {}
        for n in range(1, max(LEADS) + 1):
            d = rd + timedelta(days=n)
            pts, n_by = archive_point_days(docs, d, n, names)
            if pts:
                (days if n in LEADS else upd)[d] = evaluate_day(pts, n_by)
        dec = decide(days, rd, state, codes, update_days=upd)
        for al in ([dec.new] if dec.new else []) + dec.updates:
            state = record(state, al, "backtest", datetime.combine(rd, datetime.min.time(), JST))
            out.append(al)
        rd += timedelta(days=1)
    return out
