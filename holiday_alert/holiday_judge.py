"""連休の波予想: holidays.json の版ごとに、エリア別の「その日のおすすめ」を予報から選ぶ。

標準ライブラリだけで書く（publish 側の素の python3 からも読む）。地点×日の材料・サイズの区分・エリア分けは
うねり速報（swell_alert/swell_judge.py）の部品をそのまま使う（dashboard_days / surf_m / size_label / area_of）。

選び方
  day     その日の日中（daily_archive.summarize_day）の最高点がいちばん高い地点をエリアのおすすめにする。
          同じ点ならサイズが「モモ・コシ〜ハラ」（約1.1m）に近い方。エリアは最高点の順に並べる
  multi   day を日ごとに作り、エリアごとに「いちばん良い日」を決める。全体の良い日は、日ごとに
          上位 TOP_FOR_DAY エリアのおすすめの点の平均がいちばん高い日
  sunrise 日の出（地点ごとに計算）の 1 時間前〜2 時間後の予報の最高点。海から日が昇る地点
          （浜の向き beach_direction_deg と日の出の方位の差が SEA_SUN_DEG 以内）だけを候補にし、
          気象庁の天気予報（晴れ・くもり・雨）で初日の出が見えそうかを添える
  初心者向け  サイズが BEGINNER_MIN_M〜BEGINNER_MAX_M（スネ・ヒザ〜モモ・コシ）で、オンショアでなく、
          点が BEGINNER_MIN_SCORE 以上の地点のうち点がいちばん高いところを1つ（エリアのおすすめと別の地点）
"""
from __future__ import annotations

import importlib.util
import json
import math
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Optional

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
JST = timezone(timedelta(hours=9))


def _load(name: str, rel: str):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


J = _load("swell_judge", "swell_alert/swell_judge.py")
daily_archive = J.daily_archive

CONFIG = HERE / "holidays.json"
MIN_SHOW = 30            # これ未満の点のエリアは画面・キャプションに出さない（12/30 竹田さん: 26点・23点が並んでいたため 15→30）
TOP_FOR_DAY = 5          # multi: 日の良し悪しを比べるときに使う上位エリアの数
IDEAL_M = 1.1            # 同じ点のときに近い方を選ぶサイズ
BEGINNER_MIN_M = 0.3
BEGINNER_MAX_M = 0.9     # 表示 0.9m 未満（モモ・コシまで）
BEGINNER_MIN_SCORE = 30
SEA_SUN_DEG = 60         # 浜の向きと日の出の方位の差がこれ以内なら「海から昇る」
SUN_BEFORE_MIN = 60      # sunrise: 日の出の何分前から
SUN_AFTER_MIN = 120      # 何分後まで
ID_FMT = "{d:%Y%m%d}-a9{no}"  # wavehack-api の SWELL_ID（^\d{8}-a\d{2}(-u)?$）に合う形。うねり速報のエリアコード（02〜20）と重ならない


# ---------------------------------------------------------------- 予定表
def load_config(path: Optional[Path] = None) -> dict:
    return json.loads((path or CONFIG).read_text(encoding="utf-8"))


def edition_id(ed: dict) -> str:
    return ID_FMT.format(d=date.fromisoformat(ed["publish"]), no=int(ed["no"]))


def editions_for(cfg: dict, today: date, key: Optional[str] = None) -> list[dict]:
    """今日（JST）に出す版。key を渡すとその版だけ（日付は見ない。手で動かすとき）。"""
    eds = cfg.get("editions", [])
    if key:
        return [e for e in eds if e["key"] == key]
    return [e for e in eds if e.get("enabled", True) and date.fromisoformat(e["publish"]) == today]


def editions_covering(cfg: dict, days: Iterable[date]) -> list[dict]:
    """days のどれかを予想する enabled な版（木曜の週末リールとの重なりを見るとき）。"""
    want = {d.isoformat() for d in days}
    return [e for e in cfg.get("editions", []) if e.get("enabled", True) and want & set(e.get("days", []))]


def weekend_switch(cfg: dict, saturday: date) -> list[dict]:
    """木曜の週末リール（saturday の土日）を連休版に切り替える週なら、その連休版。空なら木曜リールを出す。"""
    return editions_covering(cfg, [saturday, saturday + timedelta(days=1)])


def deadline_of(ed: dict) -> datetime:
    if ed.get("deadline"):
        return datetime.fromisoformat(ed["deadline"]).replace(tzinfo=JST)
    d = date.fromisoformat(ed["publish"])
    return datetime(d.year, d.month, d.day, 22, tzinfo=JST)


