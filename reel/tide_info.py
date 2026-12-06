"""リール用の潮の情報（満潮・干潮の時刻の推定と潮回り）。

満潮・干潮の時刻:
  dashboard の tide_hourly（気象庁の推算潮位、1時間ごと）から、山と谷を探して前後3点の放物線で
  頂点の時刻を推定する。表示は10分単位に丸める（例「満潮 6:10」）。気象庁の潮位表の満干時刻そのものではないので、
  キャプションの末尾で「推定」と書く。
潮回り:
  月齢（日本時間の正午）から潮名を引く。計算と対応表は wavehack_pipeline.daily_archive（予報アーカイブ）と同じものを使う。
  月齢は Meeus の新月時刻（主要な補正項のみ）から求めるので、潮名の境目の日は潮見表と1日ずれることがある。

外部ライブラリ不要（標準ライブラリのみ）。
"""
from __future__ import annotations

import importlib.util
from datetime import date, datetime, timedelta
from pathlib import Path

# wavehack_pipeline パッケージの __init__ は yaml などを読み込むので、daily_archive.py（標準ライブラリのみ）だけを直接読む。
# publish_reels.py などは uv を通さず素の python3 で動くため
_spec = importlib.util.spec_from_file_location(
    "_wh_daily_archive", Path(__file__).resolve().parents[1] / "src" / "wavehack_pipeline" / "daily_archive.py")
_da = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_da)
moon_age, tide_name = _da.moon_age, _da.tide_name

ROUND_MIN = 10  # 表示の丸め（分）


def _vertex(a: float, b: float, c: float) -> float:
    """3点 (-1, a), (0, b), (1, c) を通る放物線の頂点の位置（-0.5〜0.5 に収める）。"""
    den = a - 2 * b + c
    if den == 0:
        return 0.0
    return max(-0.5, min(0.5, 0.5 * (a - c) / den))


def extremes(series: list[tuple[datetime, float]]) -> list[tuple[str, datetime, float]]:
    """1時間ごとの潮位 [(時刻, m)] から [(\"high\"|\"low\", 推定時刻, 推定潮位)] を時刻順に返す。
    同じ値が続く平らな頂点は、続いた区間の真ん中を中心に推定する。端（最初と最後）の山・谷は判定しない。"""
    pts = sorted(series)
    # 同じ値の連続をまとめる: (先頭の添字, 末尾の添字, 値)
    runs: list[tuple[int, int, float]] = []
    for i, (_, v) in enumerate(pts):
        if runs and runs[-1][2] == v:
            runs[-1] = (runs[-1][0], i, v)
        else:
            runs.append((i, i, v))
    out = []
    for j in range(1, len(runs) - 1):
        (_, _, a), (i0, i1, b), (_, _, c) = runs[j - 1], runs[j], runs[j + 1]
        if b > a and b > c:
            kind = "high"
        elif b < a and b < c:
            kind = "low"
        else:
            continue
        if i0 == i1:
            off = _vertex(a, b, c)
            t = pts[i0][0] + timedelta(hours=off)
            # 放物線の頂点の高さ（表示はしないが、テストと確認用）
            den = a - 2 * b + c
            h = b - (a - c) ** 2 / (8 * den) if den else b
        else:  # 平らな頂点: 区間の真ん中
            t = pts[i0][0] + (pts[i1][0] - pts[i0][0]) / 2
            h = b
        out.append((kind, t, round(h, 2)))
    return out


def hhmm(t: datetime, step: int = ROUND_MIN) -> str:
    """step 分単位に丸めた「6:10」形式。丸めで日をまたぐ（23:55→0:00）ときもそのまま時刻だけ返す。"""
    m = round((t.hour * 60 + t.minute + t.second / 60) / step) * step
    return f"{(m // 60) % 24}:{m % 60:02d}"


def day_tide(hourly: list[dict], d: date) -> dict:
    """tide_hourly（[{timestamp_jst, tide_m}]、複数日）からその日の潮の情報を作る。
    {"name": 潮名, "moon_age": 月齢, "high": ["6:10", ...], "low": ["0:20", ...]}
    潮位が無い（潮位港が無い地点）ときは high / low が空。"""
    series = []
    for x in hourly:
        if x.get("tide_m") is None:
            continue
        series.append((datetime.fromisoformat(x["timestamp_jst"]), float(x["tide_m"])))
    out: dict = {"name": tide_name(d), "moon_age": moon_age(d), "high": [], "low": []}
    for kind, t, _ in extremes(series):
        if t.date() == d:
            out[kind].append(hhmm(t))
    return out


def tide_line(t: dict, sep: str = "・") -> str:
    """画面・キャプション用の1行。「大潮　満潮 6:10・18:30　干潮 0:20・12:40」"""
    parts = [t["name"]]
    if t.get("high"):
        parts.append("満潮 " + sep.join(t["high"]))
    if t.get("low"):
        parts.append("干潮 " + sep.join(t["low"]))
    return "　".join(parts)


TIDE_NOTE = "※ 満潮・干潮の時刻は気象庁の推算潮位（1時間ごと）からの推定（10分単位）。潮回りは月齢からの目安で、潮見表と1日ずれることがあります。"
