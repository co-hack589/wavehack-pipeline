"""ニュース「今週の波の振り返り」— R2 の日ごとの要約アーカイブ（archive/daily/）から、1週間（月〜日）の
集計と記事 JSON を作る。

材料: daily_archive.py が毎回の予報で更新している archive/daily/YYYY/MM/DD.json の points[*].summary
      （その日の各時刻を、いちばん直前の予報で数えた日中の要約）。git 履歴は読まない。
文章: LLM を使わず、集計の数字をテンプレートに入れて作る（数字はすべて集計から。Claude API の費用なし）。
      check_numbers() で、本文の数字が集計に無いものを含んでいないかを機械で確かめる。
記事: wavehack-api の POST /news/articles にそのまま送れる形（docs: wavehack-api src/lib/news.ts の NewsArticleInput）。
      画像は付けない。API が写真ライブラリから選ぶ（kind=weekly）。Codex のイラストは運営者の Mac で後から差し替える。

方針（news_plan.md 2-7）
- 55点以上を「好条件」（design_regulation 5-B）。日中だけを数える
- 予報であり実測ではないこと、近い地点は同じ格子で同じ点数になることは固定文で必ず入れる
- 予報モデルの提供元の名前は記事に書かない

外部ライブラリ不要（GitHub Actions の素の python3 で動く。3.9 以上）。
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Optional

JST = timezone(timedelta(hours=9))
GOOD = 55
WEEKDAY = "月火水木金土日"
PREFIX = "archive/daily"
INDEX_KEY = f"{PREFIX}/index.json"
SCHEMA_VERSION = 1

# アーカイブの地点 ID → サイトのスポットページの ID（別名）。ここに無く、サイトに無い ID はリンクにしない（front が判定）
SPOT_ALIASES = {"kisakihama": "kizakihama", "takanabe": "kakuchi"}

# エリアの比較で「1地点の結果で大きく動く」とみなす地点数
SMALL_AREA = 2


def day_key(d: date) -> str:
    return f"{PREFIX}/{d.year:04d}/{d.month:02d}/{d.day:02d}.json"


def week_bounds(start: date) -> tuple[date, date]:
    if start.weekday() != 0:
        raise ValueError(f"週の始まりは月曜にしてください（{start} は{WEEKDAY[start.weekday()]}曜）")
    return start, start + timedelta(days=6)


def last_full_week(today: date) -> date:
    """today（日本時間）から見た「直前の月〜日」の月曜。月曜の朝に実行すると前の週になる。"""
    this_monday = today - timedelta(days=today.weekday())
    return this_monday - timedelta(days=7)


def md(d: date) -> str:
    return f"{d.month}/{d.day}"


def dlabel(d: date) -> str:
    return f"{d.day}日（{WEEKDAY[d.weekday()]}）"


def r1(v: Optional[float]) -> Optional[float]:
    return None if v is None else round(float(v), 1)


# ============================================================
# 読み込み
# ============================================================
class MissingData(RuntimeError):
    pass


def load_week(get_json: Callable[[str], Optional[dict]], start: date, *, allow_partial: bool = False) -> dict:
    """1週間ぶんの日の文書を読む。get_json(key) は無ければ None。

    - index.json に無い日・ファイルが無い日は missing に入れる（1日でも欠けたら、allow_partial でなければ止める）
    - 確定していない日（final=false）も、allow_partial でなければ止める（月曜の朝の実行では日曜は確定済み）
    """
    start, end = week_bounds(start)
    index = get_json(INDEX_KEY) or {"dates": {}}
    docs: dict[str, dict] = {}
    missing: list[str] = []
    partial: list[str] = []
    for i in range(7):
        d = start + timedelta(days=i)
        ds = d.isoformat()
        doc = get_json(day_key(d))
        if doc is None or not doc.get("points"):
            missing.append(ds)
            continue
        if not doc.get("final"):
            partial.append(ds)
        docs[ds] = doc
    if (missing or partial) and not allow_partial:
        raise MissingData(f"アーカイブが足りません: 無い日={missing} 未確定の日={partial}"
                          f"（index にある日: {sorted(k for k in index.get('dates', {}) if start.isoformat() <= k <= end.isoformat())}）")
    if not docs:
        raise MissingData("対象の週の日ごとの要約が1日もありません")
    return {"start": start, "end": end, "docs": docs, "missing": missing, "partial": partial}


# ============================================================
# 集計
# ============================================================
def aggregate(week: dict) -> dict:
    start: date = week["start"]
    end: date = week["end"]
    days = [start + timedelta(days=i) for i in range(7)]
    docs: dict[str, dict] = week["docs"]

    # point_id -> 名前・エリアと日ごとの要約
    points: dict[str, dict] = {}
    scoring_versions: set[str] = set()
    runs: set[str] = set()
    lead_days: list[int] = []
    for ds, doc in docs.items():
        for r in doc.get("runs", []):
            runs.add(r["run_base_utc"])
            if r.get("scoring_version") is not None:
                scoring_versions.add(str(r["scoring_version"]))
        for pid, p in doc["points"].items():
            s = p.get("summary")
            pt = points.setdefault(pid, {"point_id": pid, "point_name": p.get("point_name") or pid,
                                         "area": p.get("area") or "", "daily": {}})
            if s is None:
                continue
            if s.get("lead_days") is not None:
                lead_days.append(s["lead_days"])
            ab = s.get("at_best") or {}
            pt["daily"][ds] = {
                "best_score": s.get("best_score"),
                "best_time": s.get("best_time"),
                "good_hours": round(float(s.get("good_hours") or 0), 1),
                "wave_m": r1(ab.get("htsgw_m")),
                "period_s": r1(ab.get("perpw_s")),
                "swell_dir": ab.get("swell_dir_label"),
                "wind_ms": r1(ab.get("wind_ms")),
                "wind_label": ab.get("wind_label"),
            }

    rows = []
    for pt in points.values():
        daily = pt["daily"]
        best_ds = None
        for ds in sorted(daily):
            v = daily[ds]
            if v["best_score"] is None:
                continue
            if best_ds is None or v["best_score"] > daily[best_ds]["best_score"]:
                best_ds = ds
        best = daily.get(best_ds) if best_ds else None
        rows.append({
            "point_id": pt["point_id"],
            "spot_id": SPOT_ALIASES.get(pt["point_id"], pt["point_id"]),
            "point_name": pt["point_name"],
            "area": pt["area"],
            "week_best_score": best["best_score"] if best else None,
            "week_best_date": best_ds,
            "week_best_time": best["best_time"] if best else None,
            "week_best": best,
            "good_hours": round(sum(v["good_hours"] for v in daily.values()), 1),
            "good_days": sum(1 for v in daily.values() if (v["best_score"] or 0) >= GOOD),
            "daily": daily,
        })
    rows.sort(key=lambda r: (-(r["week_best_score"] or -1), -r["good_hours"], r["point_id"]))

    national = []
    for d in days:
        ds = d.isoformat()
        vals = [(r, r["daily"][ds]) for r in rows if ds in r["daily"] and r["daily"][ds]["best_score"] is not None]
        top = None
        for r, v in vals:  # 同点は55点以上の時間が長い方、さらに地点 ID 順（毎回同じ結果）
            if top is None or (v["best_score"], v["good_hours"]) > (top[1]["best_score"], top[1]["good_hours"]):
                top = (r, v)
        area_good: dict[str, list[int]] = {}
        for r, v in vals:
            a = area_good.setdefault(r["area"], [0, 0])
            a[1] += 1
            if v["best_score"] >= GOOD:
                a[0] += 1
        national.append({
            "date": ds, "weekday": WEEKDAY[d.weekday()],
            "available": ds in docs, "final": ds in docs and ds not in week["partial"],
            "points_with_data": len(vals),
            "points_good": sum(1 for _, v in vals if v["best_score"] >= GOOD),
            "top": None if top is None else {
                "point_id": top[0]["point_id"], "spot_id": top[0]["spot_id"],
                "point_name": top[0]["point_name"], "area": top[0]["area"], **top[1]},
            "areas": {a: {"good": g, "points": n} for a, (g, n) in sorted(area_good.items())},
        })

    areas: dict[str, dict] = {}
    for r in rows:
        a = areas.setdefault(r["area"], {"area": r["area"], "points": 0, "good_hours": 0.0,
                                         "best_score": None, "best_point": None, "best_point_id": None,
                                         "best_spot_id": None, "best_date": None, "best_time": None,
                                         "_good_days": set()})
        a["points"] += 1
        a["good_hours"] = round(a["good_hours"] + r["good_hours"], 1)
        for ds, v in r["daily"].items():
            if (v["best_score"] or 0) >= GOOD:
                a["_good_days"].add(ds)
        if r["week_best_score"] is not None and (a["best_score"] is None or r["week_best_score"] > a["best_score"]):
            a.update(best_score=r["week_best_score"], best_point=r["point_name"], best_point_id=r["point_id"],
                     best_spot_id=r["spot_id"], best_date=r["week_best_date"], best_time=r["week_best_time"])
    area_rows = []
    for a in areas.values():
        a["good_days"] = len(a.pop("_good_days"))
        a["good_hours_per_point"] = round(a["good_hours"] / a["points"], 1) if a["points"] else 0.0
        area_rows.append(a)
    area_rows.sort(key=lambda a: (-a["good_hours_per_point"], -(a["best_score"] or 0), a["area"]))

    lead_days.sort()
    return {
        "schema_version": SCHEMA_VERSION,
        "period": {"start": start.isoformat(), "end": end.isoformat()},
        "method": {
            "source": "R2 archive/daily（毎回の予報から、各時刻をいちばん直前の予報で数えた日中の要約）",
            "value": "予報（実測ではない）",
            "daylight_only": True,
            "good_threshold": GOOD,
            "score": "round(composite*100)",
            "runs_used": len(runs),
            "scoring_versions": sorted(scoring_versions),
            "lead_days_max": lead_days[-1] if lead_days else None,
            "missing_days": list(week["missing"]),
            "partial_days": list(week["partial"]),
        },
        "total_points": len(rows),
        "national_daily": national,
        "areas": area_rows,
        "points": rows,
    }


# ============================================================
# 記事
# ============================================================
def spot_link(name: str, spot_id: Optional[str]) -> str:
    """本文のスポットへのリンク。front がサイトに無い ID ならただの文字にする"""
    return f"[{name}](/spots/{spot_id})" if spot_id else name


def week_max_occasions(rows: list[dict]) -> tuple[Optional[int], list[dict]]:
    """週の最高点と、その点が出た「日時ごと」の一覧（同じ日時の地点はまとめる）。
    別の日・別の時刻に同じ点が出ていれば、それも全部数える。"""
    best = None
    for r in rows:
        for v in r["daily"].values():
            if v["best_score"] is not None and (best is None or v["best_score"] > best):
                best = v["best_score"]
    if best is None:
        return None, []
    occ: dict[tuple[str, str], dict] = {}
    for r in rows:
        for ds, v in r["daily"].items():
            if v["best_score"] == best:
                o = occ.setdefault((ds, v["best_time"] or ""), {"date": ds, "time": v["best_time"], "rows": [], "v": v})
                o["rows"].append(r)
    out = sorted(occ.values(), key=lambda o: (o["date"], o["time"] or ""))
    for o in out:
        o["rows"].sort(key=lambda r: r["point_id"])
    return best, out


def _cond(v: dict, n: Callable[[Any], str]) -> str:
    parts = []
    if v.get("wave_m") is not None:
        parts.append(f"波の高さ{n(v['wave_m'])}m")
    if v.get("period_s") is not None:
        parts.append(f"周期{n(v['period_s'])}秒")
    wind = v.get("wind_label") or ""
    if v.get("wind_ms") is not None:
        wind = f"{wind}{n(v['wind_ms'])}m/s" if wind else f"風{n(v['wind_ms'])}m/s"
    if wind:
        parts.append(f"風は{wind}")
    return "・".join(parts)


def _date_of(ds: str) -> date:
    return date.fromisoformat(ds)


def _names_list(items: list[tuple[str, int]], limit: int, n: Callable[[Any], str]) -> str:
    """「茨城（7地点）・神奈川（21地点）」のような並び。地点数の多い順、多すぎれば「など」"""
    items = sorted(items, key=lambda x: (-x[1], x[0]))
    shown = "・".join(f"{a}（{n(c)}地点）" for a, c in items[:limit])
    return shown + ("など" if len(items) > limit else "")


def build_article(recap: dict, *, published_at: Optional[str] = None) -> dict:
    """記事 JSON。本文の数字はすべて n() を通して入れ、number_trace に残す（check_numbers が照合する）"""
    start = _date_of(recap["period"]["start"])
    end = _date_of(recap["period"]["end"])
    nd = recap["national_daily"]
    rows = recap["points"]
    total = recap["total_points"]
    avail = [d for d in nd if d["available"] and d["points_with_data"]]
    if not avail:
        raise MissingData("記事にできる日がありません")

    used: list[str] = []

    def n(v: Any) -> str:
        s_ = f"{v:g}" if isinstance(v, float) else str(v)
        used.append(s_)
        return s_

    def hour(t: Optional[str]) -> str:
        return n(int((t or "00:00")[:2]))

    widest = max(avail, key=lambda d: (d["points_good"], d["date"]))
    narrowest = min(avail, key=lambda d: (d["points_good"], d["date"]))
    best_score, occasions = week_max_occasions(rows)
    spots: list[str] = []

    def use(r: dict) -> str:
        if r["spot_id"] not in spots:
            spots.append(r["spot_id"])
        return spot_link(r["point_name"], r["spot_id"])

    def use_top(t: dict) -> str:
        return use({"spot_id": t["spot_id"], "point_name": t["point_name"]})

    def occ_text(o: dict, link: bool) -> str:
        od = _date_of(o["date"])
        names = "と".join((use(r) if link else r["point_name"]) for r in o["rows"][:3]) + ("など" if len(o["rows"]) > 3 else "")
        areas = "・".join(dict.fromkeys(r["area"] for r in o["rows"]))
        return f"{dlabel(od)}{hour(o['time'])}時の{areas}・{names}"

    wd = _date_of(widest["date"])
    period = f"{md(start)}〜{md(end)}"
    # 月曜に前の週（月〜日）をふり返るので「先週」
    title = f"先週の波の振り返り（{period}）：好条件の地点が最も多かったのは{dlabel(wd)}"
    if best_score is not None:
        areas = list(dict.fromkeys(r["area"] for o in occasions for r in o["rows"]))
        title += f"、週の最高は{n(best_score)}点（{'・'.join(areas[:3])}{'など' if len(areas) > 3 else ''}）"

    summary = (f"日中に{n(GOOD)}点以上が出た地点がいちばん多かったのは{dlabel(wd)}で、全国{n(total)}地点のうち"
               f"{n(widest['points_good'])}地点でした。")
    if best_score is not None:
        if len(occasions) == 1:
            summary += f"週の最高は{occ_text(occasions[0], False)}の{n(best_score)}点です。"
        else:
            summary += (f"週の最高の{n(best_score)}点は{n(len(occasions))}回あり、"
                        + "、".join(occ_text(o, False) for o in occasions[:2])
                        + ("などでした。" if len(occasions) > 2 else "でした。"))

    L: list[str] = []
    L.append(f"Wave Hack が全国{n(total)}地点で出している予報スコアで、{start.month}月{start.day}日（月）から"
             f"{end.month}月{end.day}日（日）までの1週間をふり返ります。数字はすべて、各時刻の直前に出た予報をもとにしたもので、"
             "実際に海で測った値ではありません。日の出から日の入りまでの時間だけを数えています。")
    if recap["method"]["partial_days"] or recap["method"]["missing_days"]:
        miss = [dlabel(_date_of(x)) for x in recap["method"]["missing_days"]]
        part = [dlabel(_date_of(x)) for x in recap["method"]["partial_days"]]
        note = []
        if miss:
            note.append(f"{'・'.join(miss)}は集計に入っていません")
        if part:
            note.append(f"{'・'.join(part)}は、集計した時点でまだ確定していない予報を含みます")
        L.append("。".join(note) + "。")

    # ---- 全国の1週間
    L += ["", "## 全国の1週間", "", "::figure[daily]", "",
          f"| 日 | {n(GOOD)}点以上が出た地点 | その日の最高 |", "|---|---|---|"]
    for d in nd:
        dd = _date_of(d["date"])
        if not d["available"] or not d["top"]:
            L.append(f"| {dlabel(dd)} | 集計なし | ― |")
            continue
        t = d["top"]
        L.append(f"| {dlabel(dd)} | {n(d['points_good'])} / {n(d['points_with_data'])} | "
                 f"{use_top(t)}（{t['area']}）{n(t['best_score'])}点 {hour(t['best_time'])}時 |")
    L += ["", f"{n(GOOD)}点は、Wave Hack の予報画面で青く強調する「好条件」の目安です。", ""]
    full_areas = [(a, v["points"]) for a, v in widest["areas"].items() if v["points"] >= 3 and v["good"] == v["points"]]
    line = f"- {dlabel(wd)}は{n(widest['points_good'])}地点で{n(GOOD)}点以上が出て、この週でいちばん多くの地点で条件がそろいました"
    if full_areas:
        line += "。" + _names_list(full_areas, 4, n) + f"は全地点が{n(GOOD)}点以上でした"
    L.append(line)
    if narrowest["date"] != widest["date"]:
        L.append(f"- いちばん少なかったのは{dlabel(_date_of(narrowest['date']))}で、{n(narrowest['points_good'])}地点にとどまりました")

    # ---- 週の最高（同じ点が別の日・時刻にも出ていれば全部書く）
    if best_score is not None:
        L += ["", f"## 週の最高は{n(best_score)}点", ""]
        if len(occasions) == 1:
            o = occasions[0]
            txt = f"週でいちばん高かったのは、{occ_text(o, True)}の{n(best_score)}点です。"
            cond = _cond(o["v"], n)
            if cond:
                txt += f"予報は{cond}。"
            area = o["rows"][0]["area"]
            same_area_days = sorted({ds for r in rows if r["area"] == area
                                     for ds, v in r["daily"].items() if (v["best_score"] or 0) >= GOOD})
            others = [x for x in same_area_days if x != o["date"]]
            if others:
                txt += f"{area}ではこの日のほか、" + "・".join(f"{_date_of(x).day}日" for x in others) + f"にも{n(GOOD)}点以上が出ています。"
            L.append(txt)
        else:
            L.append(f"週でいちばん高い{n(best_score)}点は、{n(len(occasions))}回ありました。")
            L.append("")
            for o in occasions[:5]:
                cond = _cond(o["v"], n)
                L.append(f"- {occ_text(o, True)}" + (f"（{cond}）" if cond else ""))
            if len(occasions) > 5:
                L.append(f"- ほか{n(len(occasions) - 5)}回")

    # ---- 週末
    weekend = [d for d in nd if _date_of(d["date"]).weekday() >= 5 and d["available"] and d["top"]]
    if weekend:
        L += ["", "## 週末はどうだったか", ""]
        for d in weekend:
            dd = _date_of(d["date"])
            full = [(a, v["points"]) for a, v in d["areas"].items() if v["points"] >= 2 and v["good"] == v["points"]]
            t = d["top"]
            txt = (f"{dlabel(dd)}は{n(d['points_good'])}地点で{n(GOOD)}点以上。いちばん高かったのは"
                   f"{t['area']}の{use_top(t)}で、{hour(t['best_time'])}時の{n(t['best_score'])}点（{_cond(t, n)}）。")
            if full:
                txt += _names_list(full, 5, n) + f"は全地点が{n(GOOD)}点以上でした。"
            L.append(txt)
            # その日のエリアごとの最高（上位3エリア、トップと別のエリア）
            by_area: dict[str, tuple[dict, dict]] = {}
            for r in rows:
                v = r["daily"].get(d["date"])
                if not v or v["best_score"] is None or r["area"] == t["area"]:
                    continue
                cur = by_area.get(r["area"])
                if cur is None or v["best_score"] > cur[1]["best_score"]:
                    by_area[r["area"]] = (r, v)
            tops = sorted(by_area.values(), key=lambda x: (-x[1]["best_score"], x[0]["point_id"]))
            tops = [x for x in tops if x[1]["best_score"] >= GOOD][:3]
            if tops:
                L.append("")
                for r, v in tops:
                    L.append(f"- {r['area']}: {use(r)}が{hour(v['best_time'])}時に{n(v['best_score'])}点（{_cond(v, n)}）")
            L.append("")
        if L[-1] == "":
            L.pop()

    # ---- エリア別
    ar = recap["areas"]
    top5 = [a for a in ar if a["good_hours"] > 0][:5]
    if top5:
        L += ["", "## エリア別", "", "::figure[areas]", ""]
        parts = []
        for a in top5:
            if a["points"] == 1:
                parts.append(f"{a['area']}（{a['best_point']}{n(1)}地点で{n(a['good_hours_per_point'])}時間）")
            else:
                parts.append(f"{a['area']}（{n(a['points'])}地点の平均{n(a['good_hours_per_point'])}時間）")
        L.append(f"1地点あたりの「{n(GOOD)}点以上の時間」が長かったのは、" + "、".join(parts) +
                 "の順でした。地点数が少ないエリアは1地点の結果で大きく動くので、順位は目安として見てください。")
        never = [a for a in ar if a["best_score"] is not None and a["best_score"] < GOOD]
        if never:
            never.sort(key=lambda a: (-a["points"], -(a["best_score"] or 0), a["area"]))
            n0 = max(never, key=lambda a: (a["best_score"] or 0, -len(a["area"])))
            names = "・".join(a["area"] for a in never[:6]) + ("など" if len(never) > 6 else "")
            L += ["", names +
                  f"は、この週は一度も{n(GOOD)}点に届きませんでした（いちばん高かったのは{n0['area']}・"
                  f"{spot_link(n0['best_point'], SPOT_ALIASES.get(n0['best_point_id'], n0['best_point_id']))}の{n(n0['best_score'])}点）。"]
            if n0["best_spot_id"] and n0["best_spot_id"] not in spots:
                spots.append(n0["best_spot_id"])

    L += ["", "今週の予報は各スポットページで見られます。"]
    body_md = "\n".join(L).strip() + "\n"

    sv = ", ".join(recap["method"]["scoring_versions"]) or "―"
    figures = {
        "daily": {
            "type": "bars",
            "title": "日別の好条件地点数",
            "subtitle": f"{md(start)}〜{md(end)}｜日中に{n(GOOD)}点以上が出た地点",
            "max": total,
            "unit": "地点",
            "items": [{"label": f"{_date_of(d['date']).day}日", "sub": d["weekday"],
                       "value": d["points_good"] if d["available"] else None,
                       "highlight": d["date"] == widest["date"]} for d in nd],
            "caption": f"全国{n(total)}地点。予報スコアの集計であり、実測値ではありません。",
            "alt": f"日別の{n(GOOD)}点以上の地点数: " + "、".join(
                f"{_date_of(d['date']).day}日 {n(d['points_good']) if d['available'] else '集計なし'}" for d in nd),
        },
    }
    if top5:
        figures["areas"] = {
            "type": "hbars",
            "title": "好条件の時間",
            "subtitle": f"1地点あたりの「{n(GOOD)}点以上の時間」｜上位{n(len(top5))}エリア",
            "unit": "時間",
            "max": max(a["good_hours_per_point"] for a in top5),
            "items": [{"label": a["area"], "sub": f"{n(a['points'])}地点", "value": a["good_hours_per_point"],
                       "highlight": False} for a in top5],
            "caption": "地点数の少ないエリアは、1地点の結果で大きく変わります。",
            "alt": "1地点あたりの好条件の時間: " + "、".join(f"{a['area']} {n(a['good_hours_per_point'])}時間" for a in top5),
        }
    for d in nd:
        if d["available"]:
            n(d["points_good"])  # 図の値

    now = published_at or datetime.now(JST).isoformat(timespec="seconds")
    return {
        "schema_version": 1,
        "slug": f"weekly-{start.isoformat()}",
        "kind": "weekly",
        "section": "weekly",
        "category": "波の振り返り",
        "title": title,
        "summary": summary,
        "body_md": body_md,
        "figures": figures,
        "sources": [{
            "publisher": "Wave Hack",
            "title": f"予報スコアの集計 {start.isoformat()}〜{end.isoformat()}（scoring_version {sv}）",
            "url": None,
            "published_at": None,
            "link": "none",
        }],
        "data_note": [
            f"スコアは Wave Hack のスコア（scoring_version {sv}）。波の高さ・周期・うねりの向き・風・潮から計算します",
            "数字は各時刻の直前に出た予報で、実際に海で測った値ではありません。日中の時間だけを数えています",
            "近い地点は同じ予報の格子（計算の区画）を使うため、同じ点数になることがあります",
            "実際の波は、地形や砂のつき方、予報の外れで変わります",
        ],
        "spots": spots,
        "area": None,
        "image": None,
        "image_hint": {"kind": "weekly", "area": None, "generate": True},
        "published_at": now,
        "author": "Wave Hack 編集部",
        "period": recap["period"],
        # 本文に入れた数字（API は受け取らない。check_numbers 用）
        "number_trace": used,
    }


# ============================================================
# 本文の数字の照合（LLM を使わない機械チェック）
# ============================================================
_NUM_RE = re.compile(r"\d+(?:\.\d+)?")
_LINK_RE = re.compile(r"\]\([^)]*\)")


def _collect_numbers(obj: Any, out: set[str]) -> None:
    if isinstance(obj, bool) or obj is None:
        return
    if isinstance(obj, (int, float)):
        out.add(f"{obj:g}")
        if isinstance(obj, float):
            out.add(f"{round(obj, 1):g}")
        return
    if isinstance(obj, str):
        for m in _NUM_RE.findall(obj):
            out.add(f"{float(m):g}")
        return
    if isinstance(obj, dict):
        for v in obj.values():
            _collect_numbers(v, out)
        return
    if isinstance(obj, (list, tuple)):
        for v in obj:
            _collect_numbers(v, out)


def _date_numbers(recap: dict) -> set[str]:
    start = _date_of(recap["period"]["start"])
    out: set[str] = set()
    for i in range(7):
        d = start + timedelta(days=i)
        out.update({str(d.day), str(d.month), str(d.year)})
    return out


def check_numbers(article: dict, recap: dict) -> list[str]:
    """本文・題・要約・図の数字を照合する。問題のある数字を返す（空なら合格）。

    1. 文中の数字は、記事を作るときに n() で入れた数字（number_trace）か、期間の日付・scoring_version だけ
       （集計全体のどこかにある数字、では通さない。手で足した数字・テンプレートの書き損じを見つける）
    2. number_trace の数字は、どれも集計（recap）に実際にある値
    """
    trace = [str(x) for x in article.get("number_trace", [])]
    recap_nums: set[str] = set()
    _collect_numbers(recap, recap_nums)
    derived = {str(GOOD), str(recap.get("total_points")), "1"}
    bad: list[str] = [x for x in dict.fromkeys(trace) if x not in recap_nums and x not in derived]
    # 件数（何回・何エリア）は集計から数えた値なので、集計の配列の長さとして許す
    counts = {str(i) for i in range(0, 8)}
    bad = [x for x in bad if x not in counts]
    allowed = set(trace) | _date_numbers(recap) | {f"{float(v):g}" for v in recap["method"]["scoring_versions"]}
    texts = [article["title"], article["summary"], article["body_md"]]
    for f in article.get("figures", {}).values():
        texts += [f.get("title", ""), f.get("subtitle", ""), f.get("caption", ""), f.get("alt", "")]
        for it in f.get("items", []):
            texts += [str(it.get("label", "")), str(it.get("sub", ""))]
            if it.get("value") is not None:
                texts.append(f"{it['value']:g}" if isinstance(it["value"], float) else str(it["value"]))
    for t in texts:
        t = _LINK_RE.sub("]", t)  # リンク先（/spots/nami-123）の数字は除く
        for m in _NUM_RE.findall(t):
            if f"{float(m):g}" not in allowed and m not in bad:
                bad.append(m)
    return bad


# ============================================================
# 生成イラストのプロンプト（news_plan.md 7-2b。運営者の Mac の codex で作る）
# ============================================================
def _size_words(m: Optional[float]) -> str:
    if m is None:
        return "about waist-high"
    if m < 0.5:
        return "small, about knee-high"
    if m < 0.9:
        return "about waist-high"
    if m < 1.3:
        return "about chest-high"
    return "about head-high"


_WIND_WORDS = {
    "オフショア": "Offshore wind: light spray blowing back off the wave crests toward the sea; the wave faces are smooth and glassy.",
    "サイドオフ": "Light cross-offshore wind: a little spray drifting sideways off the crests; the faces are mostly clean.",
    "サイド": "Cross-shore wind: some texture on the water.",
    "サイドオン": "Light onshore breeze: some ripples and texture on the wave faces.",
    "オンショア": "Onshore wind: choppy, textured sea surface with whitecaps.",
}


def _time_words(hour: int) -> str:
    if hour < 9:
        return "in the soft light of early morning"
    if hour < 15:
        return "in bright midday light"
    return "in warm late-afternoon light"


def _season_words(month: int) -> str:
    return {12: "early winter", 1: "midwinter", 2: "late winter", 3: "early spring", 4: "spring", 5: "late spring",
            6: "early summer", 7: "summer", 8: "late summer", 9: "early autumn", 10: "autumn",
            11: "late autumn"}[month]


def illustration_prompt(recap: dict) -> dict:
    """集計から、版画風イラストの英語プロンプトと、そのもとにした事実（日本語）を作る。
    実在の選手・ブランド・ロゴ・地名の分かる建物は描かせない。人物は遠くの小さな影だけ。"""
    avail = [d for d in recap["national_daily"] if d["available"] and d["top"]]
    widest = max(avail, key=lambda d: (d["points_good"], d["date"]))
    t = widest["top"]
    dd = _date_of(widest["date"])
    hour = int((t.get("best_time") or "11:00")[:2])
    facts = [
        f"{dlabel(dd)}が全国{widest['points_with_data']}地点のうち{widest['points_good']}地点で{GOOD}点以上。いちばん広く良かった日",
        f"その日の最高は{t['area']}・{t['point_name']} {t['best_score']}点 {hour}時、"
        f"波{t.get('wave_m')}m・周期{t.get('period_s')}秒・{t.get('wind_label') or '風の向きは不明'}",
        f"季節は{dd.month}月",
    ]
    period = t.get("period_s") or 8
    swell = "long-period, well organized" if period >= 9 else "medium-period, fairly organized" if period >= 7 else "short-period, a bit disorganized"
    wind = _WIND_WORDS.get(t.get("wind_label") or "", "Light wind.")
    prompt = "\n".join([
        "A bright, cheerful illustration in the style of a modern Japanese woodblock print (flat color areas, visible paper texture, clean outlines), clearly NOT a photograph.",
        f"Scene: a long sandy beach on the coast of Japan on a clear {_season_words(dd.month)} day, {_time_words(hour)}.",
        f"Evenly spaced lines of swell ({_size_words(t.get('wave_m'))} waves, {swell}) roll in toward the shore and peel cleanly.",
        wind,
        "Two or three tiny surfers far away in the lineup, seen as small simple shapes with no faces or details.",
        "Bright, airy color palette (sky blue, turquoise, navy, sand, white).",
        "Wide landscape composition (about 1.9:1), horizon in the upper third, waves as the main subject.",
        "No text, no letters, no logos, no brands, no flags, no recognizable people, no real landmarks or buildings.",
    ])
    season_ja = "冬" if dd.month in (12, 1, 2) else "春" if dd.month <= 5 else "夏" if dd.month <= 8 else "秋"
    return {"facts": facts, "prompt": prompt, "alt": f"版画風のイラスト。{season_ja}の晴れた浜に、うねりの線が並んで届いている"}


def recap_to_json(recap: dict) -> str:
    return json.dumps(recap, ensure_ascii=False, indent=1)
