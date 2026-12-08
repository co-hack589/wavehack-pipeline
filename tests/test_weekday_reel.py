"""月曜の「今週の平日の波予想」リールと、週次リール（木曜・月曜）の潮の情報のテスト。

  uv run --extra social python -m unittest tests.test_weekday_reel -v

対象: reel/tide_info.py（満潮・干潮の推定、潮回り）、reel/reel_mode.py（対象日・投稿の時間枠・朝優先の枠選び）、
      reel/build_reel_data.py --mode weekday、reel/publish_reels.caption（1行目が木曜版と重ならない）、
      reel/wait_until_post.decide（火曜 9:00 の打ち切り）
"""
import math
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "reel"))
sys.path.insert(0, str(ROOT / "src"))
import build_reel_data as B  # noqa: E402
import publish_reels as PR  # noqa: E402
import reel_mode as RM  # noqa: E402
import tide_info as TI  # noqa: E402
import wait_until_post as W  # noqa: E402
from generate_instagram_post import FEATURED_POINTS  # noqa: E402
from wavehack_pipeline.tide import parse_jma_text  # noqa: E402

JST = timezone(timedelta(hours=9))

# 気象庁 潮汐推算 2026年 宮崎（MG）12/5〜12/10 の6日分（公開データ。毎時潮位と満干の時刻・潮位）
JMA_MG = "\n".join([
    ' 84109131146150144129111 96 88 90101119140156165161144119 88 59 39 31 372612 5MG 352150151216599999999999999 920 8722 3 3199999999999999',
    ' 56 84114140156159151133114 98 90 94107127148163167158135104 70 40 22 202612 6MG 4451601549167999999999999991012 902240 1999999999999999',
    ' 33 59 92126152166166153132111 96 91 97114136157168167151122 86 51 23 102612 7MG 5281681625170999999999999991055 912315 1099999999999999',
    ' 15 35 68105140163173167150127105 92 92103124146165171163140106 67 33 102612 8MG 6 61731659171999999999999991134 902349  499999999999999',
    '  5 17 45 82121153172175163141117 98 90 95111134156170171155126 88 49 192612 9MG 64117517321739999999999999912 8 90999999999999999999999',
    '  3  6 26 59 99136163175171154130107 93 90101121145164173166144109 70 35261210MG 71417518 517399999999999999 022  21240 8999999999999999',
])


def jma_series():
    table = parse_jma_text(JMA_MG)
    series, truth = [], []
    for d in sorted(table):
        td = table[d]
        series += [(datetime(d.year, d.month, d.day, h, tzinfo=JST), cm / 100) for h, cm in enumerate(td.hourly_cm)]
        truth += [("high", e.when_jst) for e in td.highs] + [("low", e.when_jst) for e in td.lows]
    return series, truth