def validate_config(cfg: dict) -> list[str]:
    """予定表の間違い（id の重なり・日付の順・style）を返す。"""
    errs, seen = [], set()
    for e in cfg.get("editions", []):
        k = e.get("key")
        if not (1 <= int(e.get("no", 0)) <= 9):
            errs.append(f"{k}: no は 1〜9")
        i = edition_id(e)
        if i in seen:
            errs.append(f"{k}: id {i} が重なる")
        seen.add(i)
        if e.get("style") not in ("day", "multi", "sunrise"):
            errs.append(f"{k}: style が不正")
        days = [date.fromisoformat(x) for x in e.get("days", [])]
        pub = date.fromisoformat(e["publish"])
        if not days or min(days) < pub or max(days) > pub + timedelta(days=6):
            errs.append(f"{k}: days は publish の日〜6日後（予報のある範囲）")
        if e.get("style") != "multi" and len(days) != 1:
            errs.append(f"{k}: day / sunrise は1日だけ")
    return errs


# ---------------------------------------------------------------- 日の出（NOAA の式。気差 -0.833°。誤差は1〜2分）
def sunrise(lat: float, lon: float, d: date) -> tuple[datetime, float]:
    """(日の出の時刻 JST, 日の出の方位 度・北から時計回り)"""
    jd = d.toordinal() + 1721424.5 + 0.5  # その日の 12:00 UTC のユリウス日
    n = round(jd - 2451545.0 + 0.0008)
    js = n - lon / 360.0
    m = (357.5291 + 0.98560028 * js) % 360
    mr = math.radians(m)
    c = 1.9148 * math.sin(mr) + 0.02 * math.sin(2 * mr) + 0.0003 * math.sin(3 * mr)
    lam = math.radians((m + c + 180 + 102.9372) % 360)
    jt = 2451545.0 + js + 0.0053 * math.sin(mr) - 0.0069 * math.sin(2 * lam)
    sd = math.sin(lam) * math.sin(math.radians(23.4397))
    cd = math.cos(math.asin(sd))
    ph = math.radians(lat)
    cw = (math.sin(math.radians(-0.833)) - math.sin(ph) * sd) / (math.cos(ph) * cd)
    w0 = math.degrees(math.acos(max(-1.0, min(1.0, cw))))
    jr = jt - w0 / 360.0
    t = datetime.fromtimestamp((jr - 2440587.5) * 86400, tz=timezone.utc).astimezone(JST)
    az = math.degrees(math.acos(max(-1.0, min(1.0, sd / math.cos(ph)))))
    return t, az


def angle_diff(a: float, b: float) -> float:
    return abs((a - b + 180) % 360 - 180)


# ---------------------------------------------------------------- 天気（気象庁の府県天気予報 forecast/<office>.json）
# 地点 → 一次細分区域（class10）。都道府県の既定と、同じ県で区域が分かれる地点の上書き（area.json の class20 で確かめた）
PREF_CLASS10 = {
    "茨城": "080010", "千葉": "120020", "神奈川": "140010", "静岡": "220010", "愛知": "230020", "三重": "240020",
    "和歌山": "300010", "徳島": "360020", "宮崎": "450010", "岩手": "030030", "宮城": "040010", "福島": "070020",
    "北海道": "016010", "福岡": "400010", "鹿児島": "460010", "秋田": "050010", "新潟": "150010", "石川": "170010",
    "福井": "180010", "京都": "260020", "鳥取": "310010", "島根": "320020", "東京(伊豆諸島)": "130020", "沖縄": "471010",
}
AREA_CLASS10 = {"千葉南": "120030", "伊豆・伊東": "220020"}
POINT_CLASS10 = {
    # 茨城 南部（鉾田・鹿嶋・神栖）
    "とっぷさんて下": "080020", "平井浜・右側": "080020", "波崎": "080020",
    # 千葉 南部（いすみ・御宿・勝浦）
    "太東": "120030", "夷隅": "120030", "大原": "120030", "御宿岩和田": "120030", "御宿中央〜浜": "120030", "部原": "120030",
    # 神奈川 西部（西湘）
    "大磯磯高前": "140020", "大磯": "140020", "大磯源二": "140020", "吉浜地引寄り": "140020", "湯河原吉浜": "140020",
    # 静岡 西部（御前崎・浜松・湖西）
    "御前崎・メロン": "220040", "御前崎・メイン": "220040", "御前崎・坂下": "220040", "豊浜": "220040",
    "中田島海岸（凧場）": "220040", "舞阪灯台前": "220040", "新居浜": "220040", "潮見坂": "220040",
    # 宮崎 北部平野部（日向・高鍋）
    "お倉ヶ浜": "450020", "金ヶ浜": "450020", "伊勢ヶ浜": "450020", "蚊口": "450020",
    # 北海道 胆振 / 福岡 北九州・遠賀 / 福井 嶺南 / 新潟 上越 / 鹿児島 種子島
    "浜厚真": "015010", "汐入川河口": "400020", "波津漁港": "400020", "鳥居ヶ浜": "180020", "難波江": "180020",
    "郷津": "150030", "イセキ（種子島）": "460030", "風本（種子島）": "460030", "浅川（種子島）": "460030",
    "鉄浜（種子島）": "460030", "ヨキノ（種子島）": "460030",
}
# class10 → 府県予報区（forecast/<office>.json）
OFFICE = {"016010": "016000", "015010": "015000", "460010": "460100", "460030": "460100", "471010": "471000"}


