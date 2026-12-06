"""月曜の平日版の「今週の流れ」と「ほかにおすすめの日」（reel/weekday_trend.py）のテスト。

  uv run --extra social python -m unittest tests.test_weekday_trend -v
"""
import sys
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "reel"))
sys.path.insert(0, str(ROOT / "tests"))
import build_reel_data as B  # noqa: E402
import narration_scenes as N  # noqa: E402
import publish_reels as PR  # noqa: E402
import reel_mode as RM  # noqa: E402
import weekday_trend as WT  # noqa: E402
from test_weekday_reel import AREA_NAMES, dashboard  # noqa: E402

KEYS = ["tue", "wed", "thu", "fri"]
DJ = RM.DAYJ


def st(sizes, winds=(3, 3, 3, 3), swells=("東", "東", "東", "東"), pers=(8, 8, 8, 8), scores=(40, 40, 40, 40)):
    return {k: {"size": sizes[i], "label": WT._size_short(sizes[i]), "score": scores[i], "wind": winds[i],
                "swell": swells[i], "per": pers[i]} for i, k in enumerate(KEYS)}


class SizeSentenceTests(unittest.TestCase):
    def test_rising(self):
        s = st([0.6, 0.9, 1.1, 1.6])
        self.assertEqual(WT.size_sentence(s, KEYS, DJ), "火曜（モモ・コシ）から上がって、金曜がいちばん大きい（カタ・アタマ）")
        self.assertEqual(WT.size_sentence(s, KEYS, DJ, spoken=True), "火曜から上がって、金曜は肩から頭くらい")

    def test_falling(self):
        s = st([1.6, 1.2, 0.9, 0.6])
        self.assertEqual(WT.size_sentence(s, KEYS, DJ), "火曜がいちばん大きく（カタ・アタマ）、金曜にかけて下がる（モモ・コシ）")

    def test_peak_middle(self):
        self.assertEqual(WT.size_sentence(st([0.6, 1.4, 0.8, 0.7]), KEYS, DJ), "水曜がピーク（カタ・アタマ）、前後は小さめ")

    def test_dip_then_max(self):
        self.assertEqual(WT.size_sentence(st([1.0, 0.6, 1.0, 1.2]), KEYS, DJ),
                         "水曜にいったん下がり（モモ・コシ）、金曜がいちばん大きい（ハラ・ムネ）")

    def test_first_max_middle_min(self):
        self.assertEqual(WT.size_sentence(st([1.2, 0.6, 0.9, 1.0]), KEYS, DJ),
                         "火曜がいちばん大きく（ハラ・ムネ）、水曜がいちばん小さい（モモ・コシ）")

    def test_two_peaks(self):
        s = st([2.0, 1.1, 2.1, 1.6])
        self.assertEqual(WT.size_sentence(s, KEYS, DJ), "火曜・木曜が大きく（オーバーヘッド）、水曜がいちばん小さい（ハラ・ムネ）")
        self.assertEqual(WT.size_sentence(s, KEYS, DJ, spoken=True), "火曜と木曜が大きく頭オーバー、水曜はいったん小さくなる")

    def test_flat(self):
        self.assertEqual(WT.size_sentence(st([1.0, 1.1, 1.05, 1.0]), KEYS, DJ), "火〜金はずっとハラ・ムネで、大きな変化はなし")
        # 差は 0.3m あっても区分が同じなら「変化なし」
        self.assertEqual(WT.size_sentence(st([0.5, 0.6, 0.8, 0.8]), KEYS, DJ), "火〜金はずっとモモ・コシで、大きな変化はなし")
        self.assertEqual(WT.size_sentence(st([1.0, 1.1, 1.05, 1.0]), KEYS, DJ, spoken=True), "火曜から金曜まで、ずっと腹から胸くらいで、大きな変化はなし")


