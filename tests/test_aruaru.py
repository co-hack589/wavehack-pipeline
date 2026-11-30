"""Threads あるある投稿（social/aruaru.py）と、from-file 検査（ideas_agent の kind=aruaru）のテスト。
API・Threads・Slack はモック（本番には何も送らない）。

  python3 -m unittest tests.test_aruaru -v
"""
import contextlib
import io
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "social"))
import aruaru as A  # noqa: E402
import edu_rules as R  # noqa: E402
import ideas_agent as IA  # noqa: E402

JST = timezone(timedelta(hours=9))
MON_1917 = datetime(2026, 12, 7, 6, 47, tzinfo=JST)  # 早い起動（7:30 まで待つ）
MON_2005 = datetime(2026, 12, 7, 7, 35, tzinfo=JST)
ENV = {"THREADS_ACCESS_TOKEN": "tok", "THREADS_ARUARU_ENABLED": "true"}
TEXT = "「ラスト1本」って言ってから、もう30分たってる。\n\nいい波来たら乗りたいし、\n微妙な波で終わるのも嫌だし、\nで、結局まだ海にいる。"


def idea(i, status="approved", decided="2026-12-03T01:00:00Z", posted=None, text=TEXT):
    return {"id": i, "kind": "aruaru", "title": f"t{i}", "status": status, "decided_at": decided, "posted_at": posted,
            "script": {"scenes": [{"kind": "text", "say": text}]}}


class FakeApi:
    def __init__(self, ideas):
        self.ideas = ideas
        self.posted_calls, self.failed_calls, self.next_calls = [], [], 0

    def list_ideas(self, limit=200, kind=None):
        assert kind == "aruaru"
        return [dict(i) for i in self.ideas]

    def get_idea(self, i):
        return dict(next(x for x in self.ideas if x["id"] == i))

    def next_idea(self, kind="edu"):
        assert kind == "aruaru"
        self.next_calls += 1
        rows = A.approved(self.ideas)
        return dict(rows[0]) if rows else None

    def posted(self, i, media_id, permalink):
        self.posted_calls.append((i, media_id, permalink))
        x = next(x for x in self.ideas if x["id"] == i)
        x["status"], x["posted_at"] = "posted", "2026-12-06T22:30:00Z"

    def failed(self, i, reason):
        self.failed_calls.append((i, reason))
        next(x for x in self.ideas if x["id"] == i)["status"] = "failed"


class FakeThreads:
    heads: set = set()
    published: list = []
    fail = 0

    def __init__(self, *a, **k):
        pass

    def recent_heads(self, limit=50):
        return set(FakeThreads.heads)

    def publish_text(self, text, topic_tag=""):
        if FakeThreads.fail > 0:
            FakeThreads.fail -= 1
            raise RuntimeError("boom")
        FakeThreads.published.append((text, topic_tag))
        return "tid1"

    def _req(self, method, path, params=None, **k):
        return {"permalink": "https://www.threads.net/@wavehack_jp/post/abc"}


def run(api, now=MON_2005, dry=False, env=ENV):
    notes, sleeps = [], []
    FakeThreads.published = []
    with patch.dict(os.environ, env, clear=False), patch.object(A.T, "Threads", FakeThreads), \
            patch.object(A.slack_files, "notify", lambda t, **k: notes.append(t) or True), \
            contextlib.redirect_stdout(io.StringIO()) as out:
        rc = A.run(api, now, dry, sleep=sleeps.append, retry_after=0)
    return rc, notes, sleeps, out.getvalue()


class CheckText(unittest.TestCase):
    def test_ok(self):
        self.assertEqual(A.check_text(TEXT), [])

    def test_length(self):
        self.assertTrue(A.check_text("短い"))
        self.assertTrue(A.check_text("あ" * 201))

    def test_banned(self):
        for bad in ("みんなは「ラスト1本」って言ってから30分たってるよね。結局まだ海にいる。",
                    "皆さんも「ラスト1本」って言ってから30分たってませんか。結局まだ海にいる。",
                    "「ラスト1本」って言ってから30分たってる。わかる人はフォローして！結局まだ海にいる。",
                    "「ラスト1本」って言ってから30分たってる。保存してね。結局まだ海にいる。",
                    "「ラスト1本」って言ってから30分たってる。https://wavehack.surf 結局まだ海にいる。",
                    "「ラスト1本」って言ってから30分たってる。結局まだ海にいる。#サーフィン あるある"):
            self.assertTrue(A.check_text(bad), bad)

    def test_drink_is_not_link_word(self):
        self.assertEqual(A.check_text("上がったあとのドリンクが一番うまい。海に入ってた時間より、駐車場にいる時間のほうが長い。"), [])


class FromFile(unittest.TestCase):
    def test_check_file_ideas_aruaru(self):
        raw = [{"kind": "aruaru", "title": "ラスト1本", "text": TEXT},
               {"kind": "aruaru", "title": "宣伝", "text": "みんなフォローしてね！" + "あ" * 30}]
        with contextlib.redirect_stdout(io.StringIO()):
            ideas, errs = IA.check_file_ideas(raw, R.allowed_kinds(), url_check=False)
        self.assertEqual(ideas[0]["kind"], "aruaru")
        self.assertEqual(ideas[0]["script"]["scenes"][0]["say"], TEXT)
        self.assertEqual(ideas[0]["sources"], [])
        self.assertTrue(errs and all(e.startswith("2本目") for e in errs))

    def test_manual_file_passes(self):
        files = sorted((ROOT / "social" / "manual").glob("aruaru-*.json"))
        self.assertTrue(files)
        for f in files:
            batch, raw = IA.load_file(f)
            self.assertNotEqual(datetime.fromisoformat(batch).weekday(), 0, "月曜は自動生成の batch と重なる")
            with contextlib.redirect_stdout(io.StringIO()):
                ideas, errs = IA.check_file_ideas(raw, R.allowed_kinds(), url_check=False)
            self.assertEqual(errs, [], f)
            self.assertLessEqual(len(ideas), 20)  # API の 1 batch の上限
            self.assertTrue(all(i["kind"] == "aruaru" for i in ideas))


