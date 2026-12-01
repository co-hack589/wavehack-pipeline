"""毎朝の Threads テキスト投稿（social/threads_daily.py）のテスト。Threads API・Slack はモック（本番には何も送らない）。

  python3 -m unittest tests.test_threads_daily -v
"""
import contextlib
import io
import os
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "social"))
import threads_daily as D  # noqa: E402

JST = timezone(timedelta(hours=9))
DAY = date(2026, 12, 1)
ENV = {"THREADS_ACCESS_TOKEN": "tok", "THREADS_DAILY_ENABLED": "true"}


def slot(hour, comp, day=DAY, h=1.0, per=10.0, wind="オフショア", ms=3.0, daylight=True, ext=False):
    return {"timestamp_jst": f"{day.isoformat()}T{hour:02d}:00:00+09:00", "composite": comp, "htsgw_m": h,
            "perpw_s": per, "wind_label": wind, "wind_ms": ms, "is_daylight": daylight, "is_extended": ext}


def point(name, area, comps, grid=None, **kw):
    """comps: {時: composite}"""
    return {"point_name": name, "area": area, "grid_lat": (grid or (name,))[0], "grid_lon": 0,
            "slots": [slot(hr, c, **kw) for hr, c in comps.items()]}


def dash(points, run="2026-11-30T12:00:00+00:00"):
    return {"run_base_utc": run, "generated_at": "2026-11-30T17:00:00+00:00", "points": points}


class FakeThreads:
    heads: set = set()
    published: list = []
    fail = 0

    def __init__(self, token=None):
        pass

    def recent_heads(self, limit=50):
        return set(FakeThreads.heads)

    def publish_text(self, text, topic_tag=""):
        if FakeThreads.fail:
            FakeThreads.fail -= 1
            raise D.T.ThreadsError(500, "boom")
        FakeThreads.published.append((text, topic_tag))
        return "123"


def quiet(fn, *a, **kw):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        r = fn(*a, **kw)
    return r, buf.getvalue()


class SizeAndWordsTests(unittest.TestCase):
    def test_wave_size_matches_app(self):
        # wave-size.ts: 1.2m・10秒 → 約1.8m → オーバーヘッド、0.5m・6秒 → 約0.4m → スネ・ヒザ
        self.assertEqual(D.wave_size_label(1.2, 10), "オーバーヘッド")
        self.assertEqual(D.wave_size_label(0.5, 6), "スネ・ヒザ")
        self.assertEqual(D.wave_size_label(0.8, 8), "モモ・コシ")    # 0.84 → 80cm
        self.assertEqual(D.wave_size_label(1.0, 9), "カタ・アタマ")  # 1.275 → 表示 1.3m → 130cm はカタ（表示値で区分）
        self.assertEqual(D.wave_size_label(1.0, 8), "ハラ・ムネ")
        self.assertEqual(D.wave_size_label(1.0, None), "ハラ・ムネ")

    def test_time_band(self):
        self.assertEqual(D.time_band(7, 9), "朝（7〜9時）")
        self.assertEqual(D.time_band(8, 8), "朝（8時ごろ）")
        self.assertEqual(D.time_band(11, 13), "昼（11〜13時）")
        self.assertEqual(D.time_band(15, 17), "夕方（15〜17時）")
        self.assertEqual(D.time_band(7, 12), "朝〜昼（7〜12時）")
        self.assertEqual(D.time_band(12, 16), "昼〜夕方（12〜16時）")
        self.assertEqual(D.time_band(7, 17), "一日中")

    def test_wind_word_only_when_data_says(self):
        self.assertEqual(D.wind_word({"wind_label": "オフショア", "wind_ms": 3}), "オフショア")
        self.assertEqual(D.wind_word({"wind_label": "サイドオフ", "wind_ms": 9}), "サイドオフ強め")
        self.assertEqual(D.wind_word({"wind_label": "オンショア", "wind_ms": 1.5}), "風弱め")
        self.assertEqual(D.wind_word({"wind_label": "オンショア", "wind_ms": 5}), "")

    def test_area_label(self):
        self.assertEqual(D.area_label("東京(伊豆諸島)"), "伊豆諸島")
        self.assertEqual(D.area_label("千葉"), "千葉")


