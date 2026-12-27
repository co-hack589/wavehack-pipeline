"""連休の波予想（holiday_alert/）の予定表・選び方・日の出・天気・台本・キャプション・Slack のテスト。

  python3 -m unittest tests.test_holiday_reel -v
R2・Slack・TTS・Instagram・気象庁には何も送らない。
"""
import json
import re
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "holiday_alert"))
sys.path.insert(0, str(ROOT / "swell_alert"))

import holiday_judge as H  # noqa: E402
import holiday_script as HS  # noqa: E402

JST = timezone(timedelta(hours=9))
SWELL_ID = re.compile(r"^\d{8}-a\d{2}(-u)?$")  # wavehack-api src/lib/swell-alerts.ts の SWELL_ID と同じ


def slot(ts: str, comp: float, h: float = 0.8, per: float = 10.0, day=True, wind="サイドオフ"):
    return {"timestamp_jst": ts, "timestamp_utc": ts, "composite": comp, "htsgw_m": h, "perpw_s": per, "dirpw_deg": 120.0,
            "swdir1_deg": 120.0, "swell1_m": h, "swell_dir_label": "東南東", "wind_ms": 3.0, "wdir_deg": 290.0,
            "wind_dir_label": "西北西", "wind_label": wind, "tide_m": 0.5, "tide_phase": "rising", "is_daylight": day, "fhour": 30}


def point(name, area_pref, lat, lon, facing, slots, tide_port=""):
    return {"point_name": name, "name_en": "p" + name.encode().hex()[:12], "area": area_pref, "point_lat": lat, "point_lon": lon, "beach_direction_deg": facing,
            "tide_port": tide_port, "slots": slots}


def day_slots(d: str, comps: dict, h=0.8, per=10.0, wind="サイドオフ"):
    out = []
    for hh in range(24):
        c = comps.get(hh, 0.1)
        out.append(slot(f"{d}T{hh:02d}:00:00+09:00", c, h=h, per=per, day=7 <= hh <= 16, wind=wind))
    return out


def dashboard(points):
    return {"run_base_utc": "2026-12-29T18:00:00+00:00", "scoring_version": 0.7, "points": points}


class ConfigTests(unittest.TestCase):
    def test_config_is_valid_and_ids_fit_api(self):
        cfg = H.load_config()
        self.assertEqual(H.validate_config(cfg), [])
        for e in cfg["editions"]:
            i = H.edition_id(e)
            self.assertRegex(i, SWELL_ID)       # うねり速報と同じボタンで受けられる形
            self.assertIn("-a9", i)             # holiday-reel.yml が受け持つ印（うねり速報のエリアコードは 02〜20）

    def test_new_year_editions(self):
        cfg = H.load_config()
        by = {e["key"]: e for e in cfg["editions"]}
        self.assertEqual(H.edition_id(by["noriosame-2026"]), "20261230-a91")
        self.assertEqual(by["noriosame-2026"]["days"], ["2026-12-31"])
        self.assertEqual(by["hatsuhinode-2027"]["publish"], "2026-12-31")
        self.assertEqual(by["norizome-2027"]["days"], ["2027-01-01", "2027-01-02", "2027-01-03"])
        self.assertEqual([e["key"] for e in H.editions_for(cfg, date(2026, 12, 30))], ["noriosame-2026"])
        self.assertEqual([e["key"] for e in H.editions_for(cfg, date(2026, 12, 31))], ["hatsuhinode-2027"])
        self.assertEqual([e["key"] for e in H.editions_for(cfg, date(2027, 1, 1))], ["norizome-2027"])
        self.assertEqual(H.editions_for(cfg, date(2026, 12, 29)), [])

    def test_coming_of_age_day_2027(self):
        # 成人の日は1月の第2月曜（2027 は 1/11）。土日と合わせた3連休
        cfg = H.load_config()
        e = next(x for x in cfg["editions"] if x["key"] == "seijin-2027")
        mondays = [date(2027, 1, d) for d in range(1, 15) if date(2027, 1, d).weekday() == 0]
        self.assertEqual(mondays[1], date(2027, 1, 11))
        self.assertEqual(e["days"], ["2027-01-09", "2027-01-10", "2027-01-11"])
        self.assertEqual(date.fromisoformat(e["days"][0]).weekday(), 5)

    def test_validate_catches_mistakes(self):
        bad = {"editions": [{"key": "a", "no": 1, "publish": "2027-02-10", "days": ["2027-02-11"], "style": "day"},
                            {"key": "b", "no": 1, "publish": "2027-02-10", "days": ["2027-02-20"], "style": "week"}]}
        errs = " ".join(H.validate_config(bad))
        self.assertIn("重なる", errs)
        self.assertIn("style", errs)
        self.assertIn("6日後", errs)

    def test_weekday_edition_works(self):
        cfg = {"editions": [{"key": "x", "no": 5, "publish": "2027-02-10", "days": ["2027-02-11"], "style": "day"}]}
        self.assertEqual(H.validate_config(cfg), [])
        self.assertEqual(len(H.editions_for(cfg, date(2027, 2, 10))), 1)

    def test_deadline(self):
        cfg = H.load_config()
        by = {e["key"]: e for e in cfg["editions"]}
        self.assertEqual(H.deadline_of(by["noriosame-2026"]), datetime(2026, 12, 30, 22, tzinfo=JST))
        self.assertEqual(H.deadline_of(by["hatsuhinode-2027"]), datetime(2026, 12, 31, 23, tzinfo=JST))


