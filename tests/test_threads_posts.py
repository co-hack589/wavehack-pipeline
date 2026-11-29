"""Threads へのクロス投稿（social/threads_posts.py）と、週次リール・教育シリーズからの呼び出し、Slack 通知のテスト。
Threads API・R2・Slack はすべてモック（本番には何も送らない）。

  python3 -m unittest tests.test_threads_posts -v
"""
import contextlib
import io
import json
import os
import subprocess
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
import slack_files  # noqa: E402
import threads_posts as T  # noqa: E402

TOKEN = "THAAsecretThreadsToken456"
ENV = {"THREADS_ACCESS_TOKEN": TOKEN + "\n", "THREADS_ENABLED": "true", "THREADS_VIDEO_BASE_URL": ""}
VIDEO_URL_PREFIX = "https://wavehack.surf/api/social/threads-"


class Resp(io.BytesIO):
    def __init__(self, data=b"", status=200, ctype="application/json"):
        super().__init__(data)
        self.status = status
        self.headers = {"Content-Type": ctype}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def http_error(code):
    return urllib.error.HTTPError("https://graph.threads.net/x", code, "err", {}, io.BytesIO(b'{"error":{"message":"boom"}}'))


class FakeThreads:
    """urlopen の代わり。Threads API と動画 URL の確認に応答し、送られたリクエストを記録する。"""

    def __init__(self, posts=None, fail=None, statuses=None, video_ctype="video/mp4"):
        self.calls = []
        self.posts = list(posts or [])  # 既存の text
        self.fail = list(fail or [])
        self.statuses = list(statuses or ["IN_PROGRESS", "FINISHED"])
        self.video_ctype = video_ctype
        self.pending = {}

    def __call__(self, req, timeout=None):
        if isinstance(req, str):
            req = urllib.request.Request(req)
        body = req.data if isinstance(req.data, bytes) else b""
        url = req.full_url
        self.calls.append({"method": req.get_method(), "url": url, "data": body, "headers": dict(req.header_items())})
        if url.startswith(VIDEO_URL_PREFIX):
            return Resp(b"\x00", 206, self.video_ctype)
        if self.fail:
            e = self.fail.pop(0)
            if e is not None:
                raise e
        path = urllib.parse.urlparse(url).path
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query) if req.get_method() == "GET" else urllib.parse.parse_qs(body.decode())
        assert q.get("access_token") == [TOKEN], "トークンは strip して送る"
        if path == "/refresh_access_token":
            return Resp(json.dumps({"access_token": "THAAnewToken789", "token_type": "bearer", "expires_in": 5183944}).encode())
        if req.get_method() == "GET" and path == "/v1.0/me/threads":
            return Resp(json.dumps({"data": [{"id": str(i), "text": t, "timestamp": "2026-11-28T10:00:00+0000"}
                                             for i, t in enumerate(self.posts)]}).encode())
        if req.get_method() == "POST" and path == "/v1.0/me/threads":
            assert q["media_type"] == ["VIDEO"]
            self.pending["c1"] = q["text"][0]
            return Resp(b'{"id": "c1"}')
        if req.get_method() == "GET" and path == "/v1.0/c1":
            st = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
            return Resp(json.dumps({"status": st, "error_message": "bad video" if st == "ERROR" else None}).encode())
        if req.get_method() == "POST" and path == "/v1.0/me/threads_publish":
            self.posts.append(self.pending.pop(q["creation_id"][0]))
            return Resp(b'{"id": "t99"}')
        raise AssertionError(f"想定外のリクエスト {req.get_method()} {url}")

    def api_posts(self, path):
        return [c for c in self.calls if c["method"] == "POST" and urllib.parse.urlparse(c["url"]).path == path]


class TextTests(unittest.TestCase):
    def test_keeps_only_first_hashtag_of_trailing_tag_line(self):
        t = "🌊 今週末の千葉北エリア｜志田下（11/29〜30）\n\n本文\n\n#波情報 #波予報 #サーフィン #wavehack"
        self.assertEqual(T.threads_text(t), "🌊 今週末の千葉北エリア｜志田下（11/29〜30）\n\n本文\n\n#波情報")

    def test_no_tag_line_unchanged(self):
        t = "見出し\n\n本文 #inline も残す"
        self.assertEqual(T.threads_text(t), t)

    def test_truncates_to_500_and_keeps_head_and_tag(self):
        t = "🌊 見出し\n\n" + "あ" * 800 + "\n\n#波予報の読み方 #波情報"
        out = T.threads_text(t)
        self.assertLessEqual(T.tlen(out), 500)
        self.assertTrue(out.startswith("🌊 見出し\n"))
        self.assertTrue(out.endswith("…\n\n#波予報の読み方"))

    def test_real_captions_fit(self):
        import publish_edu
        import publish_reels
        ep = {"no": 12, "title": "周期の話", "caption": "本文" * 300, "source": "気象庁", "next": "風", "scenes": []}
        day = {"t": "6時", "h": 1.0, "per": 8, "score": 60, "swell": "南東", "wind": "北", "wms": 2}
        P = {"name": "志田下", "group": "千葉北", "members": [{"sat": 60, "sun": 50}], "days": {"sat": [day], "sun": [day]}}
        for cap in (publish_edu.caption(ep), publish_reels.caption({"period": "11/29〜30"}, P)):
            out = T.threads_text(cap)
            self.assertLessEqual(T.tlen(out), 500)
            self.assertEqual(T.first_line(out), T.first_line(cap))  # 重複判定に使う1行目は変えない
            self.assertEqual(len(out.rstrip().split("\n")[-1].split()), 1)  # 末尾のタグは1個


class CrosspostTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.video = Path(self.tmp.name) / "a.mp4"
        self.video.write_bytes(b"\x00mp4data")
        self.text = "🌊 今週末の千葉北エリア｜志田下（11/29〜30）\n\n本文\n\n#波情報 #サーフィン #wavehack"

    def tearDown(self):
        self.tmp.cleanup()

    def run_crosspost(self, graph, env=ENV, upload_ok=True):
        out = io.StringIO()
        self.notes, self.sleeps, self.uploads = [], [], []

        def fake_run(cmd, **kw):
            self.uploads.append(cmd)
            if not upload_ok:
                raise subprocess.CalledProcessError(1, cmd, stderr=b"wrangler auth error")
            return subprocess.CompletedProcess(cmd, 0)
        with patch.dict(os.environ, env), patch.object(T.urllib.request, "urlopen", graph), \
                patch.object(T.subprocess, "run", fake_run), patch.object(T.time, "sleep", self.sleeps.append), \
                patch.object(T.slack_files, "notify", lambda t, **k: self.notes.append(t) or True), \
                contextlib.redirect_stdout(out):
            r = T.crosspost(self.video, self.text)
        return r, out.getvalue()

    def test_publish_flow(self):
        g = FakeThreads()
        r, log = self.run_crosspost(g)
        self.assertEqual(r, "t99")
        self.assertEqual(len(self.uploads), 1)
        key = T.video_key(self.video)
        self.assertRegex(key, r"^[a-z0-9-]{1,64}\.mp4$")
        self.assertIn(f"wavehack-data/social/{key}", self.uploads[0])
        create = urllib.parse.parse_qs(g.api_posts("/v1.0/me/threads")[0]["data"].decode())
        self.assertEqual(create["video_url"], [f"https://wavehack.surf/api/social/{key}"])
        self.assertEqual(create["text"], [T.threads_text(self.text)])
        self.assertEqual(urllib.parse.parse_qs(g.api_posts("/v1.0/me/threads_publish")[0]["data"].decode())["creation_id"], ["c1"])
        self.assertEqual(self.notes, [])
        self.assertIn(T.POLL_SEC, self.sleeps)  # IN_PROGRESS の間は待つ

    def test_token_never_in_log_or_notice(self):
        g = FakeThreads(fail=[http_error(400)] * 2)
        _, log = self.run_crosspost(g)
        self.assertNotIn(TOKEN, log)
        self.assertNotIn(TOKEN, " ".join(self.notes))

    def test_disabled_without_flag_or_token(self):
        for env in ({**ENV, "THREADS_ENABLED": ""}, {**ENV, "THREADS_ENABLED": "false"}, {**ENV, "THREADS_ACCESS_TOKEN": " "}):
            g = FakeThreads()
            r, _ = self.run_crosspost(g, env)
            self.assertIsNone(r)
            self.assertEqual(g.calls, [])
            self.assertEqual(self.uploads, [])
            self.assertEqual(self.notes, [])

    def test_skip_when_already_posted(self):
        g = FakeThreads(posts=[self.text.split("\n")[0] + "\n\n古い本文"])
        r, log = self.run_crosspost(g)
        self.assertEqual(r, "posted")
        self.assertEqual(self.uploads, [])
        self.assertEqual(g.api_posts("/v1.0/me/threads"), [])

    def test_rerun_does_not_post_twice(self):
        g = FakeThreads()
        self.assertEqual(self.run_crosspost(g)[0], "t99")
        self.assertEqual(self.run_crosspost(g)[0], "posted")
        self.assertEqual(len(g.api_posts("/v1.0/me/threads_publish")), 1)

    def test_container_error_retries_once_then_succeeds(self):
        g = FakeThreads(statuses=["ERROR"])
        orig = g.__call__
        state = {"n": 0}

        def flip(req, timeout=None):
            if isinstance(req, urllib.request.Request) and "/v1.0/c1" in req.full_url:
                state["n"] += 1
                if state["n"] > 1:
                    g.statuses = ["FINISHED"]
            return orig(req, timeout)
        r, log = self.run_crosspost(flip)
        self.assertEqual(r, "t99")
        self.assertIn(T.RETRY_AFTER_SEC, self.sleeps)
        self.assertEqual(len(g.api_posts("/v1.0/me/threads")), 2)
        self.assertEqual(self.notes, [])

    def test_container_timeout_gives_up_and_notifies(self):
        g = FakeThreads(statuses=["IN_PROGRESS"])
        clock = iter(range(0, 10**6, 100))
        with patch.object(T.time, "monotonic", lambda: next(clock)):
            r, log = self.run_crosspost(g)
        self.assertIsNone(r)
        self.assertEqual(len(self.notes), 1)
        self.assertTrue(self.notes[0].startswith("Threads投稿失敗: " + self.text.split("\n")[0] + " / "))
        self.assertIn("Instagram は続行", log)

    def test_video_url_not_serving_video_is_failure(self):
        g = FakeThreads(video_ctype="image/jpeg")  # /api/social が mp4 未対応
        r, log = self.run_crosspost(g)
        self.assertIsNone(r)
        self.assertEqual(g.api_posts("/v1.0/me/threads"), [])
        self.assertEqual(len(self.notes), 1)
        self.assertIn("mp4 未対応", self.notes[0])

    def test_upload_failure_never_raises(self):
        r, log = self.run_crosspost(FakeThreads(), upload_ok=False)
        self.assertIsNone(r)
        self.assertIn("wrangler auth error", log)
        self.assertEqual(len(self.uploads), 2)
        self.assertEqual(len(self.notes), 1)

    def test_publish_5xx_checks_before_publishing_again(self):
        # threads_publish が 5xx でも実は公開されていたら、もう一度 publish しない
        g = FakeThreads()
        orig = g.__call__

        def flaky(req, timeout=None):
            res = orig(req, timeout)
            if isinstance(req, urllib.request.Request) and req.full_url.endswith("/me/threads_publish"):
                raise http_error(502)
            return res
        r, _ = self.run_crosspost(flaky)
        self.assertEqual(r, "posted")
        self.assertEqual(len(g.api_posts("/v1.0/me/threads_publish")), 1)


