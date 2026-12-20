"""うねり速報の判定（swell_alert/swell_judge.py）と台本・キャプション・Slack（swell_alert/swell_script.py）のテスト。

  python3 -m unittest tests.test_swell_alert -v
R2・Slack・TTS・Instagram には何も送らない。
"""
import copy
import re
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "swell_alert"))

import swell_judge as J  # noqa: E402
import swell_script as SC  # noqa: E402

JST = timezone(timedelta(hours=9))
CODES = {"湘南": "07", "千葉北": "05", "宮崎": "14", "日本海西部": "18", "四国": "13"}


def pd(name, area="湘南", h=1.8, per=12.0, best=70, base=0.6, ab_h=None, ab_p=None, scoring=0.7):
    return J.PointDay(pid=name, name=name, area=area, h=h, per=per, best=best, best_time="08:00",
                      ab_h=ab_h if ab_h is not None else h, ab_p=ab_p if ab_p is not None else per,
                      swell_dir="南", wind="オフショア", scoring=scoring, base=base)


def big_area(area="湘南", n=2, **kw):
    return J.evaluate_area([pd(f"{area}{i}", area=area, **kw) for i in range(n)], n_points=5)


class SizeTests(unittest.TestCase):
    def test_surf_matches_app_formula(self):
        # front の wave-size.ts と同じ: 周期 12 秒は 1.65 倍、6 秒以下は 0.8 倍
        self.assertAlmostEqual(J.surf_m(1.0, 12), 1.65)
        self.assertAlmostEqual(J.surf_m(1.0, 5), 0.8)
        self.assertAlmostEqual(J.surf_m(1.0, 11), 1.575)

    def test_size_class_boundaries(self):
        self.assertEqual(J.size_label(0.44), "スネ・ヒザ")
        self.assertEqual(J.size_label(0.46), "モモ・コシ")  # 表示は 0.5m なので区分も 0.5m で揃える
        self.assertEqual(J.size_label(1.64), "カタ・アタマ")
        self.assertEqual(J.size_label(1.66), "オーバーヘッド")  # 表示は 1.7m
        self.assertEqual(J.size_label(1.7), "オーバーヘッド")
        self.assertEqual(J.size_text(3.4), "3m以上")
        self.assertEqual(J.size_text(1.94), "約1.9m")


class PointTests(unittest.TestCase):
    def test_big_needs_ratio_period_size_and_score(self):
        self.assertTrue(pd("a").is_big())                       # 1.8m / ふだん 0.6m = 3倍、12秒、約3m、70点
        self.assertFalse(pd("a", per=9.5).is_big())             # 周期が短い（風波）
        self.assertFalse(pd("a", h=1.4, base=0.7).is_big())     # 2倍しかない
        self.assertFalse(pd("a", best=35).is_big())             # 荒れて入れない
        self.assertFalse(pd("a", h=0.6, base=0.1).is_big())     # ふだんが小さすぎる地点は FLOOR_M（0.4m）で比べる → 1.5倍
        self.assertFalse(pd("a", base=None).is_big())           # ふだんの値が無い地点は判定しない

    def test_good_only_on_new_scoring(self):
        self.assertTrue(pd("a", h=0.8, best=92).is_good())
        self.assertFalse(pd("a", h=0.8, best=92, scoring=0.3).is_good())
        self.assertFalse(pd("a", h=0.8, best=89).is_good())


class AreaTests(unittest.TestCase):
    def test_needs_two_big_points(self):
        self.assertEqual(big_area(n=2)["kind"], "big")
        one = J.evaluate_area([pd("a"), pd("b", per=8)], n_points=5)
        self.assertIsNone(one["kind"])

    def test_small_area_needs_all_points(self):
        ev = J.evaluate_area([pd("solo", area="東シナ海")], n_points=1)
        self.assertEqual(ev["kind"], "big")

    def test_good_needs_three(self):
        pts = [pd(f"g{i}", h=0.8, base=0.6, best=91) for i in range(2)]
        self.assertIsNone(J.evaluate_area(pts, 9)["kind"])
        self.assertEqual(J.evaluate_area(pts + [pd("g3", h=0.8, base=0.6, best=95)], 9)["kind"], "good")
        self.assertEqual(J.evaluate_area(pts + [pd("g3", h=0.8, base=0.6, best=95)], 9)["top"].name, "g3")