class SunTests(unittest.TestCase):
    def test_sunrise_matches_known_times(self):
        # 国立天文台の暦: 2027-01-01 東京 6:51 / 銚子 6:46 / 宮崎 7:15 ごろ（1〜2分の誤差は許す）
        for lat, lon, hm in [(35.69, 139.69, (6, 51)), (35.70, 140.86, (6, 46)), (31.91, 131.42, (7, 15))]:
            t, az = H.sunrise(lat, lon, date(2027, 1, 1))
            want = datetime(2027, 1, 1, *hm, tzinfo=JST)
            self.assertLess(abs((t - want).total_seconds()), 150, (lat, lon, t))
            self.assertTrue(115 < az < 121, az)  # 冬至のころは東南東から昇る

    def test_sunrise_matches_astral_when_available(self):
        try:
            from zoneinfo import ZoneInfo
            from astral import LocationInfo
            from astral.sun import sun
        except ImportError:
            self.skipTest("astral がない")
        for lat, lon in [(35.31, 139.48), (35.37, 140.39), (36.31, 140.58), (33.57, 134.33)]:
            a = sun(LocationInfo("x", "x", "Asia/Tokyo", lat, lon).observer, date=date(2027, 1, 1), tzinfo=ZoneInfo("Asia/Tokyo"))["sunrise"]
            t, _ = H.sunrise(lat, lon, date(2027, 1, 1))
            self.assertLess(abs((t - a).total_seconds()), 90)

    def test_angle_diff(self):
        self.assertEqual(H.angle_diff(350, 10), 20)
        self.assertEqual(H.angle_diff(90, 118), 28)


class WeatherTests(unittest.TestCase):
    def test_weather_class(self):
        self.assertEqual(H.weather_class("100")[0], 2)
        self.assertEqual(H.weather_class("111")[0], 2)   # 晴れ後くもり（朝は晴れ）
        self.assertEqual(H.weather_class("201"), (1, "くもり時々晴れ"))
        self.assertEqual(H.weather_class("200")[0], 0)
        self.assertEqual(H.weather_class("300"), (0, "雨"))
        self.assertEqual(H.weather_class(None)[0], -1)

    def test_parse_jma_detail_and_weekly(self):
        doc = [{"reportDatetime": "2026-12-31T05:00:00+09:00", "timeSeries": [
            {"timeDefines": ["2026-12-31T05:00:00+09:00", "2027-01-01T00:00:00+09:00", "2027-01-02T00:00:00+09:00"],
             "areas": [{"area": {"name": "北東部", "code": "120020"}, "weatherCodes": ["200", "100", "201"], "weathers": ["a", "晴れ", "c"]},
                       {"area": {"name": "南部", "code": "120030"}, "weatherCodes": ["200", "201", "201"], "weathers": ["a", "b", "c"]}]},
            {"timeDefines": ["2026-12-31T06:00:00+09:00", "2026-12-31T12:00:00+09:00", "2027-01-01T00:00:00+09:00",
                             "2027-01-01T06:00:00+09:00", "2027-01-01T12:00:00+09:00"],
             "areas": [{"area": {"name": "北東部", "code": "120020"}, "pops": ["10", "10", "0", "10", "20"]},
                       {"area": {"name": "南部", "code": "120030"}, "pops": ["10", "10", "0", "30", "20"]}]}]},
            {"timeSeries": [{"timeDefines": ["2027-01-01T00:00:00+09:00"], "areas": [{"area": {"code": "120000"}, "weatherCodes": ["101"]}]}]}]
        w = H.parse_jma(doc, date(2027, 1, 1))
        self.assertEqual(w["120020"]["code"], "100")
        self.assertEqual(w["120020"]["pop"], 10)
        self.assertEqual(w["120030"]["pop"], 30)
        got = H.weather_for({"120000": w}, H.class10_of("部原", "千葉北", "千葉"))
        self.assertEqual(got["cls"], 1)  # 部原（勝浦）は南部
        self.assertEqual(H.weather_for({"120000": w}, H.class10_of("一宮", "千葉北", "千葉"))["cls"], 2)
        # 3日先より先は週間予報（県で1つ）
        w2 = H.parse_jma(doc, date(2027, 1, 1) + timedelta(days=0))
        self.assertNotIn("*", w2)
        wk = H.parse_jma([{"timeSeries": [{"timeDefines": [], "areas": []}]}, doc[1]], date(2027, 1, 1))
        self.assertEqual(wk["*"]["code"], "101")
        self.assertEqual(H.weather_for({"120000": wk}, "120030")["cls"], 2)
        self.assertEqual(H.weather_for({}, "120030")["sun"], "天気は未取得")

    def test_office_of(self):
        self.assertEqual(H.office_of("120030"), "120000")
        self.assertEqual(H.office_of("460030"), "460100")
        self.assertEqual(H.office_of("015010"), "015000")
        self.assertEqual(H.class10_of("湯河原吉浜", "湘南", "神奈川"), "140020")
        self.assertEqual(H.class10_of("鵠沼", "湘南", "神奈川"), "140010")


