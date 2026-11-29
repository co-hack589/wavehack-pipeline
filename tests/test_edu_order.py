"""教育リールの FB / Threads クロス投稿の順番ガード（edu/publish_edu.crosspost_in_order）のテスト。外部 API はすべてモック。

  python3 -m unittest tests.test_edu_order -v
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).parents[1]
for d in ("social", "reel", "edu"):
    sys.path.insert(0, str(ROOT / d))
os.environ.setdefault("IG_USER_ID", "test")
os.environ.setdefault("IG_ACCESS_TOKEN", "test")
import publish_edu as P  # noqa: E402
import threads_backfill as B  # noqa: E402

ENV = {"FB_REELS_ENABLED": "true", "FB_PAGE_TOKEN": "fbtok", "THREADS_ENABLED": "true", "THREADS_ACCESS_TOKEN": "thtok",
       "GITHUB_REPOSITORY": "o/r", "GH_TOKEN": "ghtok", "GITHUB_REF_NAME": "main"}


def head(no, title="うねり"):
    return f"🌊 波予報の読み方 #{no:02d}｜{title}"


def text(no):
    return f"{head(no)}\n\n本文\n\n#波予報の読み方 #波情報"


class OrderGuardTests(unittest.TestCase):
    def run_guard(self, no, heads, env=ENV, runs=(), gh_fails=False, heads_error=None):
        """heads: {"facebook": {番号...}, "threads": {番号...}}"""
        self.sent, self.notes, self.gh = [], [], []

        def fake_target(name):
            class T:
                def heads(self):
                    if heads_error:
                        raise RuntimeError(heads_error)
                    return {head(n) for n in heads.get(name, set())} | {"🏄 今週末の波予想"}
            return T

        def fake_run(args, **kw):
            self.gh.append(args)
            if gh_fails:
                raise subprocess.CalledProcessError(1, args, stderr="denied")
            out = json.dumps([{"status": s} for s in runs]) if args[1:3] == ["run", "list"] else ""
            return subprocess.CompletedProcess(args, 0, out, "")

        with patch.dict(os.environ, env, clear=False), \
                patch.dict(B.TARGETS, {"facebook": fake_target("facebook"), "threads": fake_target("threads")}), \
                patch.object(P.fb_reels, "crosspost", lambda v, t: self.sent.append(("facebook", t))), \
                patch.object(P.threads_posts, "crosspost", lambda v, t: self.sent.append(("threads", t))), \
                patch.object(P.slack_files, "notify", lambda t, **k: self.notes.append(t) or True), \
                patch.object(P.subprocess, "run", fake_run), contextlib.redirect_stdout(io.StringIO()) as out:
            r = P.crosspost_in_order(Path("ep.mp4"), text(no), no)
        self.out = out.getvalue()
        return r

    def dispatched(self):
        return [a for a in self.gh if a[1:3] == ["workflow", "run"]]

    def test_previous_present_posts_both(self):
        r = self.run_guard(21, {"facebook": set(range(1, 21)), "threads": set(range(1, 21))})
        self.assertEqual(r, {"facebook": "sent", "threads": "sent"})
        self.assertEqual([n for n, _ in self.sent], ["facebook", "threads"])
        self.assertEqual(self.notes, [])
        self.assertEqual(self.dispatched(), [])

    def test_previous_missing_holds_and_dispatches(self):
        r = self.run_guard(21, {"facebook": set(range(1, 20)), "threads": set(range(1, 21))})
        self.assertEqual(r, {"facebook": "held", "threads": "sent"})
        self.assertEqual(self.sent, [("threads", text(21))])
        self.assertEqual(len(self.notes), 1)
        self.assertIn("#21", self.notes[0])
        self.assertIn("Facebook: #20 がまだ無い", self.notes[0])
        self.assertIn("threads-backfill を起動した", self.notes[0])
        d = self.dispatched()
        self.assertEqual(len(d), 1)
        self.assertIn("threads-backfill.yml", d[0])
        self.assertIn("dry_run=false", d[0])
        self.assertIn("targets=threads,facebook", d[0])
        self.assertIn("main", d[0])

    def test_both_missing_one_notify_one_dispatch(self):
        r = self.run_guard(21, {"facebook": {1, 2}, "threads": set()})
        self.assertEqual(r, {"facebook": "held", "threads": "held"})
        self.assertEqual(self.sent, [])
        self.assertEqual(len(self.notes), 1)
        self.assertIn("Facebook・Threads", self.notes[0])
        self.assertEqual(len(self.dispatched()), 1)

    def test_backfill_running_holds_even_if_previous_present(self):
        r = self.run_guard(21, {"facebook": set(range(1, 21)), "threads": set(range(1, 21))}, runs=("in_progress", "completed"))
        self.assertEqual(r, {"facebook": "held", "threads": "held"})
        self.assertIn("バックフィル実行中", self.notes[0])
        self.assertEqual(len(self.dispatched()), 1)

    def test_already_posted_passes_through_even_if_backfill_running(self):
        r = self.run_guard(21, {"facebook": set(range(1, 22)), "threads": set(range(1, 22))}, runs=("queued",))
        self.assertEqual(r, {"facebook": "sent", "threads": "sent"})  # crosspost 側が重複を見て何もしない
        self.assertEqual(self.notes, [])

    def test_first_episode_needs_no_previous(self):
        self.assertEqual(self.run_guard(1, {}), {"facebook": "sent", "threads": "sent"})

    def test_second_series_boundary_is_consecutive(self):
        self.assertEqual(self.run_guard(11, {"facebook": set(range(1, 11)), "threads": set(range(1, 11))}),
                         {"facebook": "sent", "threads": "sent"})
        self.assertEqual(self.run_guard(11, {"facebook": set(range(1, 10)), "threads": set(range(1, 11))}),
                         {"facebook": "held", "threads": "sent"})

    def test_list_error_holds(self):
        r = self.run_guard(21, {}, heads_error="boom")
        self.assertEqual(r, {"facebook": "held", "threads": "held"})
        self.assertIn("一覧を取れない", self.notes[0])

    def test_dispatch_failure_is_reported(self):
        r = self.run_guard(21, {"facebook": {1}, "threads": {1}}, gh_fails=True)
        self.assertEqual(r, {"facebook": "held", "threads": "held"})
        self.assertIn("手動で起動", self.notes[0])

    def test_no_gh_token_no_dispatch(self):
        env = {**ENV, "GH_TOKEN": "", "GITHUB_TOKEN": ""}
        r = self.run_guard(21, {"facebook": {1}, "threads": set(range(1, 21))}, env=env)
        self.assertEqual(r, {"facebook": "held", "threads": "sent"})
        self.assertEqual(self.gh, [])
        self.assertIn("手動で起動", self.notes[0])

    def test_disabled_targets_skip_guard(self):
        env = {**ENV, "FB_REELS_ENABLED": "", "THREADS_ENABLED": ""}
        r = self.run_guard(21, {}, env=env)
        self.assertEqual(r, {"facebook": "sent", "threads": "sent"})  # crosspost 自身が無効を見て何もしない
        self.assertEqual(self.gh, [])
        self.assertEqual(self.notes, [])


class BackfillPicksUpHeldTests(unittest.TestCase):
    """保留された新しい回（#21）が、実行中のバックフィルで番号順の最後に拾われる。"""

    def test_new_ig_reel_appears_in_later_loop(self):
        def reel(no, day):
            return {"id": f"m{no}", "caption": text(no), "media_type": "VIDEO", "media_product_type": "REELS",
                    "media_url": f"https://cdn.example/{no}.mp4", "timestamp": f"2026-11-{day:02d}T09:00:00+0000"}

        media = [reel(19, 19), reel(20, 20)]
        posted = {"facebook": {head(n) for n in range(1, 19)}}
        log = []

        class FB:
            name = label = "facebook"

            def heads(self):
                return set(posted["facebook"])

            def post(self, video, caption):
                h = caption.split("\n", 1)[0]
                posted["facebook"].add(h)
                log.append(B.edu_no(h))
                if B.edu_no(h) == 20:
                    media.append(reel(21, 30))  # バックフィル中に 18:00 の新作が Instagram に出た
                return "id"

            def link(self, pid):
                return ""

            def sanitize(self, e):
                return str(e)

        with patch.dict(B.TARGETS, {"facebook": FB}), patch.object(B, "ig_media", lambda: list(media)), \
                patch.object(B, "download", lambda url, dest: dest), contextlib.redirect_stdout(io.StringIO()):
            rc = B.run(False, 0, 60, None, 10_000, ["facebook"], sleep=lambda s: None, clock=lambda: 0)
        self.assertEqual(rc, 0)
        self.assertEqual(log, [19, 20, 21])


if __name__ == "__main__":
    unittest.main()