class RefreshTests(unittest.TestCase):
    def test_refresh_masks_and_writes_file(self):
        g = FakeThreads()
        with tempfile.TemporaryDirectory() as d:
            out_file, gh_out = Path(d) / "tok", Path(d) / "gh_out"
            out = io.StringIO()
            with patch.dict(os.environ, {**ENV, "GITHUB_OUTPUT": str(gh_out)}), \
                    patch.object(T.urllib.request, "urlopen", g), contextlib.redirect_stdout(out):
                rc = T.cmd_refresh(out_file)
            self.assertEqual(rc, 0)
            self.assertEqual(out_file.read_text(), "THAAnewToken789")
            self.assertEqual(out_file.stat().st_mode & 0o777, 0o600)
            self.assertIn("expires_days=59", gh_out.read_text())
            log = out.getvalue()
            self.assertIn("::add-mask::THAAnewToken789", log)
            # 値はマスク指示の行にしか出さない
            self.assertEqual([ln for ln in log.splitlines() if "THAAnewToken789" in ln and not ln.startswith("::add-mask::")], [])
            self.assertEqual([ln for ln in log.splitlines() if TOKEN in ln and not ln.startswith("::add-mask::")], [])
        url = g.calls[0]["url"]
        self.assertTrue(url.startswith("https://graph.threads.net/refresh_access_token?"))
        self.assertIn("grant_type=th_refresh_token", url)

    def test_refresh_error_hides_token(self):
        g = FakeThreads(fail=[http_error(400)])
        with tempfile.TemporaryDirectory() as d:
            out = io.StringIO()
            with patch.dict(os.environ, ENV), patch.object(T.urllib.request, "urlopen", g), contextlib.redirect_stdout(out):
                rc = T.cmd_refresh(Path(d) / "tok")
            self.assertEqual(rc, 1)
            self.assertFalse((Path(d) / "tok").exists())
        self.assertNotIn(TOKEN, "\n".join(ln for ln in out.getvalue().splitlines() if not ln.startswith("::add-mask::")))