def ny_dashboard():
    """湘南2地点・千葉北2地点・宮崎1地点の 12/31〜1/3。"""
    pts = []
    for name, pref, lat, lon, facing, comps, h in [
        ("鵠沼", "神奈川", 35.31, 139.48, 202.5, {8: 0.55, 9: 0.6}, 0.6),
        ("辻堂正面", "神奈川", 35.32, 139.45, 180, {8: 0.45}, 0.5),
        ("一宮", "千葉", 35.37, 140.39, 112.5, {6: 0.7, 7: 0.75, 8: 0.72}, 1.0),
        ("作田", "千葉", 35.57, 140.47, 112.5, {7: 0.62}, 0.9),
        ("木崎浜", "宮崎", 31.83, 131.45, 90, {9: 0.3}, 0.4),
    ]:
        sl = []
        for d in ("2026-12-31", "2027-01-01", "2027-01-02", "2027-01-03"):
            k = {hh: c + (0.1 if d == "2027-01-02" else 0) for hh, c in comps.items()}
            sl += day_slots(d, k, h=h)
        pts.append(point(name, pref, lat, lon, facing, sl, tide_port="MG" if pref == "宮崎" else ""))
    return dashboard(pts)


class JudgeTests(unittest.TestCase):
    def setUp(self):
        self.cfg = H.load_config()
        self.by = {e["key"]: e for e in self.cfg["editions"]}
        self.dash = ny_dashboard()

    def test_day_edition_picks_best_point_per_area(self):
        al = H.judge(self.by["noriosame-2026"], self.dash, cfg=self.cfg)
        rows = al["picks"]["2026-12-31"]
        self.assertEqual([r["area"] for r in rows], ["千葉北", "湘南", "宮崎"])
        self.assertEqual(rows[0]["name"], "一宮")
        self.assertEqual(rows[0]["best"], 75)
        self.assertEqual(rows[1]["name"], "鵠沼")
        self.assertEqual(al["top"]["name"], "一宮")
        self.assertEqual(al["id"], "20261230-a91")
        # 初心者向け: エリアのおすすめ上位3と別の、小さめ（モモ・コシ以下）でオンショアでない地点
        self.assertEqual(al["beginner"]["name"], "辻堂正面")
        self.assertEqual(al["beginner"]["size"], "モモ・コシ")

    def test_beginner_skips_onshore_and_low_scores(self):
        for p in self.dash["points"]:
            if p["point_name"] == "辻堂正面":
                for s in p["slots"]:
                    s["wind_label"] = "オンショア"
        al = H.judge(self.by["noriosame-2026"], self.dash, cfg=self.cfg)
        self.assertIsNone(al["beginner"])  # 作田・鵠沼などはサイズが大きいか上位、木崎浜は点が低い

    def test_multi_edition_finds_best_day(self):
        al = H.judge(self.by["norizome-2027"], self.dash, cfg=self.cfg)
        self.assertEqual(al["best_day"], "2027-01-02")
        self.assertEqual(set(al["strength"]), {"2027-01-01", "2027-01-02", "2027-01-03"})
        t = {r["area"]: r for r in al["table"]}
        self.assertEqual(t["千葉北"]["best_day"], "2027-01-02")
        self.assertEqual(len(t["千葉北"]["cells"]), 3)

    def test_sunrise_edition_uses_sea_facing_points_and_weather(self):
        weather = {"120000": {"120020": {"code": "100", "text": "晴れ", "pop": 10}},
                   "140000": {"140010": {"code": "200", "text": "くもり", "pop": 20}}}
        al = H.judge(self.by["hatsuhinode-2027"], self.dash, cfg=self.cfg, weather=weather)
        names = [r["name"] for r in al["picks"]["2027-01-01"]]
        self.assertIn("一宮", names)
        self.assertNotIn("鵠沼", names)  # 南南西向き: 海から日が昇らない
        top = al["top"]
        self.assertEqual(top["name"], "一宮")
        self.assertEqual(top["weather"]["sun"], "見えそう")
        self.assertRegex(top["sunrise"], r"^6:4\d$")
        # 日の出 6:47 ごろの 1時間前〜2時間後（6〜8時）の最高点 = 7時の 75 点
        self.assertEqual(top["best"], 75)
        self.assertEqual(top["best_time"], "07:00")