def class10_of(point_name: str, area: str, pref: Optional[str]) -> Optional[str]:
    return POINT_CLASS10.get(point_name) or AREA_CLASS10.get(area) or PREF_CLASS10.get(pref or "")


def office_of(class10: str) -> str:
    return OFFICE.get(class10) or class10[:2] + "0000"


def weather_class(code: Optional[str]) -> tuple[int, str]:
    """天気コードの朝のうちの天気 → (初日の出の見え方 2: 見えそう / 1: 雲の切れ間から / 0: 見えにくそう, 天気の言葉)。
    気象庁の天気コードは1桁目が最初の天気（1 晴れ・2 くもり・3 雨・4 雪）。2xx のうち「時々晴れ・一時晴れ」は切れ間あり。"""
    if not code or not str(code).isdigit():
        return -1, "不明"
    c = int(code)
    head = c // 100
    if head == 1:
        return 2, "晴れ"
    if head == 2:
        if c in (201, 223):
            return 1, "くもり時々晴れ"
        if c in (210, 211):
            return 1, "くもり後晴れ"
        return 0, "くもり"
    if head == 3:
        return 0, "雨"
    if head == 4:
        return 0, "雪"
    return -1, "不明"


SUN_WORDS = {2: "見えそう", 1: "雲の切れ間から", 0: "見えにくそう", -1: "天気は未取得"}


def parse_jma(doc: list, d: date) -> dict[str, dict]:
    """forecast/<office>.json から、その日の {class10: {code, text, pop}}。
    pop は 06〜12 時の降水確率（翌日分まで）。3日先までの詳しい予報に無ければ週間予報（県で1つ）を使う。"""
    out: dict[str, dict] = {}
    if not doc:
        return out
    first = doc[0].get("timeSeries", [])
    if first:
        ts = first[0]
        idx = [i for i, t in enumerate(ts.get("timeDefines", [])) if t[:10] == d.isoformat()]
        if idx:
            for a in ts.get("areas", []):
                codes, texts = a.get("weatherCodes", []), a.get("weathers", [])
                i = idx[0]
                if i < len(codes):
                    out[a["area"]["code"]] = {"code": codes[i], "text": (texts[i] if i < len(texts) else "").replace("　", " "),
                                              "pop": None, "report": doc[0].get("reportDatetime")}
        if len(first) > 1:
            ps = first[1]
            k = [i for i, t in enumerate(ps.get("timeDefines", [])) if t[:13] == f"{d.isoformat()}T06"]
            if k:
                for a in ps.get("areas", []):
                    c = a["area"]["code"]
                    if c in out and k[0] < len(a.get("pops", [])) and a["pops"][k[0]] != "":
                        out[c]["pop"] = int(a["pops"][k[0]])
    if not out and len(doc) > 1:
        ts = (doc[1].get("timeSeries") or [{}])[0]
        idx = [i for i, t in enumerate(ts.get("timeDefines", [])) if t[:10] == d.isoformat()]
        if idx:
            for a in ts.get("areas", []):
                codes = a.get("weatherCodes", [])
                if idx[0] < len(codes) and codes[idx[0]]:
                    pops = a.get("pops") or []
                    x = {"code": codes[idx[0]], "text": "", "report": doc[1].get("reportDatetime"), "weekly": True,
                         "pop": int(pops[idx[0]]) if idx[0] < len(pops) and str(pops[idx[0]]).isdigit() else None}
                    out[a["area"]["code"]] = x
                    out.setdefault("*", x)
    return out


