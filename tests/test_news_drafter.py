"""news_drafter/（引用ニュースの下書き）の、Claude と本物の API を使わない確認。

- 偽の claude（引数と環境変数を記録して、決まった JSON を返す）で draft を通し、
  Claude のプロセスに PATH・HOME・LANG・トークン以外の環境変数が渡らないこと、閉じ込めのフラグが付くことを見る
- ログ（標準出力・標準エラー）に、候補の題・本文・下書きの文章・鍵・API の応答本文が出ないことを見る
- fetch / publish は手元の HTTP サーバーに向けて動かす（鍵がヘッダーで届くこと、失敗の本文を出さないこと）
- トークンが無いときは Claude を起動せずに失敗すること
node が無い環境では飛ばす。
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DRAFTER = ROOT / "news_drafter"
RUN = DRAFTER / "run_drafts.sh"

SECRET_TITLE = "ログに出てはいけない候補の題ABCDEF"
SECRET_SUMMARY = "ログに出てはいけない要約の文章GHIJKL"
SECRET_BODY_LINE = "試験の記事の本文で、ログには出しません。"
FAKE_TOKEN = "sk-ant-oat01-FAKE-TOKEN-FOR-TEST-ONLY"
CRON_SECRET = "cron-secret-for-test-XYZ"
READER_SECRET = "reader-secret-for-test-XYZ"
ERROR_BODY = "API-ERROR-BODY-MUST-NOT-BE-LOGGED"

FACTS = {
    "topics": [
        {
            "candidate_ids": ["c1"],
            "section": "domestic",
            "org_name": "試験株式会社",
            "facts": [{"text": "試験の大会は12月に開く", "source_quote": "12月に開催"}],
            "unknowns": [],
        }
    ]
}
DRAFTS = {
    "drafts": [
        {
            "candidate_ids": ["c1"],
            "slug": "test-article",
            "kind": "quote",
            "section": "domestic",
            "category": "国内・大会",
            "title": "試験の大会は12月に",
            "summary": "試験の発表です。",
            "body_md": "## 概要\n" + SECRET_BODY_LINE * 20,
            "used_facts": [0],
        },
        {  # 短すぎて見送り（length）
            "candidate_ids": ["c1"],
            "slug": "too-short",
            "kind": "quote",
            "section": "domestic",
            "category": "国内・大会",
            "title": "短い",
            "summary": "短い",
            "body_md": "短い本文",
            "used_facts": [0],
        },
    ]
}


def fake_claude(path: Path, record: Path) -> None:
    """引数・環境変数・作業フォルダを record に書き、スキーマに合わせて drafts か facts を返す偽の claude。"""
    facts = json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 1,
                        "structured_output": FACTS}, ensure_ascii=False)
    drafts = json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 1,
                         "structured_output": DRAFTS}, ensure_ascii=False)
    path.write_text(
        "#!/bin/bash\n"
        f"{{ printf 'ARGS'; printf ' [%s]' \"$@\"; echo; echo \"PWD=$PWD\"; ls -A \"$PWD\" | sed 's/^/FILE=/';"
        f" /usr/bin/env | sed 's/^/ENV=/'; }} >> '{record}'\n"
        'case "$*" in\n'
        f"  *'\"drafts\"'*) cat <<'J'\n{drafts}\nJ\n  ;;\n"
        f"  *) cat <<'J'\n{facts}\nJ\n  ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class _Handler(BaseHTTPRequestHandler):
    seen: list = []
    post_status = 201

    def log_message(self, *a):  # noqa: D401 — 標準エラーに出さない
        pass

    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        _Handler.seen.append(("GET", self.path, self.headers.get("authorization")))
        if self.path.startswith("/internal/news/candidates"):
            self._send(200, {"candidates": [
                {"id": "c1", "feed": "prtimes", "publisher": "PR TIMES", "title": SECRET_TITLE,
                 # 本文を取りに行かないよう、許可していないドメインにする
                 "url": "https://example.invalid/release/1", "published_at": "2026-11-30T00:00:00Z",
                 "summary": SECRET_SUMMARY},
                {"id": "c2", "feed": "prtimes", "publisher": "PR TIMES", "title": "公開済み",
                 "url": "https://example.invalid/release/done", "published_at": "2026-11-29T00:00:00Z", "summary": ""},
            ]})
        elif self.path.startswith("/news/articles"):
            self._send(200, {"articles": [{"source_urls": ["https://example.invalid/release/done"]}]})
        else:
            self._send(404, {"error": ERROR_BODY})

    def do_POST(self):
        n = int(self.headers.get("content-length", 0))
        body = json.loads(self.rfile.read(n))
        _Handler.seen.append(("POST", self.path, self.headers.get("authorization"), body))
        if _Handler.post_status >= 400:
            self._send(_Handler.post_status, {"error": ERROR_BODY})
        else:
            self._send(201, {"url": "https://wavehack.surf/news/" + body["article"]["slug"], "review": False})


@unittest.skipUnless(shutil.which("node") and shutil.which("bash"), "node と bash が要る")
class NewsDrafterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.work = self.tmp / "work"
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.record = self.tmp / "claude_record.txt"
        fake_claude(self.bin / "claude", self.record)
        _Handler.seen = []
        _Handler.post_status = 201
        self.server = HTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_step(self, step, extra_env=None, *args):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.tmp), "NEWS_WORK_DIR": str(self.work),
               "CLAUDE_BIN_DIR": str(self.bin), "UNRELATED_SECRET": "unrelated-secret-value"}
        env.update(extra_env or {})
        return subprocess.run(["bash", str(RUN), step, *args], env=env, capture_output=True, text=True, timeout=120)

    def assert_clean_log(self, p):
        log = p.stdout + p.stderr
        for s in (SECRET_TITLE, SECRET_SUMMARY, SECRET_BODY_LINE, FAKE_TOKEN, CRON_SECRET, READER_SECRET, ERROR_BODY,
                  "example.invalid", "試験株式会社", "試験の大会"):
            self.assertNotIn(s, log, f"ログに出てはいけないもの: {s}")

    def fetch(self):
        p = self.run_step("fetch", {"WAVEHACK_API_URL": self.base, "WAVEHACK_CRON_SECRET": CRON_SECRET,
                                    "NEWS_WORKER_URL": self.base, "NEWS_READER_SECRET": READER_SECRET})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assert_clean_log(p)
        return p

    def test_fetch_draft_publish(self):
        p = self.fetch()
        self.assertIn("材料 1 件", p.stdout)  # 公開済みと同じ出典は除かれる
        self.assertIn("skipped_domain=1", p.stdout)
        auth = {s[1].split("?")[0]: s[2] for s in _Handler.seen}
        self.assertEqual(auth["/internal/news/candidates"], f"Bearer {READER_SECRET}")
        self.assertEqual(auth["/news/articles"], f"Bearer {CRON_SECRET}")

        p = self.run_step("draft", {"CLAUDE_CODE_OAUTH_TOKEN": FAKE_TOKEN,
                                    "WAVEHACK_CRON_SECRET": CRON_SECRET, "NEWS_READER_SECRET": READER_SECRET})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assert_clean_log(p)
        self.assertIn("下書き 2 件 / 送れる 1 件 / 見送り 1 件（length=1）", p.stdout)

        rec = self.record.read_text(encoding="utf-8")
        self.assertEqual(rec.count("ARGS"), 2)
        envs = [line[4:] for line in rec.splitlines() if line.startswith("ENV=")]
        keys = {e.split("=", 1)[0] for e in envs}
        allowed = {"PATH", "HOME", "LANG", "CLAUDE_CODE_OAUTH_TOKEN", "DISABLE_AUTOUPDATER",
                   "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "PWD", "SHLVL", "_", "OLDPWD"}
        self.assertTrue(keys <= allowed, f"Claude に渡った余計な環境変数: {keys - allowed}")
        self.assertIn(f"CLAUDE_CODE_OAUTH_TOKEN={FAKE_TOKEN}", envs)
        self.assertNotIn(CRON_SECRET, rec)
        self.assertNotIn(READER_SECRET, rec)
        self.assertNotIn("unrelated-secret-value", rec)
        self.assertNotIn("FILE=", rec)  # 作業フォルダは空
        for flag in ("[--restricted]", "[--safe-mode]", "[--tools] []", "[--permission-mode] [dontAsk]",
                     "[--strict-mcp-config]", '[--mcp-config] [{"mcpServers":{}}]', "[--no-session-persistence]"):
            self.assertIn(flag, rec)
        self.assertNotIn(FAKE_TOKEN, " ".join(line for line in rec.splitlines() if line.startswith("ARGS")))

        p = self.run_step("publish", {"WAVEHACK_API_URL": self.base, "WAVEHACK_CRON_SECRET": CRON_SECRET}, "--dry-run")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertFalse([s for s in _Handler.seen if s[0] == "POST"])

        p = self.run_step("publish", {"WAVEHACK_API_URL": self.base, "WAVEHACK_CRON_SECRET": CRON_SECRET})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assert_clean_log(p)
        self.assertIn("1件目 公開 https://wavehack.surf/news/test-article", p.stdout)
        self.assertIn("2件目 見送り: length", p.stdout)
        posts = [s for s in _Handler.seen if s[0] == "POST"]
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0][2], f"Bearer {CRON_SECRET}")
        self.assertEqual(posts[0][3]["article"]["sources"][0]["url"], "https://example.invalid/release/1")

        _Handler.post_status = 500
        p = self.run_step("publish", {"WAVEHACK_API_URL": self.base, "WAVEHACK_CRON_SECRET": CRON_SECRET})
        self.assertNotEqual(p.returncode, 0)
        self.assert_clean_log(p)
        self.assertIn("1件目 失敗: HTTP 500", p.stdout)

    def test_draft_without_token_does_not_start_claude(self):
        self.fetch()
        p = self.run_step("draft", {"CLAUDE_CODE_OAUTH_TOKEN": ""})
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("CLAUDE_CODE_OAUTH_TOKEN がありません", p.stderr)
        self.assertFalse(self.record.exists())

    def test_fetch_failure_logs_status_only(self):
        p = self.run_step("fetch", {"WAVEHACK_API_URL": self.base + "/nope", "WAVEHACK_CRON_SECRET": CRON_SECRET,
                                    "NEWS_WORKER_URL": self.base + "/nope", "NEWS_READER_SECRET": READER_SECRET})
        self.assertNotEqual(p.returncode, 0)
        self.assert_clean_log(p)
        self.assertIn("HTTP 404", p.stdout)

    def test_sandbox_test_without_token(self):
        p = subprocess.run(["bash", str(DRAFTER / "test_sandbox.sh")], capture_output=True, text=True, timeout=60,
                           env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.tmp),
                                "CLAUDE_BIN_DIR": str(self.bin)})
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("CLAUDE_CODE_OAUTH_TOKEN がありません", p.stderr)
        self.assertFalse(self.record.exists())

    def test_check_drafts_selftest(self):
        p = subprocess.run(["node", str(DRAFTER / "check_drafts.mjs"), "selftest"], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)


if __name__ == "__main__":
    unittest.main()
