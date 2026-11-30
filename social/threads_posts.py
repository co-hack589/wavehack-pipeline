"""Instagram に出したリールと同じ動画を、Threads（@wavehack_jp）にも動画投稿として出す。

Threads API（graph.threads.net/v1.0）:
  1. POST /me/threads  media_type=VIDEO video_url=<公開URL> text=<本文>   → {id: creation_id}
  2. GET  /{creation_id}?fields=status,error_message  が FINISHED になるまで待つ（最大5分）
  3. POST /me/threads_publish  creation_id                                  → {id}
  Threads は動画を自分で取りに来るので公開 URL が要る。Instagram / Facebook は rupload に本体を直接送っているため
  使い回せる URL は無い。そこで mp4 を R2 の wavehack-data/social/threads-<hash>.mp4 に置き、
  https://wavehack.surf/api/social/<file> で配信する（カバー画像と同じ経路）。
  投稿の前にその URL が動画を返すか確かめ、返さなければ（フロントの /api/social が mp4 未対応など）投稿しない。

本文: 500文字まで。末尾のハッシュタグの行は先頭の1個だけ残す（Threads のトピックタグは1投稿1個）。
  超える分は本文の途中を「…」で切る（1行目とタグは残す）。

環境変数:
  THREADS_ACCESS_TOKEN — Threads の長期トークン（Secret、60日で失効。threads-token-refresh.yml が週1回延長）。無ければ何もしない
  THREADS_ENABLED      — 'true' のときだけ投稿する（Variable、停止スイッチ）
  THREADS_VIDEO_BASE_URL — 既定 https://wavehack.surf/api/social
  CLOUDFLARE_ACCOUNT_ID / CLOUDFLARE_API_TOKEN — R2 に動画を置くため（wrangler）

Threads 側の失敗で Instagram の流れを止めないよう、crosspost() は例外を投げず警告を出すだけにする。
同じ投稿を2回出さないよう、自分の最近の投稿の本文1行目と照らしてから出す。
失敗したら60秒待って1回だけ再試行し、それでも駄目なら Slack #wave-hack-instagram に通知する（SLACK_BOT_TOKEN）。

トークン延長（ワークフロー用）:
  python social/threads_posts.py refresh --out FILE
    THREADS_ACCESS_TOKEN を延長し、新しいトークンを FILE（権限 600）に書く。値は ::add-mask:: してから扱い、出力しない。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import slack_files  # noqa: E402

API = "https://graph.threads.net/v1.0"
DEFAULT_VIDEO_BASE_URL = "https://wavehack.surf/api/social"  # wavehack-front の /api/social/[file] が R2 social/* を公開配信
MAX_LEN = 500
RETRY_WAITS = (30, 90)  # 5xx・通信断・タイムアウトのときの待ち（3回まで試す）
POLL_SEC = 10
POLL_MAX_SEC = 300
RETRY_AFTER_SEC = 60  # crosspost 全体が失敗したとき、もう1回試すまでの待ち


class ThreadsError(Exception):
    def __init__(self, status: int, msg: str):
        self.status = status
        super().__init__(msg)


def enabled() -> bool:
    return os.environ.get("THREADS_ENABLED", "").strip().lower() == "true" and bool(os.environ.get("THREADS_ACCESS_TOKEN", "").strip())


def first_line(text: str) -> str:
    return (text or "").split("\n", 1)[0].strip()


def tlen(s: str) -> int:
    """Threads の文字数の数え方に寄せた控えめな長さ。BMP 外（絵文字など）は 4 と数えて超過を避ける。"""
    return sum(4 if ord(c) > 0xFFFF else 1 for c in s)


def _is_tag_line(line: str) -> bool:
    words = line.split()
    return bool(words) and all(w.startswith("#") and len(w) > 1 for w in words)


def threads_text(text: str, limit: int = MAX_LEN) -> str:
    """Instagram のキャプションを Threads 用にする（タグは1個・500文字まで）。1行目は変えない（重複判定に使う）。"""
    lines = (text or "").rstrip().split("\n")
    tag = ""
    if len(lines) > 1 and _is_tag_line(lines[-1]):
        tag = lines.pop().split()[0]
        while lines and not lines[-1].strip():
            lines.pop()
    head, body = lines[0], "\n".join(lines[1:])
    tail = f"\n\n{tag}" if tag else ""

    def join(b: str) -> str:
        return head + (("\n" + b) if b else "") + tail

    out = join(body)
    if tlen(out) <= limit:
        return out
    room = limit - tlen(join("")) - 1 - 1  # 改行1 + 「…」1
    cut = ""
    for c in body:
        if tlen(cut) + tlen(c) > room:
            break
        cut += c
    out = join(cut.rstrip() + "…") if cut.strip() else join("")
    if tlen(out) > limit:  # 1行目だけで超える（実際には無い）
        out = head[: max(limit - 1, 0)] + "…"
    return out


class Threads:
    def __init__(self, token: str | None = None) -> None:
        # Secrets にコピペした値の末尾改行で不正にならないよう strip する
        self.token = (token or os.environ["THREADS_ACCESS_TOKEN"]).strip()

    def _safe(self, s: str) -> str:
        return s.replace(self.token, "***") if self.token else s

    def _req(self, method: str, path: str, params: dict | None = None, retry: bool = True, timeout: int = 120) -> dict:
        """トークンは GET はクエリ、POST は本文で送る。URL はクエリを落としてからしかログに出さない。"""
        q = {**(params or {}), "access_token": self.token}
        url = f"{API}/{path}"
        where = f"{method} {url}"
        data = None
        if method == "GET":
            url += "?" + urllib.parse.urlencode(q)
        else:
            data = urllib.parse.urlencode(q).encode()
        last: ThreadsError | None = None
        waits = RETRY_WAITS if retry else ()
        for attempt in range(len(waits) + 1):
            req = urllib.request.Request(url, data=data, method=method)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return json.loads(r.read().decode() or "{}")
            except urllib.error.HTTPError as e:
                body = e.read().decode(errors="replace")[:500]
                last = ThreadsError(e.code, self._safe(f"{where} -> {e.code}: {body}"))
                if e.code < 500:
                    raise last from None
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                last = ThreadsError(0, self._safe(f"{where} -> {e}"))
            if attempt < len(waits):
                print(f"Threads API 再試行 ({attempt + 1}/{len(waits)}):", str(last)[:200], flush=True)
                time.sleep(waits[attempt])
        raise last  # type: ignore[misc]

    def recent_heads(self, limit: int = 50) -> set[str]:
        """自分の最近の投稿の本文1行目。"""
        return {first_line(m.get("text") or "") for m in self.recent_posts(limit)} - {""}

    def recent_posts(self, limit: int = 50) -> list[dict]:
        """自分の最近の投稿 [{id, text, timestamp}]（新しい順）。"""
        d = self._req("GET", "me/threads", {"fields": "id,text,timestamp", "limit": str(limit)})
        return list(d.get("data", []))

    def publish_video(self, video_url: str, text: str, wait_sec: int = POLL_MAX_SEC) -> str:
        cid = self._req("POST", "me/threads", {"media_type": "VIDEO", "video_url": video_url, "text": text})["id"]
        return self._wait_and_publish(cid, text, wait_sec)

    def publish_text(self, text: str, topic_tag: str = "", wait_sec: int = POLL_MAX_SEC) -> str:
        """テキストだけの投稿。topic_tag は Threads のトピック（1投稿1個、「.」「&」は使えない）。"""
        params = {"media_type": "TEXT", "text": text}
        if topic_tag:
            params["topic_tag"] = topic_tag
        cid = self._req("POST", "me/threads", params)["id"]
        return self._wait_and_publish(cid, text, wait_sec)

    def _wait_and_publish(self, cid: str, text: str, wait_sec: int) -> str:
        deadline = time.monotonic() + wait_sec
        while True:
            st = self._req("GET", cid, {"fields": "status,error_message"})
            status = st.get("status")
            if status == "FINISHED":
                break
            if status in ("ERROR", "EXPIRED") or time.monotonic() > deadline:
                raise ThreadsError(0, f"container {cid} {status}: {st.get('error_message')}")
            time.sleep(POLL_SEC)
        head = first_line(text)
        try:
            return str(self._req("POST", "me/threads_publish", {"creation_id": cid}, retry=False)["id"])
        except ThreadsError as e:
            if e.status >= 500 or e.status == 0:  # 応答だけ失敗して実は公開済みなら二重投稿しない
                time.sleep(RETRY_WAITS[0])
                if head and head in self.recent_heads(10):
                    return "posted"
                return str(self._req("POST", "me/threads_publish", {"creation_id": cid}, retry=False)["id"])
            raise

    def refresh(self) -> dict:
        """長期トークンを延長する（発行から24時間以上・失効前のトークンだけ）。{access_token, token_type, expires_in}"""
        url = "https://graph.threads.net/refresh_access_token?" + urllib.parse.urlencode(
            {"grant_type": "th_refresh_token", "access_token": self.token})
        try:
            with urllib.request.urlopen(url, timeout=60) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            raise ThreadsError(e.code, self._safe(f"refresh_access_token -> {e.code}: {e.read().decode(errors='replace')[:300]}")) from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise ThreadsError(0, self._safe(f"refresh_access_token -> {e}")) from None


# ---------------------------------------------------------------- 動画の公開 URL
def video_key(video: Path) -> str:
    """/api/social の許可パターン（英小文字・数字・ハイフン）に合う、中身から決まるファイル名。再実行でも同じ名前になる。"""
    h = hashlib.sha256(Path(video).read_bytes()).hexdigest()[:24]
    return f"threads-{h}.mp4"


def upload_video(video: Path) -> str:
    """mp4 を R2 (wavehack-data/social/) に置き、公開 URL を返す。"""
    key = video_key(video)
    subprocess.run(["npx", "-y", "wrangler@4", "r2", "object", "put", f"wavehack-data/social/{key}",
                    "--file", str(video), "--content-type", "video/mp4", "--remote"],
                   check=True, capture_output=True)
    base = (os.environ.get("THREADS_VIDEO_BASE_URL") or DEFAULT_VIDEO_BASE_URL).rstrip("/")
    return f"{base}/{key}"


def serves_video(url: str) -> bool:
    """URL が動画を返すか（Threads が取りに来る前に確かめる）。先頭1バイトだけ取る。"""
    req = urllib.request.Request(url, headers={"Range": "bytes=0-0", "User-Agent": "wavehack-pipeline"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status in (200, 206) and (r.headers.get("Content-Type") or "").startswith("video/")
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def _sanitized(e: Exception) -> str:
    msg = str(e)
    if isinstance(e, subprocess.CalledProcessError):
        msg += " " + (e.stderr or b"").decode(errors="replace")[-200:]
    tok = os.environ.get("THREADS_ACCESS_TOKEN", "").strip()
    return msg.replace(tok, "***") if tok else msg


def crosspost(video: Path, text: str) -> str | None:
    """Threads にも出す。投稿 id / 既に出ていれば "posted" / しなかった・失敗なら None。例外は投げない。
    失敗したら RETRY_AFTER_SEC 待ってもう1回だけ試す（その前にも投稿済みかを確かめる）。
    それでも失敗したら Slack #wave-hack-instagram に知らせる（fb_reels と同じ方針）。"""
    if not enabled():
        return None
    body = threads_text(text)
    head = first_line(body)
    reason = ""
    for attempt in (1, 2):
        try:
            th = Threads()
            if head and head in th.recent_heads():
                print("Threads は投稿済みのためスキップ:", head, flush=True)
                return "posted"
            url = upload_video(Path(video))
            if not serves_video(url):
                raise ThreadsError(0, f"動画 URL が動画を返さない（/api/social が mp4 未対応の可能性）: {url}")
            tid = th.publish_video(url, body)
            print("Threads published", tid, time.strftime("%H:%M"), flush=True)
            return tid
        except Exception as e:  # noqa: BLE001  Threads の失敗で Instagram の流れを止めない
            reason = _sanitized(e)[:300]
            print(f"::warning::Threads への投稿に失敗（{attempt}/2、Instagram は続行）:", reason, flush=True)
            if attempt == 1:
                time.sleep(RETRY_AFTER_SEC)
    slack_files.notify(f"Threads投稿失敗: {head} / {reason}")
    return None