def weather_for(weather: dict[str, dict], class10: Optional[str]) -> dict:
    """weather は {office: parse_jma の結果}。見つからなければ cls -1。"""
    if class10:
        w = weather.get(office_of(class10)) or {}
        x = w.get(class10) or w.get("*")
        if x:
            cls, label = weather_class(x.get("code"))
            return {"code": x.get("code"), "label": label, "cls": cls, "sun": SUN_WORDS[cls], "pop": x.get("pop"),
                    "text": x.get("text") or label, "report": x.get("report")}
    return {"code": None, "label": "不明", "cls": -1, "sun": SUN_WORDS[-1], "pop": None, "text": "", "report": None}


# ---------------------------------------------------------------- エリアのおすすめ
def pick_view(p, d: date) -> dict:
    v = p.view()
    v.update(area=p.area, day=d.isoformat(), hl=(p.best or 0) >= 55)
    return v


def area_picks(grouped: dict[str, list], areas: Iterable[str], d: date) -> list[dict]:
    """{エリア: [PointDay]} → エリアのおすすめ（点の高い順）。"""
    out = []
    for a in areas:
        pts = [p for p in grouped.get(a, []) if p.best is not None]
        if not pts:
            continue
        top = max(pts, key=lambda p: (p.best, -abs(p.surf - IDEAL_M), p.name))
        out.append(pick_view(top, d))
    return sorted(out, key=lambda x: (-(x["best"] or 0), x["area"]))


def beginner_pick(grouped: dict[str, list], areas: Iterable[str], d: date, exclude: Iterable[str] = ()) -> Optional[dict]:
    ex = set(exclude)
    cands = [p for a in areas for p in grouped.get(a, [])
             if p.best is not None and p.name not in ex and BEGINNER_MIN_M <= p.surf
             and J.size_class(p.surf) <= 1 and J._cm(p.surf) < BEGINNER_MAX_M * 100
             and p.wind != "オンショア" and p.best >= BEGINNER_MIN_SCORE]
    if not cands:
        return None
    return pick_view(max(cands, key=lambda p: (p.best, -abs(p.surf - 0.7), p.name)), d)


def day_strength(picks: list[dict]) -> float:
    top = [p["best"] or 0 for p in picks[:TOP_FOR_DAY]]
    return round(sum(top) / len(top), 1) if top else 0.0


# ---------------------------------------------------------------- 日の出の時間帯
def sunrise_rows(dashboard: dict, areas: Iterable[str], d: date, weather: dict[str, dict],
                 area_names: dict[str, str]) -> list[dict]:
    """地点ごとの日の出の時間帯の予報（海から昇る地点だけ）。"""
    want = set(areas)
    rows = []
    for p in dashboard.get("points", []):
        a = J.area_of(p.get("point_name", ""), p.get("tide_port"), p.get("area"), area_names)
        if a not in want or p.get("point_lat") is None or p.get("beach_direction_deg") is None:
            continue
        t, az = sunrise(p["point_lat"], p["point_lon"], d)
        if angle_diff(float(p["beach_direction_deg"]), az) > SEA_SUN_DEG:
            continue
        lo, hi = t - timedelta(minutes=SUN_BEFORE_MIN), t + timedelta(minutes=SUN_AFTER_MIN)
        slots = []
        for s in p.get("slots", []):
            if s.get("composite") is None:
                continue
            ts = datetime.fromisoformat(s["timestamp_jst"])
            if lo <= ts <= hi:
                slots.append((s, ts))
        if not slots:
            continue
        s, ts = max(slots, key=lambda x: (x[0]["composite"], -abs((x[1] - t).total_seconds())))
        sm = J.surf_m(s.get("htsgw_m"), s.get("perpw_s"))
        w = weather_for(weather, class10_of(p["point_name"], a, p.get("area")))
        best = daily_archive.score_of(s["composite"])
        rows.append({"name": p["point_name"], "area": a, "day": d.isoformat(), "sunrise": f"{t.hour}:{t.minute:02d}",
                     "sun_az": round(az), "facing": p["beach_direction_deg"], "best": best, "hl": (best or 0) >= 55,
                     "best_time": ts.strftime("%H:%M"), "h": s.get("htsgw_m"), "per": s.get("perpw_s"), "surf": round(sm, 2),
                     "size": J.size_label(sm), "size_text": J.size_text(sm), "swell_dir": s.get("swell_dir_label"),
                     "wind": s.get("wind_label"), "weather": w, "lat": p["point_lat"], "lon": p["point_lon"]})
    return rows