class SelectTests(unittest.TestCase):
    def test_point_day_uses_daylight_non_extended_and_good_run(self):
        p = point("A", "千葉", {6: 0.9, 7: 0.70, 8: 0.80, 9: 0.78, 10: 0.60, 11: 0.79})
        p["slots"][0]["is_daylight"] = False  # 6時は暗い → 使わない
        p["slots"].append(slot(12, 0.99, ext=True))  # 参考値は使わない
        p["slots"].append(slot(9, 0.99, day=DAY + timedelta(days=1)))  # 別の日
        r = D.point_day(p, DAY)
        self.assertEqual(r["score"], 80)
        self.assertEqual(r["band"], "朝（8〜9時）")  # 11時の79は10時で途切れるので含めない

    def test_threshold_grouping_and_limits(self):
        pts = [point(f"新島{i}", "東京(伊豆諸島)", {8: 0.80}, grid=("ni",)) for i in range(5)]
        pts += [point(f"千葉{i}", "千葉", {8: 0.90 - i * 0.01}) for i in range(4)]
        pts += [point(f"茨城{i}", "茨城", {8: 0.76 + i * 0.001}) for i in range(1)]
        pts += [point("低い", "宮崎", {8: 0.50})]
        rows = D.rank(dash(pts), DAY)
        groups, fb = D.pick(rows)
        self.assertFalse(fb)
        labels = [D.names(g) for g in groups]
        self.assertEqual(labels[:2], ["千葉0", "千葉1"])  # 1県2行まで
        self.assertIn("新島0ほか4地点", labels)          # 同じ格子・同じ点は1行
        self.assertNotIn("低い", labels)
        self.assertLessEqual(len(groups), D.MAX_LINES)

    def test_fallback_top3_when_none_reach_threshold(self):
        pts = [point(n, a, {9: c}, h=0.3, per=7) for n, a, c in
               (("A", "千葉", 0.60), ("B", "宮崎", 0.55), ("C", "静岡", 0.50), ("E", "福岡", 0.40))]
        text = D.compose(DAY, D.rank(dash(pts), DAY))
        self.assertTrue(text.startswith("12/1(火) 今日の波 全国的に小さめ"))
        self.assertIn("千葉 A 60点", text)
        self.assertIn("静岡 C 50点", text)
        self.assertNotIn("福岡", text)

    def test_compose_head_length_no_link(self):
        pts = [point(f"P{i}", f"県{i}", {7: 0.95, 8: 0.95, 9: 0.9}) for i in range(20)]
        text = D.compose(DAY, D.rank(dash(pts), DAY))
        self.assertEqual(D.T.first_line(text), "12/1(火) 今日の波が良さそうなポイント")
        self.assertIn("75点以上は20地点", text)
        self.assertLessEqual(D.T.tlen(text), 500)
        self.assertNotIn("http", text)
        self.assertNotIn("#", text)
        self.assertTrue(D.already_posted({D.T.first_line(text)}, DAY))
        self.assertFalse(D.already_posted({D.T.first_line(text)}, DAY + timedelta(days=1)))


