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


class Selection(unittest.TestCase):
    def test_edu_reels_sorted_unique(self):
        got = B.edu_reels(MEDIA)
        self.assertEqual([m["no"] for m in got], [1, 2, 12])
        self.assertEqual(got[0]["head"], "🌊 波予報の読み方 #01｜うねり")

    def test_pending_skips_posted(self):
        heads = {"🌊 波予報の読み方 #01｜うねり", "関係ない投稿"}
        self.assertEqual([m["no"] for m in B.pending(MEDIA, heads)], [2, 12])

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
        self.heads = set()
        self.posted = []
        self.slept = []

        def fake_post(item, workdir, retry_after=0):
            self.posted.append(item["no"])
            self.heads.add(item["head"])
            return f"t{item['no']}"

        self.patches = [
            patch.object(B, "ig_media", lambda: MEDIA),
            patch.object(B, "threads_heads", lambda th: set(self.heads)),
            patch.object(B, "post_with_retry", fake_post),
            patch.object(B, "permalink", lambda th, tid: f"https://www.threads.com/@wavehack_jp/post/{tid}"),
            patch.object(B.T, "Threads", lambda: object()),
            patch.dict(os.environ, {"GITHUB_OUTPUT": ""}),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def go(self, **kw):
        args = dict(dry=False, max_posts=0, interval_min=60, deadline=None, budget_min=320,
                    sleep=self.slept.append, clock=lambda: 0)
        args.update(kw)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rc = B.run(**args)
        return rc, out.getvalue()

    def test_dry_run_posts_nothing(self):
        rc, out = self.go(dry=True)
        self.assertEqual(rc, 0)
        self.assertEqual(self.posted, [])
        self.assertIn("未投稿の教育リール: 3件", out)

    def test_max_posts_one(self):
        rc, _ = self.go(max_posts=1)
        self.assertEqual((rc, self.posted, self.slept), (0, [1], []))

    def test_all_in_order_with_interval(self):
        rc, _ = self.go()
        self.assertEqual(self.posted, [1, 2, 12])
        self.assertEqual(self.slept, [3600, 3600])

    def test_resume_without_duplicates(self):
        self.heads.add("🌊 波予報の読み方 #01｜うねり")
        self.go()
        self.assertEqual(self.posted, [2, 12])

    def test_budget_stops(self):
        rc, out = self.go(budget_min=30)
        self.assertEqual(self.posted, [1])
        self.assertIn("残り 2件", out)

    def test_failure_stops(self):
        with patch.object(B, "post_with_retry", lambda item, workdir: None):
            rc, _ = self.go()
        self.assertEqual(rc, 1)


class Retry(unittest.TestCase):
    def test_retry_then_notify(self):
        item = B.edu_reels(MEDIA)[0]
        with patch.object(B, "post_one", side_effect=RuntimeError("boom")), \
             patch.object(B, "ig_media", lambda: MEDIA), \
             patch.object(B.T, "Threads", lambda: object()), \
             patch.object(B.slack_files, "notify") as notify, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(B.post_with_retry(item, Path("."), retry_after=0))
        notify.assert_called_once()
        self.assertIn("#01", notify.call_args[0][0])

    def test_already_posted_skips(self):
        item = B.edu_reels(MEDIA)[0]

        class Th:
            def recent_heads(self, n):
                return {item["head"]}

        self.assertEqual(B.post_one(Th(), item, Path(".")), "posted")


if __name__ == "__main__":
    unittest.main()