class TideExtremesTests(unittest.TestCase):
    def test_matches_jma_high_low_times(self):
        """1時間ごとの潮位からの推定が、気象庁の満干時刻と15分以内で合う（2026年の主要港で中央値1〜2分、99%超が15分以内）。"""
        series, truth = jma_series()
        est = TI.extremes(series)
        inner = [(k, t) for k, t in truth if series[0][0] + timedelta(hours=2) < t < series[-1][0] - timedelta(hours=2)]
        self.assertGreaterEqual(len(inner), 18)
        for kind, t in inner:
            near = [e for e in est if e[0] == kind and abs((e[1] - t).total_seconds()) <= 15 * 60]
            self.assertTrue(near, f"{kind} {t:%m/%d %H:%M} が推定に無い")
        # 余分な山・谷を作らない
        self.assertEqual(len(est), len(inner))

    def test_synthetic_semidiurnal(self):
        """半日周潮（12.42時間）の正弦波で、推定時刻が真の時刻から5分以内。"""
        t0 = datetime(2026, 12, 8, 0, tzinfo=JST)
        period, phase = 12.42, 1.37
        series = [(t0 + timedelta(hours=h), round(1.0 + 0.8 * math.cos(2 * math.pi * (h - phase) / period), 2)) for h in range(48)]
        est = TI.extremes(series)
        for kind, t, _ in est:
            hours = (t - t0).total_seconds() / 3600
            k = (hours - phase) / (period / 2)
            self.assertLess(abs(k - round(k)) * period / 2 * 60, 5, f"{kind} {t}")
            self.assertEqual(kind, "high" if round(k) % 2 == 0 else "low")

    def test_flat_top_uses_middle(self):
        t0 = datetime(2026, 12, 8, 0, tzinfo=JST)
        vals = [0.2, 0.6, 1.0, 1.0, 0.6, 0.2, 0.5]
        est = TI.extremes([(t0 + timedelta(hours=i), v) for i, v in enumerate(vals)])
        self.assertEqual(est[0][0], "high")
        self.assertEqual(est[0][1], t0 + timedelta(hours=2, minutes=30))
        self.assertEqual(est[1][0], "low")

    def test_hhmm_rounds_to_10_minutes(self):
        d = datetime(2026, 12, 8, 6, 14, tzinfo=JST)
        self.assertEqual(TI.hhmm(d), "6:10")
        self.assertEqual(TI.hhmm(d.replace(minute=15)), "6:20")
        self.assertEqual(TI.hhmm(d.replace(hour=23, minute=57)), "0:00")
        self.assertEqual(TI.hhmm(d.replace(minute=2), 5), "6:00")

    def test_day_tide_and_line(self):
        series, _ = jma_series()
        hourly = [{"timestamp_jst": t.isoformat(), "tide_m": v} for t, v in series]
        t = TI.day_tide(hourly, date(2026, 12, 7))
        # 気象庁: 満潮 5:28 / 16:25、干潮 10:55 / 23:15。推定を10分単位に丸めるので ±10分以内
        def mins(x):
            h, m = x.split(":")
            return int(h) * 60 + int(m)
        for got, want in zip(t["high"] + t["low"], [5 * 60 + 28, 16 * 60 + 25, 10 * 60 + 55, 23 * 60 + 15]):
            self.assertLessEqual(abs(mins(got) - want), 10, got)
        self.assertEqual((len(t["high"]), len(t["low"])), (2, 2))
        self.assertEqual(TI.tide_line(t), f"{t['name']}　満潮 {t['high'][0]}・{t['high'][1]}　干潮 {t['low'][0]}・{t['low'][1]}")

    def test_no_tide_data(self):
        t = TI.day_tide([{"timestamp_jst": "2026-12-08T00:00:00+09:00", "tide_m": None}], date(2026, 12, 8))
        self.assertEqual((t["high"], t["low"]), ([], []))
        self.assertTrue(t["name"].endswith("潮"))
        self.assertEqual(TI.tide_line(t), t["name"])


class TideNameTests(unittest.TestCase):
    def test_table(self):
        names = TI._da._TIDE_NAMES
        self.assertEqual(len(names), 30)
        self.assertEqual([names[i] for i in (0, 10, 11, 14, 25, 26, 29)], ["大潮", "長潮", "若潮", "大潮", "長潮", "若潮", "大潮"])

    def test_cycle_order(self):
        """60日分で、長潮の翌日は若潮、大潮の並びの中に新月か満月（月齢0付近・15付近）の日がある。"""
        d0 = date(2026, 11, 1)
        seq = [(d0 + timedelta(days=i), TI.tide_name(d0 + timedelta(days=i))) for i in range(60)]
        for (d, n), (_, nxt) in zip(seq, seq[1:]):
            if n == "長潮":
                self.assertEqual(nxt, "若潮", d)
        new_moons = [d for d, _ in seq if TI.moon_age(d) < 1.0]
        self.assertTrue(new_moons)
        for d in new_moons:
            self.assertEqual(TI.tide_name(d), "大潮", d)

    def test_known_new_moon(self):
        # 2026-01-18 は新月（tests/test_daily_archive.py と同じ基準日）
        self.assertLess(TI.moon_age(date(2026, 1, 19)), 2.0)
        self.assertEqual(TI.tide_name(date(2026, 1, 18)), "大潮")