class DecideTests(unittest.TestCase):
    RUN = date(2026, 12, 20)

    def days(self, **by_day):
        return {self.RUN + timedelta(days=int(k[1:])): v for k, v in by_day.items()}

    def test_new_alert_and_others_on_same_coast(self):
        dec = J.decide(self.days(d3={"湘南": big_area("湘南", best=80), "千葉北": big_area("千葉北", h=1.5),
                                     "日本海西部": big_area("日本海西部")}), self.RUN, {"alerts": []}, CODES)
        self.assertEqual(dec.new["area"], "湘南")
        self.assertEqual(dec.new["id"], "20261223-a07")
        self.assertEqual(dec.new["lead"], 3)
        self.assertEqual(dec.new["others"], ["千葉北"])  # 日本海は別のうねりなので載せない
        self.assertTrue(dec.new["caution"])

    def test_big_beats_good(self):
        good = J.evaluate_area([pd(f"g{i}", area="宮崎", h=0.8, base=0.6, best=96) for i in range(3)], 9)
        dec = J.decide(self.days(d2={"宮崎": good, "四国": big_area("四国", h=1.4, base=0.5)}), self.RUN, {"alerts": []}, CODES)
        self.assertEqual(dec.new["area"], "四国")

    def test_only_leads_2_to_4(self):
        dec = J.decide(self.days(d1={"湘南": big_area()}, d5={"湘南": big_area()}), self.RUN, {"alerts": []}, CODES)
        self.assertIsNone(dec.new)

    def test_same_swell_is_not_repeated(self):
        first = J.decide(self.days(d4={"湘南": big_area()}), self.RUN, {"alerts": []}, CODES).new
        state = J.record({"alerts": []}, first, "proposed")
        nxt = self.RUN + timedelta(days=1)
        # 次の日: 同じ日・前後1日（同じうねり）は出さない。同じ海の別エリアも3日以内なら出さない
        for area, off in (("湘南", 3), ("湘南", 4), ("千葉北", 2)):
            dec = J.decide({nxt + timedelta(days=off): {area: big_area(area)}}, nxt, state, CODES)
            self.assertIsNone(dec.new, (area, off))
            self.assertTrue(dec.skipped)
        # 別の海（日本海）は別のうねりとして出す
        dec = J.decide({nxt + timedelta(days=3): {"日本海西部": big_area("日本海西部")}}, nxt, state, CODES)
        self.assertEqual(dec.new["area"], "日本海西部")
        # 同じエリアでも3日離れた日は別のうねり
        later = self.RUN + timedelta(days=4)
        dec = J.decide({later + timedelta(days=3): {"湘南": big_area()}}, later, state, CODES)
        self.assertEqual(dec.new["day"], "2026-12-27")

    def test_others_are_not_alerted_again(self):
        first = J.decide(self.days(d3={"湘南": big_area("湘南"), "千葉北": big_area("千葉北", h=1.5)}), self.RUN, {"alerts": []}, CODES).new
        state = J.record({"alerts": []}, first, "proposed")
        nxt = self.RUN + timedelta(days=1)
        dec = J.decide({self.RUN + timedelta(days=3): {"千葉北": big_area("千葉北")}}, nxt, state, CODES)
        self.assertIsNone(dec.new)
        self.assertIn("ほかにも", dec.skipped[0]["reason"])

    def test_update_once_when_size_changes_a_lot(self):
        first = J.decide(self.days(d4={"湘南": big_area(h=1.2, per=11, base=0.45)}), self.RUN, {"alerts": []}, CODES).new
        self.assertEqual(J.size_label(first["max_surf"]), "オーバーヘッド")
        state = J.record({"alerts": []}, first, "proposed")
        nxt = self.RUN + timedelta(days=2)
        target = date.fromisoformat(first["day"])
        # 1段だけ小さくなった（まだ大きいうねり）→ 更新しない
        same = {target: {"湘南": big_area(h=1.0, per=11, base=0.3)}}
        self.assertEqual(J.decide(same, nxt, state, CODES).updates, [])
        # 2段小さくなった → 更新を1回
        small = J.evaluate_area([pd("s1", h=0.5, per=9, base=0.45), pd("s2", h=0.5, per=9, base=0.45)], 5)
        dec = J.decide({target: {"湘南": small}}, nxt, state, CODES)
        self.assertEqual(len(dec.updates), 1)
        up = dec.updates[0]
        self.assertTrue(up["is_update"])
        self.assertEqual(up["id"], "20261224-a07-u")
        self.assertEqual(up["update_of"], first["id"])
        state2 = J.record(state, up, "proposed")
        self.assertTrue(next(a for a in state2["alerts"] if a["id"] == first["id"])["updated"])
        self.assertEqual(J.decide({target: {"湘南": small}}, nxt, state2, CODES).updates, [])  # 2回目は出さない
        # 当日・前日以降は見直さない
        self.assertEqual(J.decide({target: {"湘南": small}}, target, state, CODES).updates, [])

    def test_record_does_not_mutate_and_prune(self):
        al = J.decide(self.days(d2={"湘南": big_area()}), self.RUN, {"alerts": []}, CODES).new
        st = {"alerts": []}
        st2 = J.record(st, al, "proposed", datetime(2026, 12, 20, tzinfo=timezone.utc))
        self.assertEqual(st, {"alerts": []})
        self.assertEqual(st2["alerts"][0]["status"], "proposed")
        self.assertEqual(J.prune(st2, date(2027, 3, 1))["alerts"], [])