# ---------------------------------------------------------------- トークン延長（threads-token-refresh.yml）
def cmd_refresh(out: Path) -> int:
    old = os.environ.get("THREADS_ACCESS_TOKEN", "").strip()
    if not old:
        print("::error::THREADS_ACCESS_TOKEN がありません", flush=True)
        return 1
    print(f"::add-mask::{old}", flush=True)
    try:
        d = Threads(old).refresh()
    except ThreadsError as e:
        print("::error::Threads トークンの延長に失敗:", str(e)[:300], flush=True)
        return 1
    new = (d.get("access_token") or "").strip()
    if not new:
        print("::error::延長の応答にトークンがありません（キー:", sorted(d), "）", flush=True)
        return 1
    print(f"::add-mask::{new}", flush=True)  # 以降のログに出ても伏せ字になる
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(new)
    days = int(d.get("expires_in") or 0) // 86400
    print(f"Threads トークンを延長した（あと約{days}日）", flush=True)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"expires_days={days}\n")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Threads クロス投稿の補助")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("refresh", help="THREADS_ACCESS_TOKEN を延長して新しい値を --out に書く")
    r.add_argument("--out", type=Path, required=True)
    sub.add_parser("text", help="標準入力のキャプションを Threads 用にして表示（確認用）")
    a = ap.parse_args()
    if a.cmd == "refresh":
        return cmd_refresh(a.out)
    body = threads_text(sys.stdin.read())
    print(body)
    print(f"--- {tlen(body)}字", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
