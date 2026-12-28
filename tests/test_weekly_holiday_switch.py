"""木曜の週末リールを連休版に切り替える週の判定（holiday_alert/weekly_switch.py・holidays.json が正本）。

  python3 -m unittest tests.test_weekly_holiday_switch -v
R2・Slack には何も送らない。
"""
import copy
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "holiday_alert"))

import holiday_judge as H  # noqa: E402
import weekly_switch as WS  # noqa: E402


def sat_after(thursday: date) -> date:
    return thursday + timedelta(days=2)


class WeeklyHolidaySwitchTest(unittest.TestCase):
    def setUp(self):
        self.cfg = H.load_config()

    def test_new_year_thursday_stops(self):
        # 12/31（木）の週末リールは 1/2・1/3 を予想する。乗り初め版（days 1/1〜1/3）と重なるので止まる
        thu = date(2026, 12, 31)
        self.assertEqual(thu.weekday(), 3)
        self.assertEqual(WS.switch_keys(sat_after(thu), self.cfg), ["norizome-2027"])

    def test_coming_of_age_thursday_stops_and_publishes_on_thursday(self):
        thu = date(2027, 1, 7)
        self.assertEqual(thu.weekday(), 3)
        self.assertEqual(WS.switch_keys(sat_after(thu), self.cfg), ["seijin-2027"])
        # 重なる週の連休版は木曜にカードを出す
        self.assertEqual([e["key"] for e in H.editions_for(self.cfg, thu)], ["seijin-2027"])

    def test_overlapping_editions_publish_on_or_before_thursday(self):
        # 重なる週の版は、その週の木曜までにカードが出る（年末年始の 1/1 版は 12/31 の初日の出版と同じ週）
        for thu in (date(2026, 12, 31), date(2027, 1, 7)):
            for e in H.weekend_switch(self.cfg, sat_after(thu)):
                self.assertLessEqual(date.fromisoformat(e["publish"]) - thu, timedelta(days=1), e["key"])

    def test_ordinary_thursday_posts(self):
        self.assertEqual(WS.switch_keys(sat_after(date(2027, 1, 14)), self.cfg), [])
        self.assertEqual(WS.switch_keys(sat_after(date(2026, 12, 24)), self.cfg), [])

    def test_disabled_edition_does_not_stop(self):
        cfg = copy.deepcopy(self.cfg)
        for e in cfg["editions"]:
            e["enabled"] = False
        self.assertEqual(WS.switch_keys(sat_after(date(2026, 12, 31)), cfg), [])
        self.assertEqual(WS.switch_keys(sat_after(date(2027, 1, 7)), cfg), [])

    def test_config_still_valid(self):
        self.assertEqual(H.validate_config(self.cfg), [])

    def test_message_and_marker(self):
        sat = date(2027, 1, 9)
        msg = WS.message(sat, self.cfg)
        self.assertIn("1/9〜1/10", msg)
        self.assertIn("seijin-2027", msg)
        self.assertIn("1/7 にカード", msg)
        self.assertEqual(WS.marker_key(sat), "holiday-reels/weekly-switch-20270109.json")


if __name__ == "__main__":
    unittest.main()