def slot(day, hour, h, per, comp, daylight=True):
    return {"timestamp_jst": f"{day}T{hour:02d}:00:00+09:00", "is_daylight": daylight, "is_extended": False,
            "composite": comp, "htsgw_m": h, "perpw_s": per, "dirpw_deg": 180, "swell1_m": h, "wind_ms": 2,
            "wdir_deg": 0, "wind_label": "オフショア", "rank": "good"}


def dash_point(name, pid, day, h, per, comp, area="神奈川"):
    return {"point_name": name, "area": area, "name_en": pid, "tide_station": {"point_id": pid},
            "point_lat": 35.3, "point_lon": 139.4,
            "slots": [slot(day, hr, h, per, comp) for hr in range(7, 17)] + [slot(day, 3, h, per, 0.99, daylight=False)]}


class JudgeLiveTests(unittest.TestCase):
    def test_dashboard_to_alert(self):
        day = "2026-12-23"
        dash = {"run_base_utc": "2026-12-19T18:00:00+00:00", "scoring_version": 0.7, "points": [
            dash_point("鵠沼", "kugenuma", day, 1.6, 12.5, 0.72),
            dash_point("片瀬東浜海岸", "katase", day, 1.5, 12.5, 0.66),
            dash_point("マック前", "mac", day, 0.6, 12.5, 0.30),
        ]}
        hist = {"points": {pid: {"swell": {"height_m": 0.5}, "recent": {"days": 30}} for pid in ("kugenuma", "katase", "mac")}}
        dec, rd = J.judge(dash, hist, {"alerts": []}, today=date(2026, 12, 20))
        self.assertEqual(rd, date(2026, 12, 20))  # 夜の予報回（12/20 03時 JST）を 12/20 の判定で読む
        self.assertEqual(dec.new["area"], "湘南")
        self.assertEqual(dec.new["day"], day)
        self.assertEqual(dec.new["top"]["name"], "鵠沼")
        self.assertEqual(dec.new["top"]["best"], 72)  # 夜の 99 点（日中でない）は数えない
        self.assertEqual([p["name"] for p in dec.new["points"]], ["鵠沼", "片瀬東浜海岸"])
        # 予報回の日付ではなく判定した日から数える: 12/21 に読むと 12/23 は2日後
        dec2, rd2 = J.judge(dash, hist, {"alerts": []}, today=date(2026, 12, 21))
        self.assertEqual(dec2.new["lead"], 2)
        # ふだんの日数が足りない地点は判定しない
        thin = {"points": {pid: {"swell": {"height_m": 0.5}, "recent": {"days": 10}} for pid in ("kugenuma", "katase")}}
        self.assertIsNone(J.judge(dash, thin, {"alerts": []}, today=date(2026, 12, 20))[0].new)
        hourly = J.hourly_for(dash, "鵠沼", date.fromisoformat(day))
        self.assertEqual(len(hourly), 10)
        self.assertEqual(hourly[0]["score"], 72)

    def test_backtest_on_archive_docs(self):
        def doc(d, h, lead_h=None):
            pts = {}
            for pid, name in (("kugenuma", "鵠沼"), ("katase", "片瀬東浜海岸")):
                s = {"best_score": 70, "best_time": "08:00", "swell": {"height_m": h, "period_s": 12.0, "dir_label": "南"},
                     "at_best": {"htsgw_m": h, "perpw_s": 12.0, "wind_label": "オフ"}, "wind": {"label": "オフ"}}
                by = {}
                if lead_h is not None:
                    by = {str(n): {**s, "swell": {**s["swell"], "height_m": lead_h}, "at_best": {**s["at_best"], "htsgw_m": lead_h},
                                   "scoring_version": 0.7} for n in (1, 2, 3, 4)}
                pts[pid] = {"point_name": name, "area": "神奈川", "summary": s, "by_lead": by}
            return {"date": d.isoformat(), "points": pts}
        start = date(2026, 11, 1)
        docs = {(start + timedelta(days=i)).isoformat(): doc(start + timedelta(days=i), 0.5) for i in range(40)}
        big_day = start + timedelta(days=35)
        docs[big_day.isoformat()] = doc(big_day, 1.8, lead_h=1.8)
        J._BASE_CACHE.clear()
        alerts = J.backtest(docs, start + timedelta(days=30), start + timedelta(days=36))
        self.assertEqual([(a["area"], a["day"], a["lead"]) for a in alerts], [("湘南", big_day.isoformat(), 4)])


