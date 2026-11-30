"""週末の波予想の Threads テキスト投稿（social/threads_weekly.py）のテスト。Threads API・Slack はモック。

  python3 -m unittest tests.test_threads_weekly -v
"""
import contextlib
import io
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "social"))
sys.path.insert(0, str(ROOT / "reel"))
import threads_weekly as W  # noqa: E402
import publish_reels  # noqa: E402

JST = timezone(timedelta(hours=9))
ENV = {"THREADS_ACCESS_TOKEN": "tok", "THREADS_WEEKLY_TEXT_ENABLED": "true"}


def sl(t, score, h=1.0, per=9.0):
    return {"t": t, "score": score, "h": h, "per": per, "swell": "東", "wind": "オフショア", "wms": 3.2}


def pt(name, group, sat, sun, members=None):
    return {"name": name, "group": group, "days": {"sat": sat, "sun": sun},
            "members": members if members is not None else [{"name": "a", "sat": 60, "sun": 40}, {"name": "b", "sat": 50, "sun": 30}]}


def data(n=9):
    pts = [pt(f"P{i}", f"G{i}", [sl("08:00", 70 - i, 1.0), sl("14:00", 60)], [sl("10:00", 50, 0.5, 7)]) for i in range(n)]
    return {"saturday": "2026-12-05", "sunday": "2026-12-06", "period": "12/5 – 12/6", "points": pts}


class FakeThreads:
    posts: list = []   # [{text, timestamp}]
    published: list = []
    fail = 0
    t = [None]

    def __init__(self, token=None):
        pass

    def recent_posts(self, limit=50):
        return list(FakeThreads.posts)

    def recent_heads(self, limit=50):
        return {W.T.first_line(p["text"]) for p in FakeThreads.posts}

    def publish_text(self, text, topic_tag=""):
        if FakeThreads.fail:
            FakeThreads.fail -= 1
            raise W.T.ThreadsError(500, "boom")
        FakeThreads.published.append((text, topic_tag))
        FakeThreads.posts.append({"text": text, "timestamp": FakeThreads.t[0].strftime("%Y-%m-%dT%H:%M:%S%z")})
        return str(len(FakeThreads.published))


class Clock:
    def __init__(self, start):
        self.now = start
        FakeThreads.t[0] = start

    def __call__(self):
        return self.now

    def sleep(self, sec):
        self.now += timedelta(seconds=sec)
        FakeThreads.t[0] = self.now


def quiet(fn, *a, **kw):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        r = fn(*a, **kw)
    return r, buf.getvalue()


class ComposeTests(unittest.TestCase):
    def test_text_is_plain_forecast_table(self):
        d = data()
        text = W.compose(d, d["points"][0], 0)
        self.assertEqual(text.split("\n")[:5], [
            "週末の波予報｜P0（G0）12/5-6",
            "",
            "土曜　肩〜頭（約1.3m）　スコア70",      # size_words / surf_m（リールと同じ）
            "日曜　もも〜腰（約0.5m）　スコア50",
            "うねり 東・周期9秒　風 3m/s オフショア",
        ])
        self.assertIn("狙うなら土曜の朝（8時ごろ）。", text)
        self.assertIn("G0エリアだと2地点中1地点がおすすめ（土曜）。", text)  # 日中平均55以上（リールと同じ）
        self.assertNotIn("http", text)
        self.assertNotIn("#", text)
        for w in ("みんな", "皆さん", "保存", "フォロー", "100点満点", "いちばん", "穏やか"):
            self.assertNotIn(w, text)
        self.assertLessEqual(W.T.tlen(text), 500)

    def test_low_score_has_no_recommendation(self):
        d = data(1)
        P = pt("X", "宮崎", [sl("12:00", 40, 0.6)], [sl("15:00", 45, 0.7)], members=[{"name": "a", "sat": 20, "sun": 30}])
        text = W.compose(d, P)
        self.assertIn("日曜　腹〜胸（約0.9m）　スコア45", text)
        self.assertNotIn("狙うなら", text)
        self.assertNotIn("強め", text)
        self.assertNotIn("エリア", text)  # おすすめ地点が無いときはエリアの行を出さない

    def test_low_score_strong_wind_fact(self):
        d = data(1)
        strong = lambda t, sc: {**sl(t, sc), "wms": 9.0}  # noqa: E731
        P = pt("X", "千葉北", [strong("09:00", 30)], [strong("15:00", 20)], members=[])
        self.assertTrue(W.compose(d, P).endswith("土日とも風が強め。"))

    def test_band(self):
        self.assertEqual(W.band("07:00"), "朝（7時ごろ）")
        self.assertEqual(W.band("12:00"), "昼（12時ごろ）")
        self.assertEqual(W.band("16:00"), "夕方（16時ごろ）")

    def test_period_across_months(self):
        self.assertEqual(W.period({"saturday": "2027-01-30", "sunday": "2027-01-31"}), "1/30-31")
        self.assertEqual(W.period({"saturday": "2026-10-31", "sunday": "2026-11-01"}), "10/31-11/1")

    def test_best_matches_reel_caption(self):
        d = data()
        for P in d["points"]:
            key, s, _ = W.best(P)
            cap = publish_reels.caption(d, P)
            self.assertIn(f"SCORE {s['score']}", cap)
            self.assertIn(f"スコア{s['score']}", W.compose(d, P))

    def test_light_closer_only_sometimes(self):
        d = data()
        ends = [t.rsplit("\n", 1)[-1] for _, t in W.texts(d)]
        closers = [e for e in ends if e in W.CLOSERS]
        self.assertEqual(len(closers), 2)  # 9本中2本だけ
        self.assertEqual(len(set(closers)), 2)

    def test_heads_unique(self):
        d = data()
        heads = {W.T.first_line(t) for _, t in W.texts(d)}
        self.assertEqual(len(heads), 9)