class ScriptTests(unittest.TestCase):
    def setUp(self):
        self.cfg = H.load_config()
        self.by = {e["key"]: e for e in self.cfg["editions"]}
        self.dash = ny_dashboard()

    def check_caption(self, cap, head):
        self.assertTrue(cap.startswith(head))
        self.assertNotRegex(cap, r"https?://|DM|プロフィールのリンク|リンクから")
        self.assertIn("保存", cap)
        self.assertIn("フォロー", cap)
        self.assertIn("予報は変わることがあります", cap)

    def test_day_caption_and_episode(self):
        al = H.judge(self.by["noriosame-2026"], self.dash, cfg=self.cfg)
        cap = HS.build_caption(al)
        self.check_caption(cap, "🌊 年末年始の波予想｜12/31（木）乗り納め、どこで入る？")
        self.assertIn("📍千葉北｜一宮", cap)
        self.assertIn("#乗り納め", cap)
        self.assertIn("譲り合って", cap)
        ep = HS.build_episode(al, [])
        kinds = [s["kind"] for s in ep["scenes"]]
        self.assertEqual(kinds[0], "open")
        self.assertEqual(kinds[-1], "next")
        self.assertIn("保存", ep["scenes"][-1]["say"])
        self.assertIn("フォロー", ep["scenes"][-1]["follow"])
        self.assertIn("どこで入る", ep["scenes"][0]["h"])
        self.assertTrue(ep["alert"]["top"]["size"])  # 0秒目にサイズ
        self.assertTrue(ep["alert"]["top"]["hl"])     # 75点 → azure
        self.assertFalse(any(r["hl"] for r in ep["alert"]["rows"] if r["best"] < 55))

    def test_multi_and_sunrise_captions(self):
        al = H.judge(self.by["norizome-2027"], self.dash, cfg=self.cfg)
        cap = HS.build_caption(al)
        self.check_caption(cap, "🌊 年末年始の波予想｜1/1（金）〜1/3（日）乗り初め、どこで入る？")
        self.assertIn("いちばん良さそうなのは 1/2（土）", cap)
        ep = HS.build_episode(al, [])
        self.assertIn("days", [s["kind"] for s in ep["scenes"]])
        self.assertEqual(sum(1 for x in ep["alert"]["days"] if x["best"]), 1)
        al2 = H.judge(self.by["hatsuhinode-2027"], self.dash, cfg=self.cfg,
                      weather={"120000": {"120020": {"code": "100", "text": "晴れ", "pop": 10}}})
        cap2 = HS.build_caption(al2)
        self.check_caption(cap2, "🌊 年末年始の波予想｜1/1（金）初日の出サーフィン、どこで入る？")
        self.assertIn("日の出 6:4", cap2)
        self.assertIn("☀️晴れ", cap2)
        self.assertIn("暗く", cap2)
        self.assertIn("気象庁", cap2)
        ep2 = HS.build_episode(al2, [])
        self.assertIn("sky", [s["kind"] for s in ep2["scenes"]])
        self.assertEqual(ep2["alert"]["top"]["sunrise"][:3], "6:4")

    def test_heads_are_unique_per_edition(self):
        heads = set()
        for e in self.cfg["editions"]:
            al = {"days": e["days"], "title": e["title"], "lead": e["lead"]}
            heads.add(HS.head_line(al))
        self.assertEqual(len(heads), len(self.cfg["editions"]))

    def test_caution_for_overhead(self):
        al = H.judge(self.by["noriosame-2026"], self.dash, cfg=self.cfg)
        self.assertFalse(HS.caution(al))
        al["picks"]["2026-12-31"][0]["surf"] = 1.9
        self.assertTrue(HS.caution(al))
        self.assertIn("上級者向け", HS.build_caption(al))

    def test_slack_blocks(self):
        al = H.judge(self.by["noriosame-2026"], self.dash, cfg=self.cfg)
        text, blocks = HS.card_blocks(al, dry_run=True)
        self.assertIn("試運転", text)
        self.assertIn("一宮", blocks[1]["text"]["text"])
        dtext, dblocks = HS.decision_blocks(al, HS.build_caption(al), "12/30 22:00")
        acts = dblocks[-1]["elements"]
        self.assertEqual([a["action_id"] for a in acts], ["swell_publish", "swell_skip"])  # api が受ける action_id
        self.assertEqual(acts[0]["value"], "20261230-a91")
        self.assertIn("連休の波予想", dtext)
        self.assertNotIn("うねり速報", dblocks[0]["text"]["text"])

    def test_state(self):
        al = {"id": "20261230-a91", "key": "noriosame-2026", "publish": "2026-12-30"}
        s0 = {"editions": {}}
        s1 = H.record(s0, al, "proposed")
        self.assertFalse(H.already(s0, al["id"]))
        self.assertTrue(H.already(s1, al["id"]))
        self.assertEqual(s0, {"editions": {}})