class SecondSentenceTests(unittest.TestCase):
    def test_wind_up(self):
        self.assertEqual(WT.second_sentence(st([1] * 4, winds=(2, 3, 6, 9)), KEYS, DJ), "木曜から風が強まる（6m/s前後）")

    def test_wind_up_needs_strong(self):
        # 2.5m/s 以上強まっても 5m/s 未満なら言わない
        self.assertIsNone(WT.second_sentence(st([1] * 4, winds=(1, 4, 4, 4)), KEYS, DJ))

    def test_wind_one_day(self):
        # 水曜だけ強く、後で戻る → 「強まる」とは言わず「水曜は風が強め」
        self.assertEqual(WT.second_sentence(st([1] * 4, winds=(6, 10, 7, 5)), KEYS, DJ), "水曜は風が強め（10m/s前後）")

    def test_wind_down(self):
        self.assertEqual(WT.second_sentence(st([1] * 4, winds=(9, 8, 5, 4)), KEYS, DJ), "木曜から風が弱まる")

    def test_swell_dir_then_period(self):
        self.assertEqual(WT.second_sentence(st([1] * 4, swells=("南", "南", "東", "東")), KEYS, DJ), "うねりの向きは南から東に変わる")
        self.assertEqual(WT.second_sentence(st([1] * 4, pers=(7, 8, 9, 11)), KEYS, DJ), "うねりの周期が長くなる（7秒→11秒）")

    def test_wind_has_priority(self):
        s = st([1] * 4, winds=(2, 6, 6, 6), swells=("南", "南", "東", "東"))
        self.assertEqual(WT.second_sentence(s, KEYS, DJ), "水曜から風が強まる（6m/s前後）")

    def test_score_sentence(self):
        self.assertEqual(WT.score_sentence(st([1] * 4, scores=(60, 40, 70, 30)), KEYS, DJ), "SCORE 55以上は火・木")
        self.assertEqual(WT.score_sentence(st([1] * 4, scores=(20, 40, 35, 30)), KEYS, DJ), "SCORE 55以上の日はなし（最高は水曜の40）")


class AlsoDaysTests(unittest.TestCase):
    def picks(self, scores):
        return {k: {"t": "07:00", "score": scores[i], "morning": True} for i, k in enumerate(KEYS)}

    def test_rules(self):
        # ベスト 80（金）。火 55 は55以上、水 72 は差8で 45以上、木 69 は差11で55以上 → 火・水・木
        self.assertEqual(WT.also_days(self.picks([55, 72, 69, 80]), KEYS, "fri"), ["tue", "wed", "thu"])
        # ベスト 50。46 は差4・45以上 → 入る。44 は差6でも45未満 → 入らない
        self.assertEqual(WT.also_days(self.picks([46, 44, 30, 50]), KEYS, "fri"), ["tue"])
        # 低い週は何も出さない
        self.assertEqual(WT.also_days(self.picks([20, 25, 30, 34]), KEYS, "fri"), [])

    def test_when_words(self):
        self.assertEqual(WT.when_words("wed", {"t": "07:00", "morning": True}, DJ, spoken=True), "水曜の朝")
        self.assertEqual(WT.when_words("thu", {"t": "13:00", "morning": False}, DJ, spoken=True), "木曜の午後1時ごろ")
        self.assertEqual(WT.when_words("thu", {"t": "13:00", "morning": False}, DJ), "木曜 13時〜")
        self.assertEqual(WT.when_words("wed", {"t": "07:00", "morning": True}, DJ), "水曜 朝7時〜")


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.wd = B.build(dashboard(date(2026, 12, 7), 6), AREA_NAMES, date(2026, 12, 8), RM.WEEKDAY)
        self.P = self.wd["points"][0]

    def test_data(self):
        self.assertEqual(set(self.P["trend"]["days"]), set(KEYS))
        self.assertTrue(1 <= len([x for x in self.P["trend"]["lines"] if x]) <= 2)
        # テストの dashboard: 木曜の昼が 90 点でベスト、ほかの日は朝 60 点 → 55以上なので3日とも「この日もいい」
        self.assertEqual(self.P["also"], ["tue", "wed", "fri"])

    def test_narration_and_caption(self):
        lines = N.lines(self.P)
        self.assertIn("火曜、水曜、金曜もおすすめです。", lines[0])
        self.assertEqual(lines[1], self.P["trend"]["say"])
        self.assertNotIn("（", lines[1])  # 読み上げに括弧を入れない
        cap = PR.caption(self.wd, self.P)
        self.assertIn("\n今週の流れ: ", cap)
        self.assertIn("\nほかにおすすめの日: 火曜 朝7時〜（SCORE 60）、水曜 朝7時〜（SCORE 60）、金曜 朝7時〜（SCORE 60）", cap)

    def test_one_also_day_reads_time(self):
        P = dict(self.P, also=["wed"])
        self.assertIn("水曜の朝もおすすめです。", N.lines(P)[0])

    def test_weekend_untouched(self):
        we = B.build(dashboard(date(2026, 12, 11), 4), AREA_NAMES, date(2026, 12, 12))
        P = we["points"][0]
        self.assertNotIn("trend", P)
        self.assertNotIn("also", P)
        self.assertEqual(len(N.lines(P)), 3)
        cap = PR.caption(we, P)
        self.assertNotIn("今週の流れ", cap)
        self.assertNotIn("ほかにおすすめ", cap)


if __name__ == "__main__":
    unittest.main()