class RunTests(unittest.TestCase):
    def setUp(self):
        FakeThreads.heads, FakeThreads.published, FakeThreads.fail = set(), [], 0
        self.notes = []
        self.patches = [patch.object(D.T, "Threads", FakeThreads),
                        patch.object(D.slack_files, "notify", lambda t, **k: self.notes.append(t) or True),
                        patch.dict(os.environ, ENV)]
        for p in self.patches:
            p.start()
        self.dash = dash([point("A", "千葉", {8: 0.85})])

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def go(self, hm="06:05", d=None, last=False, sleeps=None):
        h, m = map(int, hm.split(":"))
        now = datetime(DAY.year, DAY.month, DAY.day, h, m, tzinfo=JST)
        return quiet(D.run, d or self.dash, now, False, "06:00", "10:00", last,
                     sleep=(sleeps.append if sleeps is not None else lambda s: None))

    def test_posts_with_topic_tag(self):
        self.go()
        self.assertEqual(len(FakeThreads.published), 1)
        text, tag = FakeThreads.published[0]
        self.assertEqual(tag, "サーフィン")
        self.assertIn("千葉 A 85点", text)

    def test_waits_until_not_before(self):
        sleeps = []
        self.go("05:17", sleeps=sleeps)
        self.assertEqual(sleeps, [43 * 60])
        self.assertEqual(len(FakeThreads.published), 1)

    def test_skip_after_deadline(self):
        self.go("10:01")
        self.assertEqual(FakeThreads.published, [])

    def test_skip_when_already_posted(self):
        FakeThreads.heads = {"12/1(火) 今日の波が良さそうなポイント"}
        self.go()
        self.assertEqual(FakeThreads.published, [])

    def test_disabled_does_not_post(self):
        with patch.dict(os.environ, {"THREADS_DAILY_ENABLED": "false"}):
            self.go()
        self.assertEqual(FakeThreads.published, [])

    def test_stale_data_waits_and_notifies_only_on_last_try(self):
        old = dash(self.dash["points"], run="2026-11-29T18:00:00+00:00")  # 前日 03時 JST 発表回 → 古い
        self.go(d=old)
        self.assertEqual((FakeThreads.published, self.notes), ([], []))
        self.go(d=old, last=True)
        self.assertEqual(FakeThreads.published, [])
        self.assertEqual(len(self.notes), 1)
        self.assertIn("古い", self.notes[0])

    def test_fresh_boundary(self):
        self.assertTrue(D.is_fresh(dash([], run="2026-11-30T06:00:00+00:00"), DAY)[0])   # 前日 15時 JST
        self.assertTrue(D.is_fresh(dash([], run="2026-11-30T00:00:00+00:00"), DAY)[0])   # 前日 09時 JST（夜の更新が遅れた朝用に可）
        self.assertFalse(D.is_fresh(dash([], run="2026-11-29T18:00:00+00:00"), DAY)[0])  # 前日 03時 JST

    def test_retry_once_then_notify(self):
        FakeThreads.fail = 1
        with patch.object(D.time, "sleep"):
            self.go()
        self.assertEqual(len(FakeThreads.published), 1)
        self.assertEqual(self.notes, [])
        FakeThreads.published, FakeThreads.fail = [], 2
        with patch.object(D.time, "sleep"):
            r, _ = self.go()
        self.assertEqual(r, 0)
        self.assertEqual(FakeThreads.published, [])
        self.assertEqual(len(self.notes), 1)

    def test_dry_run_never_posts(self):
        with patch.dict(os.environ, {"THREADS_DAILY_ENABLED": "true"}):
            now = datetime(2026, 12, 1, 12, 0, tzinfo=JST)
            r, out = quiet(D.run, self.dash, now, True, "06:00", "10:00", False, sample_days=2)
        self.assertEqual(FakeThreads.published, [])
        self.assertIn("12/1(火) 今日の波", out)
        self.assertIn("12/2(水) 今日の波", out)


class PublishTextTests(unittest.TestCase):
    def test_publish_text_sends_text_and_topic_tag(self):
        calls = []

        def fake_req(self, method, path, params=None, retry=True, timeout=120):
            calls.append((method, path, params))
            if path == "me/threads":
                return {"id": "c1"}
            if method == "GET":
                return {"status": "FINISHED"}
            return {"id": "p1"}

        with patch.object(D.T.Threads, "_req", fake_req):
            pid = D.T.Threads("tok").publish_text("本文", "サーフィン")
        self.assertEqual(pid, "p1")
        self.assertEqual(calls[0][2], {"media_type": "TEXT", "text": "本文", "topic_tag": "サーフィン"})
        self.assertEqual(calls[-1][:2], ("POST", "me/threads_publish"))


if __name__ == "__main__":
    unittest.main()