class RunTests(unittest.TestCase):
    def setUp(self):
        FakeThreads.posts, FakeThreads.published, FakeThreads.fail = [], [], 0
        self.notes = []
        self.outputs = []
        self.patches = [patch.object(W.T, "Threads", FakeThreads),
                        patch.object(W.slack_files, "notify", lambda t, **k: self.notes.append(t) or True),
                        patch.object(W, "gh_output", lambda k, v: self.outputs.append((k, v))),
                        patch.dict(os.environ, ENV)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def go(self, start, budget=19800, **kw):
        c = Clock(start)
        r, out = quiet(W.run, data(), budget=budget, clock=c, sleep=c.sleep, retry_after=60, **kw)
        return c, out

    def times(self):
        return [p["timestamp"][11:16] for p in FakeThreads.posts]

    def test_posts_9_from_17_every_40min_with_topic_tag(self):
        self.go(datetime(2026, 12, 3, 15, 0, tzinfo=JST), budget=12 * 3600)
        self.assertEqual(len(FakeThreads.published), 9)
        self.assertTrue(all(tag == "サーフィン" for _, tag in FakeThreads.published))
        self.assertEqual(self.times(), ["17:00", "17:40", "18:20", "19:00", "19:40", "20:20", "21:00", "21:40", "22:20"])
        self.assertEqual(self.outputs[-1], ("more", "false"))

    def test_budget_hands_over_to_next_job_and_resumes(self):
        # 1つ目のジョブ: 09:30 起動・5.5時間 → 何も出さず次へ
        self.go(datetime(2026, 12, 3, 9, 30, tzinfo=JST))
        self.assertEqual(FakeThreads.published, [])
        self.assertEqual(self.outputs[-1], ("more", "true"))
        # 2つ目: 15:00 起動 → 17:00〜20:20 の 6本、残りは次へ
        self.go(datetime(2026, 12, 3, 15, 0, tzinfo=JST))
        self.assertEqual(len(FakeThreads.published), 6)
        self.assertEqual(self.outputs[-1], ("more", "true"))
        # 3つ目: 続きから（投稿済みは出さない・前の投稿から40分あける）
        self.go(datetime(2026, 12, 3, 20, 31, tzinfo=JST), last_job=True)
        self.assertEqual(len(FakeThreads.published), 9)
        self.assertEqual(len({W.T.first_line(t) for t, _ in FakeThreads.published}), 9)
        self.assertEqual(self.times()[6:], ["21:00", "21:40", "22:20"])
        self.assertEqual(self.notes, [])

    def test_late_data_starts_immediately_then_spaced(self):
        self.go(datetime(2026, 12, 3, 18, 5, tzinfo=JST), budget=12 * 3600)
        self.assertEqual(self.times()[:3], ["18:05", "18:45", "19:25"])  # まとめ出ししない

    def test_already_all_posted(self):
        self.go(datetime(2026, 12, 3, 15, 0, tzinfo=JST), budget=12 * 3600)
        n = len(FakeThreads.published)
        self.go(datetime(2026, 12, 4, 8, 0, tzinfo=JST))
        self.assertEqual(len(FakeThreads.published), n)

    def test_not_after_saturday_9(self):
        self.go(datetime(2026, 12, 5, 9, 0, tzinfo=JST))
        self.assertEqual(FakeThreads.published, [])
        self.go(datetime(2026, 12, 5, 8, 0, tzinfo=JST))  # 8:00 と 8:40 だけ出せる
        self.assertEqual(self.times(), ["08:00", "08:40"])

    def test_retry_once_then_notify_and_continue(self):
        FakeThreads.fail = 2  # 1本目は2回とも失敗 → 通知して次へ
        self.go(datetime(2026, 12, 3, 17, 0, tzinfo=JST), budget=12 * 3600)
        self.assertEqual(len(FakeThreads.published), 8)
        self.assertEqual(len(self.notes), 1)
        self.assertIn("P0（G0）", self.notes[0])
        self.assertEqual(self.outputs[-1], ("more", "true"))  # 次のジョブで P0 を出し直す

    def test_retry_succeeds(self):
        FakeThreads.fail = 1
        self.go(datetime(2026, 12, 3, 17, 0, tzinfo=JST), budget=12 * 3600)
        self.assertEqual(len(FakeThreads.published), 9)
        self.assertEqual(self.notes, [])

    def test_disabled_or_too_early(self):
        with patch.dict(os.environ, {"THREADS_WEEKLY_TEXT_ENABLED": "false"}):
            self.go(datetime(2026, 12, 3, 17, 0, tzinfo=JST))
        self.go(datetime(2026, 12, 1, 10, 0, tzinfo=JST))  # 火曜の手動実行
        self.assertEqual(FakeThreads.published, [])
        self.assertEqual(self.outputs[-1], ("more", "false"))

    def test_last_job_notifies_leftovers(self):
        self.go(datetime(2026, 12, 3, 9, 30, tzinfo=JST), last_job=True)
        self.assertEqual(len(self.notes), 1)
        self.assertIn("9 本残り", self.notes[0])

    def test_dry_run_posts_nothing(self):
        c = Clock(datetime(2026, 12, 3, 17, 0, tzinfo=JST))
        with patch.dict(os.environ, {"THREADS_ACCESS_TOKEN": ""}):
            _, out = quiet(W.run, data(), dry=True, clock=c, sleep=c.sleep)
        self.assertEqual(FakeThreads.published, [])
        self.assertIn("予定 12/03 17:00", out)
        self.assertIn("予定 12/03 22:20", out)


if __name__ == "__main__":
    unittest.main()