def sunrise_area_picks(rows: list[dict]) -> list[dict]:
    """エリアごとに1地点（点＋天気）。並びは 点 + 天気（見えそう +10 / 切れ間 +5）。"""
    by: dict[str, dict] = {}
    for r in rows:
        k = (r["best"] or 0) + max(r["weather"]["cls"], 0) * 5
        cur = by.get(r["area"])
        if not cur or k > cur["_k"] or (k == cur["_k"] and r["sunrise"] < cur["sunrise"]):
            by[r["area"]] = {**r, "_k": k}
    out = sorted(by.values(), key=lambda r: (-r["_k"], r["sunrise"], r["area"]))
    for r in out:
        r.pop("_k")
    return out


# ---------------------------------------------------------------- 版ごとの判定
def judge(ed: dict, dashboard: dict, *, weather: Optional[dict[str, dict]] = None, areas: Optional[list[str]] = None,
          area_path: Optional[Path] = None, cfg: Optional[dict] = None) -> dict:
    """版（holidays.json の1件）→ 動画・キャプション・カードの材料（alert）。"""
    cfg = cfg or load_config()
    areas = areas or cfg["areas"]
    names, codes, _ = J.load_areas(area_path)
    days = [date.fromisoformat(x) for x in ed["days"]]
    rd = J.run_date_of(dashboard)
    al = {"id": edition_id(ed), "key": ed["key"], "style": ed["style"], "title": ed["title"], "lead": ed["lead"],
          "tags": ed.get("tags", []), "publish": ed["publish"], "days": ed["days"], "run_date": rd.isoformat(),
          "run_base_utc": dashboard.get("run_base_utc"), "deadline": deadline_of(ed).isoformat()}
    if ed["style"] == "sunrise":
        d = days[0]
        rows = sunrise_rows(dashboard, areas, d, weather or {}, names)
        picks = [r for r in sunrise_area_picks(rows) if (r["best"] or 0) >= MIN_SHOW]
        al.update(picks={d.isoformat(): picks}, top=picks[0] if picks else None,
                  sun_counts={str(k): sum(1 for r in picks if r["weather"]["cls"] == k) for k in (2, 1, 0, -1)},
                  weather_source="気象庁 府県天気予報", beginner=None)
        return al
    _, grouped = J.dashboard_days(dashboard, None, names, days)
    raw = {d.isoformat(): area_picks(grouped[d], areas, d) for d in days}
    picks = {k: [p for p in v if (p["best"] or 0) >= MIN_SHOW] for k, v in raw.items()}
    strength = {k: day_strength(v) for k, v in picks.items()}
    best_day = max(strength, key=lambda k: (strength[k], -date.fromisoformat(k).toordinal())) if strength else None
    top = (picks.get(best_day) or [None])[0] if best_day else None
    bd = date.fromisoformat(best_day) if best_day else days[0]
    excl = [p["name"] for p in picks.get(best_day, [])]  # 一覧に出る地点とは別の地点を初心者向けにする
    al.update(picks=picks, strength=strength, best_day=best_day, top=top,
              beginner=beginner_pick(grouped[bd], areas, bd, exclude=excl))
    if ed["style"] == "multi":
        # エリアごとのいちばん良い日（3日の表）
        table = {}
        for k, lst in raw.items():  # 表は点の低い日も出す（どの日が良いかを比べるため）
            for p in lst:
                table.setdefault(p["area"], {})[k] = p
        rows = []
        for a, by_day in table.items():
            bk = max(by_day, key=lambda k: (by_day[k]["best"] or 0, -date.fromisoformat(k).toordinal()))
            rows.append({"area": a, "best_day": bk, "best": by_day[bk]["best"], "cells": by_day})
        al["table"] = sorted(rows, key=lambda r: (-(r["best"] or 0), r["area"]))
    return al


def hourly_for(dashboard: dict, point_name: str, d: date) -> list[dict]:
    return J.hourly_for(dashboard, point_name, d)


# ---------------------------------------------------------------- 状態（R2 holiday-reels/state.json）
def record(state: dict, al: dict, status: str, now: Optional[datetime] = None) -> dict:
    out = json.loads(json.dumps(state or {"editions": {}}))
    out.setdefault("editions", {})[al["id"]] = {
        "key": al["key"], "publish": al["publish"], "status": status,
        "created_at": (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")}
    return out


def already(state: dict, al_id: str) -> bool:
    return al_id in (state or {}).get("editions", {})