class ModeTests(unittest.TestCase):
    def test_first_day(self):
        self.assertEqual(RM.first_day(RM.WEEKDAY, date(2026, 12, 7)), date(2026, 12, 8))   # 月 → 火
        self.assertEqual(RM.first_day(RM.WEEKDAY, date(2026, 12, 8)), date(2026, 12, 8))   # 火当日
        self.assertEqual(RM.first_day(RM.WEEKEND, date(2026, 12, 10)), date(2026, 12, 12))  # 木 → 土
        self.assertEqual(RM.first_day(RM.WEEKEND, date(2026, 12, 12)), date(2026, 12, 12))

    def test_post_window(self):
        s, d = RM.post_window(RM.WEEKDAY, date(2026, 12, 8))
        self.assertEqual((s, d), (datetime(2026, 12, 7, 17, 30, tzinfo=JST), datetime(2026, 12, 8, 9, 0, tzinfo=JST)))
        s, d = RM.post_window(RM.WEEKEND, date(2026, 12, 12))
        self.assertEqual((s, d), (datetime(2026, 12, 10, 18, 0, tzinfo=JST), datetime(2026, 12, 12, 9, 0, tzinfo=JST)))

    def test_publish_anchor(self):
        # 15分おきの予定時刻の起点。平日版は月曜 17:30（2026-12-14 の回から）、週末版は木曜 18:00 のまま
        wd = {"mode": RM.WEEKDAY, "first_day": "2026-12-15"}
        self.assertEqual(PR._thursday_19(wd), datetime(2026, 12, 14, 17, 30, tzinfo=JST).timestamp())
        we = {"saturday": "2026-12-19"}
        self.assertEqual(PR._thursday_19(we), datetime(2026, 12, 17, 18, 0, tzinfo=JST).timestamp())

    def test_guard_weekday(self):
        first = date(2026, 12, 8)
        ok, wait = W.decide(RM.WEEKDAY, first, datetime(2026, 12, 7, 13, 17, tzinfo=JST))
        self.assertTrue(ok)
        self.assertAlmostEqual(wait, (4 * 60 + 13) * 60)
        self.assertEqual(W.decide(RM.WEEKDAY, first, datetime(2026, 12, 7, 23, 0, tzinfo=JST)), (True, 0.0))  # 遅れても火曜朝までは出す
        self.assertEqual(W.decide(RM.WEEKDAY, first, datetime(2026, 12, 8, 8, 59, tzinfo=JST)), (True, 0.0))
        self.assertEqual(W.decide(RM.WEEKDAY, first, datetime(2026, 12, 8, 9, 0, tzinfo=JST)), (False, 0.0))
        self.assertEqual(W.decide(RM.WEEKDAY, first, datetime(2026, 12, 7, 13, 0, tzinfo=JST), post_now=True), (True, 0.0))

    def test_guard_weekend_unchanged(self):
        sat = date(2026, 12, 12)
        self.assertTrue(W.decide(RM.WEEKEND, sat, datetime(2026, 12, 11, 22, 0, tzinfo=JST))[0])
        self.assertFalse(W.decide(RM.WEEKEND, sat, datetime(2026, 12, 12, 9, 0, tzinfo=JST))[0])

    def test_day_pick_prefers_morning(self):
        sl = lambda t, s: {"t": t, "score": s}  # noqa: E731
        self.assertEqual(RM.day_pick([sl("07:00", 60), sl("13:00", 64)])["t"], "07:00")   # 5点以内なら朝
        self.assertTrue(RM.day_pick([sl("07:00", 60), sl("13:00", 64)])["morning"])
        self.assertEqual(RM.day_pick([sl("07:00", 50), sl("13:00", 64)])["t"], "13:00")   # 差が大きければ日中
        self.assertFalse(RM.day_pick([sl("11:00", 50), sl("13:00", 64)])["morning"])
        self.assertEqual(RM.day_pick([sl("08:00", 40), sl("09:00", 44), sl("15:00", 44)])["t"], "09:00")


