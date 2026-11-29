"""教育リールの Threads バックフィル（social/threads_backfill.py）のテスト。外部 API はすべてモック。

  python3 -m unittest tests.test_threads_backfill -v
"""
import contextlib
import io
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "social"))
os.environ.setdefault("IG_USER_ID", "test")
os.environ.setdefault("IG_ACCESS_TOKEN", "test")
import threads_backfill as B  # noqa: E402

TAGS = "#波予報の読み方 #波情報 #波予報 #サーフィン"


def reel(no, ts, title="うねり", product="REELS", mtype="VIDEO", head=None):
    head = head or f"🌊 波予報の読み方 #{no:02d}｜{title}"
    return {"id": f"m{no}-{ts}", "caption": f"{head}\n\n本文\n\n{TAGS}", "media_type": mtype,
            "media_product_type": product, "media_url": f"https://cdn.example/{no}.mp4", "timestamp": ts}


MEDIA = [
    reel(2, "2026-10-23T09:00:00+0000"),
    reel(1, "2026-10-22T09:00:00+0000"),
    reel(1, "2026-10-25T09:00:00+0000", title="出し直し"),  # 同じ番号は古い方
    reel(12, "2026-11-12T09:00:00+0000"),
    reel(3, "2026-10-24T09:00:00+0000", product="STORY", mtype="IMAGE"),  # ストーリーズは除外
    reel(0, "2026-10-20T09:00:00+0000", head="🏄 今週末の波予想（11/1-2）"),  # 週次リール
    reel(0, "2026-10-19T09:00:00+0000", head="Wave Hack を紹介します"),  # 紹介リール
]


class FakeTarget:
    def __init__(self, name, heads, log, fail=False):
        self.name = self.label = name
        self._heads = heads
        self.log = log
        self.fail = fail

    def heads(self):
        return set(self._heads)

    def post(self, video, caption):
        if self.fail:
            raise RuntimeError("boom")
        head = caption.split("\n", 1)[0]
        self._heads.add(head)
        self.log.append((self.name, B.edu_no(head)))
        return f"{self.name}-{B.edu_no(head)}"

    def link(self, pid):
        return f"https://example/{pid}"

    def sanitize(self, e):
        return str(e)


class Selection(unittest.TestCase):
    def test_edu_reels_sorted_unique(self):
        got = B.edu_reels(MEDIA)
        self.assertEqual([m["no"] for m in got], [1, 2, 12])
        self.assertEqual(got[0]["head"], "🌊 波予報の読み方 #01｜うねり")

    def test_plan_per_target(self):
        p = B.plan(MEDIA, {"threads": {"🌊 波予報の読み方 #01｜うねり"}, "facebook": {"🌊 波予報の読み方 #12｜うねり"}})
        self.assertEqual([(m["no"], m["missing"]) for m in p], [(1, ["facebook"]), (2, ["threads", "facebook"]), (12, ["threads"])])

    def test_edu_no(self):
        self.assertEqual(B.edu_no("🌊 波予報の読み方 #07｜風"), 7)
        self.assertIsNone(B.edu_no("本文\n🌊 波予報の読み方 #07"))  # 1行目だけ見る


class Wait(unittest.TestCase):
    def test_no_deadline(self):
        self.assertEqual(B.next_wait(3600, 5, 0, None), 3600)

    def test_squeeze_to_deadline(self):
        # 残り10本・締め切りまで 5時間20分 → (5h20m - 20m) / 10 = 30分
        self.assertEqual(B.next_wait(3600, 10, 0, 5 * 3600 + 20 * 60), 1800)

    def test_minimum(self):
        self.assertEqual(B.next_wait(3600, 10, 0, 60), B.MIN_INTERVAL_SEC)


