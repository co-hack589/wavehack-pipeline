"""教育リールのシリーズ対応（「波予報の読み方」→「サーフィンの基本」）のテスト。外部 API はすべてモック。

  python3 -m unittest tests.test_edu_series -v
"""
import contextlib
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).parents[1]
for d in ("social", "reel", "edu"):
    sys.path.insert(0, str(ROOT / d))
os.environ.setdefault("IG_USER_ID", "test")
os.environ.setdefault("IG_ACCESS_TOKEN", "test")
import edu_rules as R  # noqa: E402
import ideas_agent as A  # noqa: E402
import publish_edu as P  # noqa: E402
import threads_backfill as B  # noqa: E402

BASICS_FILE = ROOT / "social" / "manual" / "2026-11-30-basics.json"
ENV = {"FB_REELS_ENABLED": "true", "FB_PAGE_TOKEN": "fbtok", "THREADS_ENABLED": "true", "THREADS_ACCESS_TOKEN": "thtok",
       "GITHUB_REPOSITORY": "o/r", "GH_TOKEN": "ghtok", "GITHUB_REF_NAME": "main"}


def basics_ideas():
    return json.loads(BASICS_FILE.read_text(encoding="utf-8"))["ideas"]


def old(no, title="うねり"):
    return f"🌊 波予報の読み方 #{no:02d}｜{title}"


def new(no, title="テイクオフの基本"):
    return f"🏄 サーフィンの基本 #{no:02d}｜{title}"


def cap(h):
    return {"caption": f"{h}\n\n本文", "timestamp": "2026-11-30T09:00:00+0000"}


class NumberingTests(unittest.TestCase):
    def idea(self, n=0, gno=21):
        return {"id": 1, "episode_no": gno, "script": basics_ideas()[n]["script"]}

    def test_first_of_new_series_is_01(self):
        ep = P.episode(self.idea(), [cap(old(n)) for n in range(1, 21)])
        self.assertEqual((ep["no"], ep["episode_no"], ep["series"]), (1, 21, "サーフィンの基本"))
        self.assertTrue(P.caption(ep).startswith("🏄 サーフィンの基本 #01｜ボードの長さで変わること\n"))

    def test_counts_within_series(self):
        ep = P.episode(self.idea(1, 22), [cap(old(20)), cap(new(1, "ボードの長さで変わること"))])
        self.assertEqual(ep["no"], 2)

    def test_same_title_already_posted_keeps_its_number(self):
        media = [cap(new(1, "ボードの長さで変わること")), cap(new(2, "別の回"))]
        self.assertEqual(P.episode(self.idea(), media)["no"], 1)

    def test_new_series_needs_media(self):
        with self.assertRaises(SystemExit):
            P.episode(self.idea())

    def test_old_series_unchanged(self):
        script = json.loads((ROOT / "social" / "manual" / "2026-11-30.json").read_text(encoding="utf-8"))["ideas"][0]["script"]
        ep = P.episode({"id": 1, "episode_no": 21, "script": script})
        self.assertEqual((ep["no"], ep["episode_no"]), (21, 21))
        text = P.caption(ep)
        self.assertTrue(text.startswith("🌊 波予報の読み方 #21｜"))
        self.assertTrue(text.endswith(P.TAGS))
        self.assertIn("※ 出典：", text)


class CaptionTests(unittest.TestCase):
    def ep(self, **kw):
        s = basics_ideas()[0]["script"]
        return {"no": 1, "episode_no": 21, **s, **kw}

    def test_tags_and_no_source_line(self):
        text = P.caption(self.ep())
        self.assertTrue(text.split("\n")[-1].startswith("#サーフィンの基本 "))
        self.assertNotIn("※", text)
        self.assertNotIn("全10回", text)
        self.assertNotIn("\n\n\n", text)

    def test_threads_tag_is_series(self):
        import threads_posts as T
        self.assertTrue(T.threads_text(P.caption(self.ep())).endswith("\n\n#サーフィンの基本"))

    def test_next_line_uses_series_number(self):
        self.assertIn("次回 #02 は「x」", P.caption(self.ep(next="x")))

    def test_unknown_series_fails(self):
        with self.assertRaises(SystemExit):
            P.caption(self.ep(series="謎"))

    def test_posted_today_counts_new_series(self):
        import datetime
        now = datetime.datetime(2026, 11, 30, 20, 0, tzinfo=P.JST)
        self.assertTrue(P.posted_today([{"caption": new(1), "timestamp": "2026-11-30T09:00:00+0000"}], now))
        self.assertFalse(P.posted_today([{"caption": "🏄 今週末の波予想", "timestamp": "2026-11-30T09:00:00+0000"}], now))