# ---------------------------------------------------------------- データ組み立て
def slot(ts: datetime, comp: float, ext: bool = False) -> dict:
    return {"timestamp_jst": ts.isoformat(), "is_daylight": 7 <= ts.hour <= 17, "is_extended": ext, "composite": comp,
            "htsgw_m": 1.0, "perpw_s": 9.0, "swell_dir_label": "東", "swdir1_deg": 90, "wind_label": "オフショア",
            "wind_ms": 3.0, "wdir_deg": 270, "wind_dir_label": "西", "tide_m": 1.0, "comment": "テスト"}


def dashboard(start: date, days: int, ext_from: date | None = None) -> dict:
    points = []
    series, _ = jma_series()
    tide = [{"timestamp_jst": (t + timedelta(days=(start - date(2026, 12, 5)).days)).isoformat(), "tide_m": v} for t, v in series]
    for area, name, cands, area_filter in FEATURED_POINTS:
        slots = []
        for i in range(days):
            d = start + timedelta(days=i)
            for h in range(24):
                ts = datetime(d.year, d.month, d.day, h, tzinfo=JST)
                # 朝7時は 0.60、13時は 0.63（5点以内なので朝が選ばれる）、他は 0.30
                comp = 0.60 if h == 7 else 0.63 if h == 13 else 0.30
                if d.weekday() == 3 and h == 13:
                    comp = 0.90  # 木曜の昼が飛び抜けて良い → 日中が選ばれる
                slots.append(slot(ts, comp, bool(ext_from and d >= ext_from)))
        points.append({"point_name": cands[0], "area": area_filter or "x", "point_lat": 35.0, "point_lon": 139.0,
                       "beach_direction": "南", "beach_direction_deg": 180, "tide_port": "MG", "slots": slots, "tide_hourly": tide})
    return {"generated_at": "2026-12-07T07:00:00+00:00", "points": points}


AREA_NAMES = {c[2][0]: c[0] for c in FEATURED_POINTS}