class WorkflowTests(unittest.TestCase):
    def test_publish_routes_by_id(self):
        hol = (ROOT / ".github/workflows/holiday-reel.yml").read_text(encoding="utf-8")
        sw = (ROOT / ".github/workflows/swell-alert.yml").read_text(encoding="utf-8")
        self.assertIn("contains(github.event.client_payload.alert_id, '-a9')", hol)
        self.assertIn("!contains(github.event.client_payload.alert_id || inputs.alert_id, '-a9')", sw)
        self.assertIn("vars.HOLIDAY_REEL_ENABLED == 'true'", hol)



class JobTests(unittest.TestCase):
    """holiday_job.do_run を R2・Slack なしで（swell_job の部品を差し替えて）流す。"""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "social"))
        import holiday_job as HJ
        self.HJ = HJ
        self.store = {"dashboard.json": ny_dashboard()}
        self.posts = []
        self._orig = {k: getattr(HJ.SJ, k) for k in ("r2_json", "r2_put_json", "post")}
        HJ.SJ.r2_json = lambda key, work: self.store.get(key)
        HJ.SJ.r2_put_json = lambda obj, key, work: self.store.__setitem__(key, obj)
        HJ.SJ.post = lambda ch, text, blocks=None, thread_ts=None, mention=False: self.posts.append((ch, text, blocks, mention)) or "1.0"

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(self.HJ.SJ, k, v)

    def test_dry_run_posts_once_per_edition(self):
        r = self.HJ.do_run("dry_run", today=date(2026, 12, 30), work=Path("/nonexistent"))
        self.assertEqual(r, "posted")
        self.assertEqual(len(self.posts), 1)
        ch, text, blocks, mention = self.posts[0]
        self.assertEqual(ch, "C0CLN6ZQZ1U")
        self.assertTrue(mention)  # 竹田さんメンション（swell_job.post が付ける）
        self.assertIn("乗り納め", text)
        self.assertIn("20261230-a91", self.store["holiday-reels/state-dry.json"]["editions"])
        # 2回目（予備の回）は出さない
        self.assertEqual(self.HJ.do_run("dry_run", today=date(2026, 12, 30), work=Path("/nonexistent")), "already")
        self.assertEqual(len(self.posts), 1)
        self.assertNotIn("holiday-reels/state.json", self.store)  # 本番の記録とは別

    def test_no_edition_today(self):
        self.assertEqual(self.HJ.do_run("dry_run", today=date(2026, 12, 29), work=Path("/nonexistent")), "none")
        self.assertEqual(self.posts, [])


if __name__ == "__main__":
    unittest.main()