class SlackNotifyTests(unittest.TestCase):
    def test_posts_to_instagram_channel(self):
        sent = []

        def fake(req, timeout=None):
            sent.append((req.full_url, urllib.parse.parse_qs(req.data.decode()), dict(req.header_items())))
            return Resp(b'{"ok": true}')
        with patch.object(slack_files.urllib.request, "urlopen", fake), contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(slack_files.notify("FB投稿失敗: x / y", token="xoxb-1"))
        url, q, h = sent[0]
        self.assertEqual(url, "https://slack.com/api/chat.postMessage")
        self.assertEqual(q["channel"], ["C0CHT8PFG7Q"])
        self.assertEqual(q["text"], ["<@U0BF56SAFQV> FB投稿失敗: x / y"])

    def test_owner_mention_once_and_env_override(self):
        with patch.dict(os.environ, {"SLACK_OWNER_MENTION_ID": "", "SLACK_ALERT_MENTION_ID": ""}):
            self.assertEqual(slack_files.with_owner_mention("a"), "<@U0BF56SAFQV> a")
            self.assertEqual(slack_files.with_owner_mention("<@U0BF56SAFQV> a"), "<@U0BF56SAFQV> a")
        with patch.dict(os.environ, {"SLACK_OWNER_MENTION_ID": "UOWNER"}):
            self.assertEqual(slack_files.with_owner_mention("a"), "<@UOWNER> a")

    def test_no_token_or_error_returns_false(self):
        with patch.dict(os.environ, {"SLACK_BOT_TOKEN": ""}), contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(slack_files.notify("x"))
        with patch.object(slack_files.urllib.request, "urlopen", lambda r, timeout=None: Resp(b'{"ok": false, "error": "not_in_channel"}')), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertFalse(slack_files.notify("x", token="xoxb-1"))
        self.assertIn("not_in_channel", out.getvalue())


class HookTests(unittest.TestCase):
    """IG 成功後に Threads にも出す（週次リール・教育シリーズ）。Threads の結果で IG の結果を変えない。"""

    def test_weekly_reel_crossposts_and_logs_threads_id(self):
        import publish_reels as R
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            day = {"t": "6時", "h": 1.0, "per": 8, "score": 60, "swell": "南東", "wind": "北", "wms": 2}
            data = {"period": "11/29〜30", "saturday": "2026-11-28", "points": [
                {"name": n, "group": "千葉北", "members": [{"sat": 60, "sun": 50}], "days": {"sat": [day], "sun": [day]}}
                for n in ("志田下", "一宮")]}
            (d / "data.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            (d / "v").mkdir()
            for n in ("志田下", "一宮"):
                (d / "v" / f"{n}.mp4").write_bytes(b"x")

            class IG:
                def recent_captions(self, limit=50):
                    return []

                def publish_reel(self, video, text, cover_url=None):
                    if video.stem == "一宮":
                        raise SystemExit("ig down")
                    return "ig1"
            calls = []
            argv = ["publish_reels.py", "--data", str(d / "data.json"), "--video-dir", str(d / "v"), "--retries", "1",
                    "--interval-min", "0", "--log", str(d / "log.jsonl")]
            with patch.object(sys, "argv", argv), patch.object(R, "IG", IG), patch.object(R.time, "sleep", lambda s: None), \
                    patch.object(R, "_thursday_19", lambda d: None), patch.object(R.fb_reels, "crosspost", lambda v, t: None), \
                    patch.object(R.threads_posts, "crosspost", lambda v, t: calls.append(v.name) or "t1"), \
                    contextlib.redirect_stdout(io.StringIO()):
                rc = R.main()
            self.assertEqual(rc, 1)  # 一宮は IG 失敗
            self.assertEqual(calls, ["志田下.mp4"])
            self.assertEqual(json.loads((d / "log.jsonl").read_text())["threads_id"], "t1")

    def test_edu_crossposts_after_publish_and_on_recorded(self):
        import publish_edu as P
        ep = {"no": 12, "title": "周期の話", "caption": "本文", "source": "気象庁", "scenes": []}

        class Api:
            def get_idea(self, i):
                return {"id": i, "status": "preview", "episode_no": 12}

            def posted(self, *a):
                pass

        class IG:
            v = "v26.0"

            def _req(self, *a, **k):
                return {"permalink": ""}
        calls = []
        with patch.object(P, "recent_media", lambda ig, limit=100: []), patch.object(P, "publish", lambda *a, **k: "m1"), \
                patch.object(P.fb_reels, "crosspost", lambda v, t: None), \
                patch.object(P.threads_posts, "crosspost", lambda v, t: calls.append(t)), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(P.do_publish(Api(), IG(), "a", ep, Path("ep12.mp4"), 2500), "published")
        head = P.first_line(P.caption(ep))
        with patch.object(P, "recent_media", lambda ig, limit=100: [{"id": "m0", "caption": head, "permalink": "p"}]), \
                patch.object(P.fb_reels, "crosspost", lambda v, t: None), \
                patch.object(P.threads_posts, "crosspost", lambda v, t: calls.append(t)), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(P.do_publish(Api(), IG(), "a", ep, Path("ep12.mp4"), 2500), "recorded")
        self.assertEqual(calls, [P.caption(ep)] * 2)


if __name__ == "__main__":
    unittest.main()