class OrderGuardSeriesTests(unittest.TestCase):
    def run_guard(self, h, heads, runs=()):
        self.sent, self.notes = [], []

        def fake_target(name):
            class T:
                def heads(self):
                    return set(heads.get(name, set()))
            return T

        def fake_run(args, **kw):
            import subprocess
            out = json.dumps([{"status": s} for s in runs]) if args[1:3] == ["run", "list"] else ""
            return subprocess.CompletedProcess(args, 0, out, "")

        with patch.dict(os.environ, ENV, clear=False), \
                patch.dict(B.TARGETS, {"facebook": fake_target("facebook"), "threads": fake_target("threads")}), \
                patch.object(P.fb_reels, "crosspost", lambda v, t: self.sent.append("facebook")), \
                patch.object(P.threads_posts, "crosspost", lambda v, t: self.sent.append("threads")), \
                patch.object(P.slack_files, "notify", lambda t, **k: self.notes.append(t) or True), \
                patch.object(P.subprocess, "run", fake_run), contextlib.redirect_stdout(io.StringIO()):
            return P.crosspost_in_order(Path("ep.mp4"), f"{h}\n\n本文", 99)

    def test_new_series_01_passes(self):
        olds = {old(n) for n in range(1, 21)}
        self.assertEqual(self.run_guard(new(1), {"facebook": olds, "threads": olds}), {"facebook": "sent", "threads": "sent"})

    def test_new_series_02_needs_new_01_not_old_01(self):
        hs = {old(n) for n in range(1, 21)}
        r = self.run_guard(new(2), {"facebook": hs | {new(1)}, "threads": hs})
        self.assertEqual(r, {"facebook": "sent", "threads": "held"})
        self.assertIn("サーフィンの基本 #01 がまだ無い", self.notes[0])

    def test_new_series_01_held_while_backfill_running(self):
        r = self.run_guard(new(1), {}, runs=("in_progress",))
        self.assertEqual(r, {"facebook": "held", "threads": "held"})


class BackfillSeriesTests(unittest.TestCase):
    def test_edu_key(self):
        self.assertEqual(B.edu_key(new(3)), ("サーフィンの基本", 3))
        self.assertEqual(B.edu_key(old(7)), ("波予報の読み方", 7))
        self.assertIsNone(B.edu_key("🏄 今週末の波予想"))
        self.assertEqual(B.edu_no(new(3)), 3)

    def test_old_series_first_then_new(self):
        def reel(h, ts):
            return {"id": h, "caption": h, "media_type": "VIDEO", "media_product_type": "REELS", "timestamp": ts}
        media = [reel(new(1), "2026-11-30T09:00"), reel(old(20), "2026-11-29T09:00"), reel(old(12), "2026-11-20T09:00"),
                 reel(new(2), "2026-12-01T09:00")]
        got = [(m["series"], m["no"]) for m in B.edu_reels(media)]
        self.assertEqual(got, [("波予報の読み方", 12), ("波予報の読み方", 20), ("サーフィンの基本", 1), ("サーフィンの基本", 2)])

    def test_plan_keeps_series_apart(self):
        media = [{"id": "a", "caption": old(1), "media_type": "VIDEO", "media_product_type": "REELS", "timestamp": "1"},
                 {"id": "b", "caption": new(1), "media_type": "VIDEO", "media_product_type": "REELS", "timestamp": "2"}]
        todo = B.plan(media, {"threads": {old(1)}})
        self.assertEqual([m["head"] for m in todo], [new(1)])


class RulesTests(unittest.TestCase):
    def setUp(self):
        self.kinds = R.allowed_kinds()

    def test_basics_file_passes_without_sources(self):
        with contextlib.redirect_stdout(io.StringIO()):
            ideas, errs = A.check_file_ideas(basics_ideas(), self.kinds, url_check=False)
        self.assertEqual(errs, [])
        self.assertEqual(len(ideas), 5)
        self.assertTrue(all(i["script"]["series"] == R.BASICS for i in ideas))

    def test_basics_source_optional_but_old_series_requires(self):
        s = R.normalize(basics_ideas()[0]["script"], R.BASICS)
        self.assertEqual(R.validate(s, self.kinds), [])
        self.assertEqual(R.validate_sources([], R.BASICS), [])
        self.assertTrue(R.validate({**s, "series": R.SERIES}, self.kinds))  # 旧シリーズは source 必須
        self.assertTrue(R.validate_sources([]))
        self.assertTrue(R.validate_sources([{"title": "x", "url": "http://a"}], R.BASICS))  # 書いたら形は見る

    def test_basics_other_checks_still_apply(self):
        s = R.normalize(basics_ideas()[0]["script"], R.BASICS)
        s["scenes"][0] = {**s["scenes"][0], "say": "こんにちは、今日はボードを紹介します？"}
        self.assertTrue(any(e.startswith("[フック]") for e in R.validate(s, self.kinds)))
        s2 = R.normalize(basics_ideas()[0]["script"], R.BASICS)
        s2["caption"] += "プロフィールのリンクから"
        self.assertTrue(any(e.startswith("[宣伝]") for e in R.validate(s2, self.kinds)))

    def test_unknown_series_from_file_fails(self):
        bad = json.loads(json.dumps(basics_ideas()[:1]))
        bad[0]["script"]["series"] = "サーフィン基本"
        with contextlib.redirect_stdout(io.StringIO()):
            _, errs = A.check_file_ideas(bad, self.kinds, url_check=False)
        self.assertTrue(any("series" in e for e in errs))


if __name__ == "__main__":
    unittest.main()
