"""Facebook ページへのリール同時投稿（social/fb_reels.py）と、週次リール・教育シリーズからの呼び出しのテスト。
Graph API・rupload はすべてモック（本番には何も送らない）。

  python3 -m unittest tests.test_fb_reels -v
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "social"))
sys.path.insert(0, str(ROOT / "reel"))
sys.path.insert(0, str(ROOT / "edu"))
os.environ.setdefault("IG_USER_ID", "test")
os.environ.setdefault("IG_ACCESS_TOKEN", "test")
import fb_reels as F  # noqa: E402

TOKEN = "EAAsecretPageToken123"
ENV = {"FB_PAGE_TOKEN": TOKEN + "\n", "FB_REELS_ENABLED": "true", "FB_PAGE_ID": "", "FB_API_VERSION": "v26.0"}


class Resp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeGraph:
    """urlopen の代わり。送られたリクエストを記録し、URL と段階ごとに応答を返す。"""

    def __init__(self, reels=None, fail=None):
        self.calls = []
        self.reels = reels or []  # 既存の description
        self.fail = list(fail or [])  # 順に投げる例外（None は正常）

    def __call__(self, req, timeout=None):
        body = req.data if isinstance(req.data, bytes) else b""
        self.calls.append({"method": req.get_method(), "url": req.full_url, "headers": dict(req.header_items()), "data": body})
        if self.fail:
            e = self.fail.pop(0)
            if e is not None:
                raise e
        url = req.full_url
        if req.get_method() == "GET" and "/video_reels" in url:
            return Resp(json.dumps({"data": [{"id": str(i), "description": d} for i, d in enumerate(self.reels)]}).encode())
        if "rupload.facebook.com" in url:
            return Resp(b'{"success": true}')
        params = urllib.parse.parse_qs(body.decode())
        if params.get("upload_phase") == ["start"]:
            return Resp(b'{"video_id": "vid42", "upload_url": "https://rupload.facebook.com/video-upload/v26.0/vid42"}')
        if params.get("upload_phase") == ["finish"]:
            self.reels.append(params["description"][0])
            return Resp(b'{"success": true}')
        raise AssertionError(f"想定外のリクエスト {url}")

    def posts(self):
        return [c for c in self.calls if c["method"] == "POST"]


def http_error(code):
    return urllib.error.HTTPError("https://graph.facebook.com/x", code, "err", {}, io.BytesIO(b'{"error":{"message":"boom"}}'))


class FBReelsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.video = Path(self.tmp.name) / "a.mp4"
        self.video.write_bytes(b"\x00mp4data")
        self.text = "🌊 今週末の千葉北エリア｜志田下（11/29〜30）\n\n本文 #wavehack"

    def tearDown(self):
        self.tmp.cleanup()

    def run_crosspost(self, graph, env=ENV):
        out = io.StringIO()
        self.notes, self.sleeps = [], []
        with patch.dict(os.environ, env), patch.object(F.urllib.request, "urlopen", graph), \
                patch.object(F.time, "sleep", self.sleeps.append), \
                patch.object(F.slack_files, "notify", lambda t, **k: self.notes.append(t) or True), \
                contextlib.redirect_stdout(out):
            r = F.crosspost(self.video, self.text)
        return r, out.getvalue()

    def test_publish_flow_start_upload_finish(self):
        g = FakeGraph()
        r, _ = self.run_crosspost(g)
        self.assertEqual(r, "vid42")
        get, start, up, fin = g.calls
        self.assertIn("/1340551445812528/video_reels", get["url"])
        self.assertEqual(start["url"], "https://graph.facebook.com/v26.0/1340551445812528/video_reels")
        self.assertEqual(urllib.parse.parse_qs(start["data"].decode()), {"upload_phase": ["start"]})
        self.assertEqual(up["url"], "https://rupload.facebook.com/video-upload/v26.0/vid42")
        self.assertEqual(up["data"], b"\x00mp4data")
        self.assertEqual(up["headers"]["Offset"], "0")
        self.assertEqual(up["headers"]["File_size"], str(len(b"\x00mp4data")))
        q = urllib.parse.parse_qs(fin["data"].decode())
        self.assertEqual(q["upload_phase"], ["finish"])
        self.assertEqual(q["video_id"], ["vid42"])
        self.assertEqual(q["video_state"], ["PUBLISHED"])
        self.assertEqual(q["description"], [self.text])

    def test_token_is_stripped_and_only_in_header(self):
        g = FakeGraph(fail=[http_error(400)])
        _, log = self.run_crosspost(g)
        for c in g.calls:
            self.assertEqual(c["headers"]["Authorization"], f"OAuth {TOKEN}")  # 改行は落とす
            self.assertNotIn(TOKEN, c["url"])
        self.assertNotIn(TOKEN, log)

    def test_disabled_without_flag_or_token(self):
        for env in ({**ENV, "FB_REELS_ENABLED": ""}, {**ENV, "FB_REELS_ENABLED": "false"}, {**ENV, "FB_PAGE_TOKEN": " "}):
            g = FakeGraph()
            r, _ = self.run_crosspost(g, env)
            self.assertIsNone(r)
            self.assertEqual(g.calls, [])

    def test_skip_when_same_first_line_already_on_page(self):
        g = FakeGraph(reels=[self.text.split("\n")[0] + "\n\n古い本文"])
        r, log = self.run_crosspost(g)
        self.assertEqual(r, "posted")
        self.assertEqual(g.posts(), [])
        self.assertIn("投稿済み", log)

    def test_rerun_does_not_post_twice(self):
        g = FakeGraph()
        self.assertEqual(self.run_crosspost(g)[0], "vid42")
        self.assertEqual(self.run_crosspost(g)[0], "posted")
        self.assertEqual(sum(1 for c in g.posts() if b"finish" in c["data"]), 1)

    def test_retries_5xx_and_timeout(self):
        g = FakeGraph(fail=[None, http_error(503), TimeoutError("timed out")])  # GET ok → start 503 → start timeout → ok
        r, _ = self.run_crosspost(g)
        self.assertEqual(r, "vid42")
        self.assertEqual(sum(1 for c in g.posts() if b"upload_phase=start" in c["data"]), 3)

    def test_4xx_is_retried_once_after_wait(self):
        # API 呼び出し単位では 4xx を再試行しないが、crosspost 全体は 60秒待って1回だけやり直す
        g = FakeGraph(fail=[None, http_error(400)])
        r, log = self.run_crosspost(g)
        self.assertEqual(r, "vid42")
        self.assertIn(F.RETRY_AFTER_SEC, self.sleeps)
        self.assertEqual(sum(1 for c in g.posts() if b"upload_phase=start" in c["data"]), 2)
        self.assertEqual(sum(1 for c in g.calls if c["method"] == "GET"), 2)  # やり直しの前にも投稿済みか確かめる
        self.assertIn("::warning::", log)
        self.assertEqual(self.notes, [])

    def test_retry_skips_when_first_attempt_actually_published(self):
        # 1回目の finish が応答だけ失敗して実は公開されていた → やり直しの前の確認で気づき、二重投稿しない
        g = FakeGraph()
        orig = g.__call__

        def flaky(req, timeout=None):
            res = orig(req, timeout)
            if b"upload_phase=finish" in (req.data or b"") and len(g.reels) == 1:
                raise http_error(400)
            return res
        r, _ = self.run_crosspost(flaky)
        self.assertEqual(r, "posted")
        self.assertEqual(len(g.reels), 1)
        self.assertEqual(self.notes, [])

    def test_gives_up_after_retry_and_notifies_slack(self):
        g = FakeGraph(fail=[http_error(500)] * 6)  # 1回目（3回試行）・やり直し（3回試行）とも GET で落ちる
        r, log = self.run_crosspost(g)
        self.assertIsNone(r)
        self.assertEqual(len(g.calls), 6)
        self.assertIn("Instagram は続行", log)
        self.assertEqual(len(self.notes), 1)
        self.assertTrue(self.notes[0].startswith("FB投稿失敗: " + self.text.split("\n")[0] + " / "))
        self.assertNotIn(TOKEN, self.notes[0])

    def test_disabled_does_not_notify(self):
        self.run_crosspost(FakeGraph(), {**ENV, "FB_REELS_ENABLED": ""})
        self.assertEqual(self.notes, [])


class WeeklyReelIntegrationTests(unittest.TestCase):
    """publish_reels.main: Instagram が成功した地点だけ Facebook にも出し、FB の結果で終了コードを変えない。"""

    def setUp(self):
        import publish_reels
        self.R = publish_reels
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        day = {"t": "6時", "h": 1.0, "per": 8, "score": 60, "swell": "南東", "wind": "北", "wms": 2}
        self.data = {"period": "11/29〜30", "saturday": "2026-11-28", "points": [
            {"name": n, "group": "千葉北", "members": [{"sat": 60, "sun": 50}], "days": {"sat": [day], "sun": [day]}}
            for n in ("志田下", "一宮")]}
        (d / "data.json").write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
        (d / "v").mkdir()
        for n in ("志田下", "一宮"):
            (d / "v" / f"{n}.mp4").write_bytes(b"x")
        self.d = d

    def tearDown(self):
        self.tmp.cleanup()

    def run_main(self, ig_ok, fb):
        R = self.R

        class IG:
            def recent_captions(self, limit=50):
                return []

            def publish_reel(self, video, text, cover_url=None):
                if not ig_ok(video):
                    raise SystemExit("ig down")
                return "ig1"

        argv = ["publish_reels.py", "--data", str(self.d / "data.json"), "--video-dir", str(self.d / "v"),
                "--retries", "1", "--interval-min", "0"]
        with patch.object(sys, "argv", argv), patch.object(R, "IG", IG), patch.object(R.time, "sleep", lambda s: None), \
                patch.object(R, "_thursday_19", lambda d: None), patch.object(R.fb_reels, "crosspost", fb), \
                contextlib.redirect_stdout(io.StringIO()):
            return R.main()

    def test_crosspost_after_ig_success_only(self):
        calls = []
        rc = self.run_main(lambda v: v.stem == "志田下", lambda v, t: calls.append((v.name, t.split("\n")[0])))
        self.assertEqual(rc, 1)  # 一宮は IG 失敗
        self.assertEqual([c[0] for c in calls], ["志田下.mp4"])
        self.assertIn("志田下", calls[0][1])

    def test_fb_failure_does_not_change_result(self):
        rc = self.run_main(lambda v: True, lambda v, t: None)
        self.assertEqual(rc, 0)


class EduIntegrationTests(unittest.TestCase):
    """publish_edu.do_publish: IG 投稿後に同じ動画・キャプションで FB にも出す。FB が落ちても published のまま。"""

    def setUp(self):
        import publish_edu
        self.P = publish_edu
        self.ep = {"no": 12, "title": "周期の話", "caption": "本文", "source": "気象庁", "scenes": []}

    def make(self, ig_found=None):
        P = self.P
        ep = self.ep

        class Api:
            posted_calls = []

            def get_idea(self, i):
                return {"id": i, "status": "preview", "episode_no": ep["no"]}

            def posted(self, *a):
                self.posted_calls.append(a)

            def failed(self, *a):
                raise AssertionError("failed は呼ばれない")

        return Api(), P

    def test_published_then_crosspost(self):
        api, P = self.make()
        calls = []
        with patch.object(P, "recent_media", lambda ig, limit=100: []), \
                patch.object(P, "publish", lambda *a, **k: "m1"), \
                patch.object(P.fb_reels, "crosspost", lambda v, t: calls.append((v, t))), \
                contextlib.redirect_stdout(io.StringIO()):
            class IG:
                v = "v26.0"

                def _req(self, *a, **k):
                    return {"permalink": "https://instagram.com/p/x"}
            r = P.do_publish(api, IG(), "a", self.ep, Path("ep12.mp4"), 2500)
        self.assertEqual(r, "published")
        self.assertEqual(calls, [(Path("ep12.mp4"), P.caption(self.ep))])

    def test_fb_down_keeps_published(self):
        api, P = self.make()
        g = FakeGraph(fail=[http_error(500)] * 6)
        with patch.dict(os.environ, ENV), patch.object(F.urllib.request, "urlopen", g), patch.object(F.time, "sleep", lambda s: None), \
                patch.object(F.slack_files, "notify", lambda t, **k: True), \
                patch.object(P, "recent_media", lambda ig, limit=100: []), patch.object(P, "publish", lambda *a, **k: "m1"), \
                contextlib.redirect_stdout(io.StringIO()):
            class IG:
                v = "v26.0"

                def _req(self, *a, **k):
                    return {"permalink": ""}
            self.assertEqual(P.do_publish(api, IG(), "a", self.ep, Path("ep12.mp4"), 2500), "published")

    def test_recorded_path_also_crossposts_with_dedup(self):
        api, P = self.make()
        head = P.first_line(P.caption(self.ep))
        calls = []
        with patch.object(P, "recent_media", lambda ig, limit=100: [{"id": "m0", "caption": head, "permalink": "p"}]), \
                patch.object(P.fb_reels, "crosspost", lambda v, t: calls.append(t)), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(P.do_publish(api, object(), "a", self.ep, Path("ep12.mp4"), 2500), "recorded")
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
