"""Instagram に出したリールと同じ動画・同じキャプションを、Facebook ページ「Wave Hack」にもリールとして出す。

Facebook ページのリール投稿（Video API / Reels Publishing）:
  1. POST graph.facebook.com/{v}/{page-id}/video_reels  upload_phase=start            → {video_id, upload_url}
  2. POST rupload.facebook.com/video-upload/{v}/{video_id}  (Authorization: OAuth, offset, file_size, 本体) → {success}
  3. POST graph.facebook.com/{v}/{page-id}/video_reels  upload_phase=finish video_id video_state=PUBLISHED description
  制約（公式）: mp4 / 9:16 / 1080x1920 推奨（最小 540x960）/ 24〜60fps / 3〜90秒 / API 投稿は 24時間で 30本まで。

環境変数:
  FB_PAGE_TOKEN    — Wave Hack ページの期限なしページトークン（Secret）。無ければ何もしない
  FB_REELS_ENABLED — 'true' のときだけ投稿する（Variable、停止スイッチ）
  FB_PAGE_ID       — 既定 1340551445812528（Wave Hack）
  FB_API_VERSION   — 既定 IG_API_VERSION か v26.0

Facebook 側の失敗で Instagram の流れを止めないよう、crosspost() は例外を投げず警告を出すだけにする。
同じ動画を2回出さないよう、ページの最近のリールの description 1行目と照らしてから出す。
失敗したら60秒待って1回だけ再試行し、それでも駄目なら Slack #wave-hack-instagram に通知する（SLACK_BOT_TOKEN）。
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import slack_files  # noqa: E402

DEFAULT_PAGE_ID = "1340551445812528"
RETRY_WAITS = (30, 90)  # 5xx・通信断・タイムアウトのときの待ち（3回まで試す）
RETRY_AFTER_SEC = 60  # crosspost 全体が失敗したとき、もう1回試すまでの待ち


class FBError(Exception):
    def __init__(self, status: int, msg: str):
        self.status = status
        super().__init__(msg)


def enabled() -> bool:
    return os.environ.get("FB_REELS_ENABLED", "").strip().lower() == "true" and bool(os.environ.get("FB_PAGE_TOKEN", "").strip())


def first_line(text: str) -> str:
    return (text or "").split("\n", 1)[0].strip()


class FBReels:
    def __init__(self, token: str | None = None, page_id: str | None = None, v: str | None = None) -> None:
        # Secrets にコピペした値の末尾改行でヘッダーが不正にならないよう strip する
        self.token = (token or os.environ["FB_PAGE_TOKEN"]).strip()
        self.page = (page_id or os.environ.get("FB_PAGE_ID") or DEFAULT_PAGE_ID).strip()
        self.v = (v or os.environ.get("FB_API_VERSION") or os.environ.get("IG_API_VERSION") or "v26.0").strip()

    def _safe(self, s: str) -> str:
        return s.replace(self.token, "***") if self.token else s

    def _req(self, method: str, url: str, data: bytes | None = None, headers: dict | None = None,
             timeout: int = 300) -> dict:
        """トークンは Authorization ヘッダーで送り、URL やログには出さない。5xx・通信断・タイムアウトは再試行。"""
        h = {"Authorization": f"OAuth {self.token}", **(headers or {})}
        where = f"{method} {url.split('?')[0]}"
        last: FBError | None = None
        for attempt in range(len(RETRY_WAITS) + 1):
            req = urllib.request.Request(url, data=data, method=method, headers=h)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return json.loads(r.read().decode() or "{}")
            except urllib.error.HTTPError as e:
                body = e.read().decode(errors="replace")[:500]
                last = FBError(e.code, self._safe(f"{where} -> {e.code}: {body}"))
                if e.code < 500:
                    raise last from None
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                last = FBError(0, self._safe(f"{where} -> {e}"))
            if attempt < len(RETRY_WAITS):
                print(f"Facebook API 再試行 ({attempt + 1}/{len(RETRY_WAITS)}):", str(last)[:200], flush=True)
                time.sleep(RETRY_WAITS[attempt])
        raise last  # type: ignore[misc]

    def recent_heads(self, limit: int = 50) -> set[str]:
        """ページの最近のリールの description 1行目。"""
        d = self._req("GET", f"https://graph.facebook.com/{self.v}/{self.page}/video_reels?fields=description&limit={limit}")
        return {first_line(m.get("description") or "") for m in d.get("data", [])} - {""}

    def publish_reel(self, video: Path, description: str) -> str:
        base = f"https://graph.facebook.com/{self.v}/{self.page}/video_reels"
        start = self._req("POST", base, urllib.parse.urlencode({"upload_phase": "start"}).encode())
        vid = start["video_id"]
        up = self._req("POST", f"https://rupload.facebook.com/video-upload/{self.v}/{vid}", video.read_bytes(),
                       {"offset": "0", "file_size": str(video.stat().st_size), "Content-Type": "application/octet-stream"})
        if up.get("success") is False:
            raise FBError(0, f"rupload {vid}: {up}")
        fin = self._req("POST", base, urllib.parse.urlencode({
            "upload_phase": "finish", "video_id": vid, "video_state": "PUBLISHED", "description": description}).encode())
        if not fin.get("success"):
            raise FBError(0, f"finish {vid}: {fin}")
        return str(vid)


def _sanitized(e: Exception) -> str:
    msg = str(e)
    tok = os.environ.get("FB_PAGE_TOKEN", "").strip()
    return msg.replace(tok, "***") if tok else msg


def crosspost(video: Path, text: str) -> str | None:
    """Facebook ページにも出す。投稿した video_id / 既に出ていれば "posted" / しなかった・失敗なら None。例外は投げない。
    失敗したら RETRY_AFTER_SEC 待ってもう1回だけ試す（その前にも投稿済みかを確かめ、二重投稿しない）。
    それでも失敗したら Slack #wave-hack-instagram に知らせる。"""
    if not enabled():
        return None
    head = first_line(text)
    reason = ""
    for attempt in (1, 2):
        try:
            fb = FBReels()
            if head and head in fb.recent_heads():
                print("Facebook は投稿済みのためスキップ:", head, flush=True)
                return "posted"
            vid = fb.publish_reel(Path(video), text)
            print("Facebook published", vid, time.strftime("%H:%M"), flush=True)
            return vid
        except Exception as e:  # noqa: BLE001  Facebook の失敗で Instagram の流れを止めない
            reason = _sanitized(e)[:300]
            print(f"::warning::Facebook へのリール投稿に失敗（{attempt}/2、Instagram は続行）:", reason, flush=True)
            if attempt == 1:
                time.sleep(RETRY_AFTER_SEC)
    slack_files.notify(f"FB投稿失敗: {head} / {reason}")
    return None