class ScriptTests(unittest.TestCase):
    def alert(self, **kw):
        ev = big_area("湘南", n=3)
        al = J._alert("湘南", date(2026, 12, 24), date(2026, 12, 20), ev, CODES, kind="big", others=["千葉北"])
        al.update(kw)
        return al

    def test_caption_shape(self):
        cap = SC.build_caption(self.alert())
        head = cap.split("\n", 1)[0]
        self.assertTrue(head.startswith(SC.HEAD))
        self.assertIn("12/24（木）湘南に南うねり", head)
        self.assertTrue(head.endswith("の予報"))
        self.assertIn("上級者向け", cap)
        self.assertIn("最新の予報は Wave Hack のアプリで", cap)
        self.assertIn("ほかにも 千葉北", cap)
        self.assertIn("#うねり速報", cap)
        self.assertLessEqual(len(cap), 2200)
        for ng in ("絶対", "確実", "必ず", "史上", "DM", "リンク", "wavehack.surf"):
            self.assertNotIn(ng, cap)

    def test_no_caution_for_moderate_size(self):
        al = self.alert(caution=False)
        self.assertNotIn("上級者向け", SC.build_caption(al))
        ep = SC.build_episode(al, [])
        self.assertNotIn("上級者", "".join(s["say"] for s in ep["scenes"]))

    def test_heads_differ_for_update_and_good(self):
        base = self.alert()
        up = dict(base, is_update=True, update_of=base["id"], reason="サイズが変わった", id=base["id"] + "-u")
        good = dict(base, kind="good")
        heads = {SC.head_line(x) for x in (base, up, good)}
        self.assertEqual(len(heads), 3)

    def test_episode_scenes_and_ending(self):
        ep = SC.build_episode(self.alert(), [{"t": "07:00", "surf": 2.9, "score": 70}, {"t": "08:00", "surf": 3.0, "score": 40}])
        kinds = [s["kind"] for s in ep["scenes"]]
        self.assertEqual(kinds, ["open", "detail", "list", "care", "next"])
        says = "".join(s["say"] for s in ep["scenes"])
        self.assertIn("予報", ep["scenes"][0]["say"])
        self.assertIn("保存", ep["scenes"][-1]["say"])
        for ng in ("リンク", "DM", "プロフィール", "絶対"):
            self.assertNotIn(ng, says)
        self.assertEqual([x["hl"] for x in ep["alert"]["hourly"]], [True, False])  # 55点以上だけ強調
        self.assertEqual(ep["readings"]["12月24日"], "12がつにじゅうよっか")

    def test_slack_blocks(self):
        al = self.alert()
        text, blocks = SC.card_blocks(al, dry_run=True)
        self.assertIn("投稿はしない", text)
        self.assertIn("湘南0", text)  # 判定の根拠に地点名・数字
        self.assertRegex(text, r"周期12\.0秒")
        self.assertFalse(any(b["type"] == "actions" for b in blocks))
        dtext, dblocks = SC.decision_blocks(al, SC.build_caption(al), "12/23 21:00")
        acts = [b for b in dblocks if b["type"] == "actions"][0]["elements"]
        self.assertEqual([a["action_id"] for a in acts], ["swell_publish", "swell_skip"])
        self.assertTrue(all(a["value"] == al["id"] for a in acts))
        self.assertNotRegex(dtext, r"#うねり速報")  # Slack の表示では # の後に幅なし空白

    def test_alert_id_shape_matches_api(self):
        pat = re.compile(r"^\d{8}-a\d{2}(-u)?$")  # wavehack-api の lib/swell-alerts.ts と同じ
        self.assertRegex(self.alert()["id"], pat)
        self.assertRegex(J.alert_id(date(2026, 1, 2), "14", update=True), pat)


class StateTests(unittest.TestCase):
    def test_deadline_is_day_before_evening(self):
        import importlib
        job = importlib.import_module("swell_job")
        al = {"day": "2026-12-24"}
        self.assertEqual(job.deadline_of(al), datetime(2026, 12, 23, 21, tzinfo=JST))
        self.assertEqual(job.state_key("dry_run"), "swell-alerts/state-dry.json")
        self.assertEqual(job.state_key("live"), "swell-alerts/state.json")
        self.assertTrue(job.ID_RE.match("20261224-a07-u"))
        self.assertFalse(job.ID_RE.match("20261224-a07;rm"))


if __name__ == "__main__":
    unittest.main()