class Run(unittest.TestCase):
    def setUp(self):
        self.heads = {"threads": set(), "facebook": set()}
        self.log = []
        self.slept = []
        self.fail = set()
        self.downloads = []

        def dl(url, dest):
            self.downloads.append(url)
            return dest

        self.patches = [
            patch.object(B, "ig_media", lambda: MEDIA),
            patch.object(B, "download", dl),
            patch.object(B.T, "RETRY_AFTER_SEC", 0),
            patch.object(B.time, "sleep", lambda s: None),
            patch.object(B.slack_files, "notify", lambda text: True),
            patch.dict(B.TARGETS, {n: (lambda n=n: FakeTarget(n, self.heads[n], self.log, n in self.fail))
                                   for n in ("threads", "facebook")}),
            patch.dict(os.environ, {"GITHUB_OUTPUT": ""}),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def go(self, targets=("threads", "facebook"), **kw):
        args = dict(dry=False, max_posts=0, interval_min=60, deadline=None, budget_min=320,
                    targets=list(targets), sleep=self.slept.append, clock=lambda: 0)
        args.update(kw)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rc = B.run(**args)
        return rc, out.getvalue()

    def test_dry_run_posts_nothing(self):
        rc, out = self.go(dry=True)
        self.assertEqual((rc, self.log), (0, []))
        self.assertIn("未投稿の教育リール（threads, facebook）: 3件", out)

    def test_max_posts_one_goes_to_both(self):
        rc, _ = self.go(max_posts=1)
        self.assertEqual((rc, self.log, self.slept), (0, [("threads", 1), ("facebook", 1)], []))
        self.assertEqual(len(self.downloads), 1)  # 動画は1回だけ落とす

    def test_all_in_order_with_interval(self):
        self.go()
        self.assertEqual([no for _, no in self.log], [1, 1, 2, 2, 12, 12])
        self.assertEqual(self.slept, [3600, 3600])

    def test_resume_and_skip_already_on_facebook(self):
        self.heads["threads"].add("🌊 波予報の読み方 #01｜うねり")
        self.heads["facebook"].add("🌊 波予報の読み方 #12｜うねり")  # 通常投稿で既に出ている
        self.go()
        self.assertEqual(self.log, [("facebook", 1), ("threads", 2), ("facebook", 2), ("threads", 12)])

    def test_threads_only(self):
        self.go(targets=["threads"])
        self.assertEqual(self.log, [("threads", 1), ("threads", 2), ("threads", 12)])

    def test_budget_stops(self):
        rc, out = self.go(budget_min=30)
        self.assertEqual([no for _, no in self.log], [1, 1])
        self.assertIn("残り 2件", out)

    def test_one_target_fails_other_continues(self):
        self.fail.add("facebook")
        rc, out = self.go()
        self.assertEqual(rc, 1)
        self.assertEqual(self.log, [("threads", 1), ("threads", 2), ("threads", 12)])
        self.assertIn("失敗で止めた投稿先: facebook", out)


class Retry(unittest.TestCase):
    def test_retry_then_notify(self):
        item = B.edu_reels(MEDIA)[0]
        tgt = FakeTarget("facebook", set(), [], fail=True)
        with patch.object(B, "download", lambda url, dest: dest), \
             patch.object(B, "ig_media", lambda: MEDIA), \
             patch.object(B.slack_files, "notify") as notify, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(B.post_with_retry(tgt, dict(item), Path("."), retry_after=0))
        notify.assert_called_once()
        self.assertIn("#01", notify.call_args[0][0])

    def test_no_media_url(self):
        item = {**B.edu_reels(MEDIA)[0], "media_url": None}
        tgt = FakeTarget("threads", set(), [])
        with patch.object(B, "ig_media", lambda: []), patch.object(B.slack_files, "notify") as notify, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(B.post_with_retry(tgt, item, Path("."), retry_after=0))
        self.assertIn("media_url", notify.call_args[0][0])


if __name__ == "__main__":
    unittest.main()


class BackfillCaptionTest(unittest.TestCase):
    def test_drops_next_episode_line(self):
        import threads_backfill as B
        c = "🌊 波予報の読み方 #01｜波の高さ\n\n本文\n\n次回 #02 は「周期」。毎日18時に更新（木曜は週末の波予想）\n\n#波予報の読み方 #サーフィン"
        out = B.backfill_caption(c)
        self.assertTrue(out.startswith("🌊 波予報の読み方 #01｜波の高さ"))
        self.assertNotIn("次回", out)
        self.assertIn("#波予報の読み方", out)