class Run(unittest.TestCase):
    def test_waits_until_0730_and_posts_oldest_approved(self):
        api = FakeApi([idea(1, decided="2026-12-03T02:00:00Z"), idea(2, decided="2026-12-03T01:00:00Z"), idea(3), idea(4)])
        rc, notes, sleeps, _ = run(api, now=MON_1917)
        self.assertEqual(rc, 0)
        self.assertEqual(sleeps, [43 * 60])
        self.assertEqual(FakeThreads.published, [(TEXT, "サーフィン")])
        self.assertEqual(api.posted_calls, [(2, "tid1", "https://www.threads.net/@wavehack_jp/post/abc")])
        self.assertEqual(notes, [])  # 残り3本

    def test_disabled_by_default(self):
        api = FakeApi([idea(1)])
        run(api, env={"THREADS_ACCESS_TOKEN": "tok", "THREADS_ARUARU_ENABLED": ""})
        self.assertEqual(FakeThreads.published, [])
        self.assertEqual(api.posted_calls, [])

    def test_skips_other_days_deadline_and_posted_today(self):
        api = FakeApi([idea(1)])
        run(api, now=datetime(2026, 12, 7, 10, 1, tzinfo=JST))  # 締切（10:00）後
        self.assertEqual(api.posted_calls, [])
        run(api, now=datetime(2026, 12, 8, 7, 35, tzinfo=JST))  # 火曜も出す
        self.assertEqual(len(api.posted_calls), 1)
        api = FakeApi([idea(1)])
        api = FakeApi([idea(1), idea(9, status="posted", posted="2026-12-06T22:29:00Z")])  # 今日 7:29 JST（前日22:29 UTC）に出した
        run(api)
        self.assertEqual(FakeThreads.published, [])

    def test_posted_yesterday_does_not_block(self):
        api = FakeApi([idea(1), idea(9, status="posted", posted="2026-12-05T22:30:00Z")])
        run(api)
        self.assertEqual(len(api.posted_calls), 1)

    def test_no_stock_does_nothing(self):
        api = FakeApi([idea(9, status="posted", posted="2026-12-04T11:00:00Z")])
        rc, notes, _, _ = run(api)
        self.assertEqual((rc, notes, api.next_calls), (0, [], 0))

    def test_low_stock_notice_once(self):
        api = FakeApi([idea(1), idea(2)])
        _, notes, _, _ = run(api)
        self.assertEqual(len(notes), 1)
        self.assertIn("残り1本", notes[0])
        # 次の回（残り1本を出して0本）は知らせない
        _, notes, _, _ = run(api, now=datetime(2026, 12, 9, 7, 35, tzinfo=JST))
        self.assertEqual(notes, [])
        # 0本のあとに1本だけ許可して出した → 0本を知らせる
        api.ideas.append(idea(3, decided="2026-12-10T00:00:00Z"))
        _, notes, _, _ = run(api, now=datetime(2026, 12, 11, 7, 35, tzinfo=JST))
        self.assertEqual(len(notes), 1)
        self.assertIn("なくなりました", notes[0])

    def test_publish_failure_retries_then_notifies_and_keeps_approved(self):
        FakeThreads.fail = 2
        api = FakeApi([idea(1), idea(2), idea(3)])
        _, notes, _, _ = run(api)
        FakeThreads.fail = 0
        self.assertEqual(api.posted_calls, [])
        self.assertEqual(len(notes), 1)
        self.assertIn("投稿失敗", notes[0])
        self.assertEqual(api.ideas[0]["status"], "approved")

    def test_retry_once_succeeds(self):
        FakeThreads.fail = 1
        api = FakeApi([idea(1), idea(2), idea(3)])
        run(api)
        FakeThreads.fail = 0
        self.assertEqual(len(api.posted_calls), 1)

    def test_same_head_already_on_threads_is_recorded_not_reposted(self):
        FakeThreads.heads = {"「ラスト1本」って言ってから、もう30分たってる。"}
        try:
            api = FakeApi([idea(1), idea(2), idea(3)])
            run(api)
        finally:
            FakeThreads.heads = set()
        self.assertEqual(FakeThreads.published, [])
        self.assertEqual(api.posted_calls, [(1, "", "")])

    def test_invalid_text_is_failed_and_next_is_posted(self):
        api = FakeApi([idea(1, text="https://example.com " + TEXT, decided="2026-12-01T00:00:00Z"), idea(2), idea(3)])
        run(api)
        self.assertEqual(api.failed_calls[0][0], 1)
        self.assertIn("リンク", api.failed_calls[0][1])
        self.assertEqual([c[0] for c in api.posted_calls], [2])

    def test_dry_run_changes_nothing(self):
        api = FakeApi([idea(1), idea(2)])
        rc, notes, sleeps, out = run(api, now=MON_1917, dry=True)
        self.assertEqual((rc, notes, sleeps, api.next_calls, api.posted_calls), (0, [], [], 0, []))
        self.assertIn(TEXT, out)


if __name__ == "__main__":
    unittest.main()