class BuildTests(unittest.TestCase):
    def test_weekday(self):
        dash = dashboard(date(2026, 12, 7), 6, ext_from=date(2026, 12, 11))
        d = B.build(dash, AREA_NAMES, date(2026, 12, 8), RM.WEEKDAY)
        self.assertEqual(d["mode"], "weekday")
        self.assertEqual(d["keys"], ["tue", "wed", "thu", "fri"])
        self.assertEqual(d["first_day"], "2026-12-08")
        self.assertEqual(d["dates"]["fri"], "2026-12-11")
        self.assertNotIn("saturday", d)
        self.assertEqual(d["period"], "12/8 – 12/11")
        self.assertEqual(d["dayLabel"]["wed"], "12/9 WED")
        P = d["points"][0]
        self.assertEqual(set(P["picks"]), {"tue", "wed", "thu", "fri"})
        self.assertEqual(P["picks"]["tue"]["t"], "07:00")
        self.assertTrue(P["picks"]["tue"]["morning"])
        self.assertEqual(P["picks"]["thu"]["t"], "13:00")
        self.assertEqual(RM.best_of(d, P), ("thu", P["picks"]["thu"]))
        self.assertEqual(P["ref"], {"tue": False, "wed": False, "thu": False, "fri": True})  # 金曜は参考値だけ
        # 潮位は気象庁 12/6 の値を2日ずらして入れている（満潮 4:45・15:49 → 10分単位で ±10分以内）
        def mins(x):
            h, m = x.split(":")
            return int(h) * 60 + int(m)
        highs = [mins(x) for x in P["tides"]["tue"]["high"]]
        self.assertEqual(len(highs), 2)
        self.assertLessEqual(abs(highs[0] - (4 * 60 + 45)), 10)
        self.assertLessEqual(abs(highs[1] - (15 * 60 + 49)), 10)
        self.assertEqual(len(P["tide"]["tue"]), 24)

    def test_weekend_keeps_shape(self):
        dash = dashboard(date(2026, 12, 11), 4)
        d = B.build(dash, AREA_NAMES, date(2026, 12, 12))
        self.assertEqual((d["mode"], d["keys"], d["saturday"], d["sunday"]), ("weekend", ["sat", "sun"], "2026-12-12", "2026-12-13"))
        self.assertEqual(d["dayLabel"], {"sat": "12/12 SAT", "sun": "12/13 SUN"})
        P = d["points"][0]
        self.assertNotIn("picks", P)
        self.assertEqual(set(P["tides"]), {"sat", "sun"})
        self.assertEqual(RM.best_of(d, P)[0], "sat")

    def test_captions_do_not_collide(self):
        wd = B.build(dashboard(date(2026, 12, 7), 6), AREA_NAMES, date(2026, 12, 8), RM.WEEKDAY)
        we = B.build(dashboard(date(2026, 12, 11), 4), AREA_NAMES, date(2026, 12, 12))
        heads_wd = {PR.caption(wd, P).split("\n", 1)[0] for P in wd["points"]}
        heads_we = {PR.caption(we, P).split("\n", 1)[0] for P in we["points"]}
        self.assertEqual(len(heads_wd), 9)
        self.assertFalse(heads_wd & heads_we)
        P = we["points"][1]
        # 木曜版の1行目は従来と同じ形（投稿済み判定を変えない）
        self.assertEqual(PR.caption(we, P).split("\n", 1)[0], f"🌊 今週末の{P['group']}エリア｜{P['name']}（12/12 – 12/13）")
        P = wd["points"][1]
        self.assertEqual(PR.caption(wd, P).split("\n", 1)[0], f"🌊 今週の平日の{P['group']}エリア｜{P['name']}（12/8 – 12/11 火〜金）")

    def test_caption_tide_lines(self):
        wd = B.build(dashboard(date(2026, 12, 7), 6), AREA_NAMES, date(2026, 12, 8), RM.WEEKDAY)
        text = PR.caption(wd, wd["points"][0])
        for k in ("火", "水", "木", "金"):
            self.assertIn(f"\n{k}　{wd['points'][0]['tides'][RM.KEYS['weekday'][['火', '水', '木', '金'].index(k)]]['name']}　満潮 ", text)
        self.assertIn(TI.TIDE_NOTE, text)
        self.assertIn("#平日サーフィン", text)
        self.assertLess(len(text), 2200)  # Instagram のキャプション上限
        we = B.build(dashboard(date(2026, 12, 11), 4), AREA_NAMES, date(2026, 12, 12))
        text = PR.caption(we, we["points"][0])
        self.assertIn("\n土　", text)
        self.assertIn("\n日　", text)
        self.assertIn("#週末サーフィン", text)

    def test_caption_without_tides_is_old_format(self):
        """tides が無い古い reel_data（mode も無い）は従来のキャプションのまま。"""
        P = {"name": "P", "group": "G", "members": [], "days": {"sat": [{"t": "08:00", "score": 60, "h": 1.0, "per": 9,
                                                                         "swell": "東", "wind": "オフ", "wms": 3}], "sun": []}}
        text = PR.caption({"saturday": "2026-12-12", "period": "12/12 – 12/13", "points": [P]}, P)
        self.assertNotIn("満潮", text)
        self.assertNotIn(TI.TIDE_NOTE, text)

    def test_narration_weekday(self):
        import narration_scenes as N
        wd = B.build(dashboard(date(2026, 12, 7), 6), AREA_NAMES, date(2026, 12, 8), RM.WEEKDAY)
        lines = N.lines(wd["points"][0])
        self.assertEqual(len(lines), 4)  # 一覧・今週の流れ・1時間ごと・うねりと風
        self.assertIn("木曜", lines[0])
        self.assertTrue(lines[1].startswith("今週の流れは、"))
        self.assertIn("潮回りは", lines[2])
        self.assertNotIn("満潮", "".join(lines))  # 満干の時刻は読まない（尺が伸びるため）


if __name__ == "__main__":
    unittest.main()
