"""紹介リールの選び方（promo/post_promo.py）と、キャプション取得のページ送り（reel/publish_reels.IG）"""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "promo"))
sys.path.insert(0, str(ROOT / "reel"))

import post_promo  # noqa: E402
from publish_reels import IG  # noqa: E402


class DueTest(unittest.TestCase):
    def test_date_only(self):
        self.assertTrue(post_promo.due({"date": "2026-12-04"}, "2026-12-04"))
        self.assertFalse(post_promo.due({"date": "2026-12-04"}, "2026-12-05"))

    def test_after_app_version_window(self):
        p = {"date": "2026-11-30", "after_app_version": "1.9.2"}
        with mock.patch.object(post_promo, "live_app_version", return_value=(1, 9, 3)):
            self.assertFalse(post_promo.due(p, "2026-11-29"))
            self.assertTrue(post_promo.due(p, "2026-11-30"))
            self.assertTrue(post_promo.due(p, "2026-12-30"))  # 30日目まで
            self.assertFalse(post_promo.due(p, "2026-12-31"))
        with mock.patch.object(post_promo, "live_app_version", return_value=(1, 9, 1)):
            self.assertFalse(post_promo.due(p, "2026-12-01"))

    def test_done_is_never_due(self):
        p = {"date": "2026-11-30", "after_app_version": "1.9.2", "done": True}
        with mock.patch.object(post_promo, "live_app_version", return_value=(1, 9, 3)):
            self.assertFalse(post_promo.due(p, "2026-12-09"))
        self.assertFalse(post_promo.due({"date": "2026-12-04", "done": True}, "2026-12-04"))

    def test_schedule_marks_finished_reels_done(self):
        import json
        posts = json.loads((ROOT / "promo" / "schedule.json").read_text(encoding="utf-8"))["posts"]
        for v in ("partner-recruit-reel.mp4", "wave-report-reel-v2.mp4"):
            self.assertTrue(next(p for p in posts if p["video"] == v).get("done"), v)

    def test_lookback_covers_a_month(self):
        self.assertGreaterEqual(post_promo.POSTED_LOOKBACK, 200)


class RecentCaptionsTest(unittest.TestCase):
    def test_follows_paging(self):
        with mock.patch.dict(os.environ, {"IG_USER_ID": "1", "IG_ACCESS_TOKEN": "t"}):
            ig = IG()
        pages = [
            {"data": [{"caption": f"a{i}"} for i in range(100)], "paging": {"next": "N1"}},
            {"data": [{"caption": f"b{i}"} for i in range(100)], "paging": {"next": "N2"}},
            {"data": [{"caption": "c0"}, {}]},
        ]
        calls = []
        with mock.patch.object(IG, "_req", side_effect=lambda m, u, *a, **k: (calls.append(u), pages[len(calls) - 1])[1]):
            out = ig.recent_captions(300)
        self.assertEqual(len(out), 202)
        self.assertEqual(out[-1], "")
        self.assertIn("limit=100", calls[0])
        self.assertEqual(calls[1:], ["N1", "N2"])

    def test_small_limit_single_page(self):
        with mock.patch.dict(os.environ, {"IG_USER_ID": "1", "IG_ACCESS_TOKEN": "t"}):
            ig = IG()
        with mock.patch.object(IG, "_req", return_value={"data": [{"caption": "x"}] * 10, "paging": {"next": "N"}}) as r:
            self.assertEqual(len(ig.recent_captions(10)), 10)
        self.assertEqual(r.call_count, 1)


if __name__ == "__main__":
    unittest.main()
