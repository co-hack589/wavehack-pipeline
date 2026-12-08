"""render_reel.py の MP4 を Instagram リールとして投稿する（Instagram API with Facebook Login）。

動画は resumable upload で rupload.facebook.com に直接送るので、公開 URL は不要。
  1. POST graph.facebook.com/{v}/{ig-user-id}/media  media_type=REELS upload_type=resumable caption
  2. POST rupload.facebook.com/ig-api-upload/{v}/{container}  (Authorization: OAuth, offset, file_size, 本体)
  3. GET  /{container}?fields=status_code  が FINISHED になるまで待つ
  4. POST /{ig-user-id}/media_publish  creation_id

環境変数（/Users/takeda.toi/secret/wavehack/instagram.env）:
  IG_USER_ID / IG_ACCESS_TOKEN（Facebook ページのアクセストークン）/ IG_API_VERSION（既定 v26.0）
  FB_PAGE_TOKEN / FB_REELS_ENABLED — Instagram に出せたら同じ動画・キャプションを Facebook ページにも出す（social/fb_reels.py）
  THREADS_ACCESS_TOKEN / THREADS_ENABLED — 同じく Threads にも出す（social/threads_posts.py。動画は R2 経由の公開 URL）

使い方:
  python reel/publish_reels.py --data reel_data.json --video-dir videos/ [--interval-min 15] [--dry-run] [ポイント名 ...]
  python reel/publish_reels.py --data reel_data.json --pending   # 今週まだ投稿していないポイント名を空白区切りで出力
"""
from __future__ import annotations

import argparse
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
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "social"))
import fb_reels  # noqa: E402
import reel_mode as RM  # noqa: E402
import threads_posts  # noqa: E402
from narration_scenes import size_words, surf_m  # noqa: E402
from tide_info import TIDE_NOTE, tide_line  # noqa: E402

DAYJ = RM.DAYJ
AREA_TAGS = {"千葉北": "千葉サーフィン", "湘南": "湘南サーフィン", "伊豆・伊東": "伊豆サーフィン", "静岡・浜松": "静岡サーフィン",
             "伊良湖": "伊良湖サーフィン", "伊勢・志摩": "伊勢サーフィン", "和歌山": "和歌山サーフィン", "四国": "徳島サーフィン",
             "宮崎": "宮崎サーフィン"}


def _size(s: dict) -> str:
    return f"{size_words(s['h'], s.get('per')).replace('くらい', '')}（約{surf_m(s['h'], s.get('per')):.1f}m）"


def _tide_lines(data: dict, P: dict) -> list[str]:
    """日ごとの潮回りと満潮・干潮（1日1行）。潮位が無い地点でも潮回りは出す。"""
    if not P.get("tides"):
        return []
    return ["潮回り・満潮・干潮"] + [f"{DAYJ[k]}　{tide_line(P['tides'][k])}" for k in RM.keys(data) if k in P["tides"]]


def head_line(data: dict, P: dict) -> str:
    """キャプションの1行目。投稿済みの判定に使うので、週末版と平日版で必ず違う形にする。"""
    if RM.mode_of(data) == RM.WEEKDAY:
        ks = RM.keys(data)
        return f"🌊 今週の平日の{P['group']}エリア｜{P['name']}（{data['period']} {DAYJ[ks[0]]}〜{DAYJ[ks[-1]]}）"
    return f"🌊 今週末の{P['group']}エリア｜{P['name']}（{data['period']}）"


def caption(data: dict, P: dict) -> str:
    key, s = RM.best_of(data, P)
    good = sum(1 for m in P["members"] if (m[key] or 0) >= 55)
    area = (f"{P['group']}エリアは{len(P['members'])}地点中{good}地点がおすすめ（{DAYJ[key]}曜・日中平均SCORE55以上）" if good
            else f"{P['group']}エリアは全体的に穏やかなコンディション（日中平均SCORE55以上の地点なし）")
    tide = _tide_lines(data, P)
    if RM.mode_of(data) == RM.WEEKDAY:
        days = []
        for k in RM.keys(data):
            x = P["picks"][k]
            ref = "（参考値）" if P.get("ref", {}).get(k) else ""
            days.append(f"{DAYJ[k]}　{'朝' if x.get('morning') else ''}{int(x['t'][:2])}時〜　{_size(x)}　SCORE {x['score']}{ref}")
        extra = []
        if P.get("trend"):
            extra.append(P["trend"]["caption"])
        if P.get("also"):
            import weekday_trend as WT
            extra.append("ほかにおすすめの日: " + "、".join(
                f"{WT.when_words(k, P['picks'][k], DAYJ)}（SCORE {P['picks'][k]['score']}）" for k in P["also"]))
        lines = [
            head_line(data, P),
            "",
            "各日のおすすめ時間（朝に入れる時間を優先）",
            *days,
            "",
            *extra,
            *([""] if extra else []),
            f"ベスト: {DAYJ[key]}曜 {s['t']}〜／うねり {s['swell']}から 周期{round(s['per'])}秒　風: {s['wind']} {s['wms']:.0f}m/s",
            area,
        ]
        tags = ["#波情報", "#波予報", "#平日サーフィン", "#朝サーフィン"]
    else:
        lines = [
            head_line(data, P),
            "",
            f"ベスト: {DAYJ[key]}曜 {s['t']}〜／{_size(s)}／SCORE {s['score']}",
            f"うねり: {s['swell']}から 周期{round(s['per'])}秒　風: {s['wind']} {s['wms']:.0f}m/s",
            area,
        ]
        tags = ["#波情報", "#波予報", "#週末サーフィン"]
    if tide:
        lines += ["", *tide]
    lines += [
        "",
        "直前の最新予報・潮回り・7日間予報はプロフィールのリンク（wavehack.surf）から。",
        "※ NOAA GFS / 気象庁データをもとにした自動生成の予報です。",
    ]
    if tide:
        lines.append(TIDE_NOTE)
    lines += ["", " ".join(tags + [f"#{P['name'].replace('・', '')}", f"#{AREA_TAGS.get(P['group'], 'サーフィン')}",
                                   "#サーフィン", "#surf", "#surfjapan", "#wavehack"])]
    return "\n".join(lines)


class IG:
    def __init__(self) -> None:
        # Secrets にコピペした値の末尾改行でヘッダーが不正にならないよう strip する
        self.user = os.environ["IG_USER_ID"].strip()
        self.token = os.environ["IG_ACCESS_TOKEN"].strip()
        self.v = os.environ.get("IG_API_VERSION", "v26.0")

    def _req(self, method: str, url: str, data: bytes | None = None, headers: dict | None = None) -> dict:
        h = {"Authorization": f"OAuth {self.token}", **(headers or {})}
        req = urllib.request.Request(url, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:  # エラー本文にトークンは含まれない
            raise SystemExit(f"{method} {url.split('?')[0]} -> {e.code}: {e.read().decode(errors='replace')[:500]}") from e
        except (urllib.error.URLError, TimeoutError) as e:  # 通信断（DNS 失敗など）も再試行の対象にする
            raise SystemExit(f"{method} {url.split('?')[0]} -> {e}") from e

    def recent_captions(self, limit: int = 50) -> list[str]:
        """新しい順に最大 limit 件のキャプション。1ページ（最大100件）で足りなければ paging.next をたどる"""
        out: list[str] = []
        url = f"https://graph.facebook.com/{self.v}/{self.user}/media?fields=caption&limit={min(limit, 100)}"
        while url and len(out) < limit:
            d = self._req("GET", url)
            out += [m.get("caption") or "" for m in d.get("data", [])]
            url = (d.get("paging") or {}).get("next")
        return out[:limit]

    def publish_reel(self, video: Path, text: str, cover_url: str | None = None, wait_sec: int = 600) -> str:
        base = f"https://graph.facebook.com/{self.v}"
        params = {"media_type": "REELS", "upload_type": "resumable", "caption": text, "share_to_feed": "true"}
        if cover_url:
            params["cover_url"] = cover_url  # Meta が取りに来るので公開 URL が必要
        body = urllib.parse.urlencode(params).encode()
        container = self._req("POST", f"{base}/{self.user}/media", body)["id"]
        size = video.stat().st_size
        self._req("POST", f"https://rupload.facebook.com/ig-api-upload/{self.v}/{container}", video.read_bytes(),
                  {"offset": "0", "file_size": str(size)})
        deadline = time.monotonic() + wait_sec
        while True:
            st = self._req("GET", f"{base}/{container}?fields=status_code,status")
            code = st.get("status_code")
            if code == "FINISHED":
                break
            if code in ("ERROR", "EXPIRED") or time.monotonic() > deadline:
                raise SystemExit(f"container {container} {code}: {st.get('status')}")
            time.sleep(10)
        media = self._req("POST", f"{base}/{self.user}/media_publish", urllib.parse.urlencode({"creation_id": container}).encode())
        return media["id"]

    def publish_story_image(self, image_url: str, wait_sec: int = 300) -> str:
        """画像1枚をストーリーズに投稿する（Meta が image_url を取りに来るので公開 URL が必要）。"""
        base = f"https://graph.facebook.com/{self.v}"
        body = urllib.parse.urlencode({"media_type": "STORIES", "image_url": image_url}).encode()
        container = self._req("POST", f"{base}/{self.user}/media", body)["id"]
        deadline = time.monotonic() + wait_sec
        while True:
            st = self._req("GET", f"{base}/{container}?fields=status_code,status")
            if st.get("status_code") == "FINISHED":
                break
            if st.get("status_code") in ("ERROR", "EXPIRED") or time.monotonic() > deadline:
                raise SystemExit(f"story container {container}: {st}")
            time.sleep(5)
        return self._req("POST", f"{base}/{self.user}/media_publish", urllib.parse.urlencode({"creation_id": container}).encode())["id"]


COVER_BASE_URL = "https://wavehack.surf/api/social"  # wavehack-front の /api/social/[file] が R2 social/*.jpg を公開配信


def upload_social(image: Path, key: str) -> str:
    """JPEG を R2 (wavehack-data/social/) に置き、公開 URL を返す。
    key は /api/social の許可パターン（英小文字・数字・ハイフン、.jpg）に合わせる。"""
    subprocess.run(["npx", "-y", "wrangler@4", "r2", "object", "put", f"wavehack-data/social/{key}",
                    "--file", str(image), "--content-type", "image/jpeg", "--remote"],
                   check=True, capture_output=True)
    return f"{COVER_BASE_URL}/{key}"


def upload_cover(cover: Path, data: dict, index: int) -> str:
    # 週末版は従来どおり cover-<土曜>-<n>.jpg。平日版は cover-wd-<火曜>-<n>.jpg
    prefix = "cover-wd" if RM.mode_of(data) == RM.WEEKDAY else "cover"
    return upload_social(cover, f"{prefix}-{RM.anchor(data)}-{index}.jpg")


def publish_story(image: Path, key: str) -> str:
    """ストーリーズ画像を公開 URL に置いて投稿する。2回まで再試行。"""
    url, ig = upload_social(image, key), IG()
    for attempt in (1, 2, 3):
        try:
            return ig.publish_story_image(url)
        except SystemExit as e:
            print("ストーリーズ投稿失敗", f"({attempt}/3):", str(e)[:200], flush=True)
            if attempt == 3:
                raise
            time.sleep(60)
    raise SystemExit("unreachable")


def _thursday_19(data: dict) -> float | None:
    """投稿開始（UNIX 秒）。週末版はその週の木曜 18:00 JST、平日版は月曜 17:30 JST（reel_mode.post_window）。"""
    try:
        return RM.window_of(data)[0].timestamp()
    except (KeyError, ValueError):
        return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data", type=Path, required=True)
    ap.add_argument("--video-dir", type=Path, help="投稿時は必須")
    ap.add_argument("--interval-min", type=float, default=15, help="投稿間隔（分）。フィードが埋まらないようにずらす")
    ap.add_argument("--log", type=Path, help="投稿結果を追記する JSONL")
    ap.add_argument("--cover-dir", type=Path, help="render_cover.py の出力。あれば各リールのカバーに設定する")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--pending", action="store_true", help="今週まだ投稿していないポイント名を出力して終わる（動画は不要）")
    ap.add_argument("--retries", type=int, default=3, help="1本あたりの投稿試行回数。失敗しても次のポイントへ進む")
    ap.add_argument("names", nargs="*")
    a = ap.parse_args()
    data = json.loads(a.data.read_text(encoding="utf-8"))
    if a.pending:
        posted = {c.split("\n", 1)[0] for c in IG().recent_captions()}
        print(" ".join(P["name"] for P in data["points"]
                       if (not a.names or P["name"] in a.names) and head_line(data, P) not in posted))
        return 0
    if not a.video_dir:
        ap.error("--video-dir が必要です")
    targets = [P for P in data["points"] if (not a.names or P["name"] in a.names) and (a.video_dir / f"{P['name']}.mp4").exists()]
    ig = None if a.dry_run else IG()
    if ig:
        # 再実行・予備スケジュールで同じ週の同じポイントを二重投稿しない（キャプション1行目で判定）
        posted = {c.split("\n", 1)[0] for c in ig.recent_captions()}
        skipped = [P["name"] for P in targets if caption(data, P).split("\n", 1)[0] in posted]
        if skipped:
            print("今週分は投稿済みのためスキップ:", " ".join(skipped), flush=True)
        targets = [P for P in targets if P["name"] not in skipped]
    failed = []
    # 11/19 運営者の指示: 予定（木曜19:00から15分おき）より遅れている日は待たず、できたものからまとめて出す。
    # 各地点の予定時刻（投稿開始 + i×間隔）まで待つだけにする。予定どおりの日はこれまでと同じ15分おき（週末版は木曜18:00、平日版は月曜17:30から）
    t19 = _thursday_19(data)
    for i, P in enumerate(targets):
        if i and not a.dry_run:
            wait = (t19 + i * a.interval_min * 60 - time.time()) if t19 else a.interval_min * 60
            if wait > 0:
                time.sleep(wait)
            else:
                print("予定より遅れているため待たずに投稿する", flush=True)
        text = caption(data, P)
        if a.dry_run:
            print(f"--- {P['name']} ({len(text)}字)\n{text}\n", flush=True)
            continue
        cover = a.cover_dir / f"{P['name']}.jpg" if a.cover_dir else None
        cover_url = None
        if cover and cover.exists():
            try:
                cover_url = upload_cover(cover, data, data["points"].index(P))
            except subprocess.CalledProcessError as e:  # カバーが無くても投稿自体は続ける
                print(P["name"], "カバーのアップロード失敗:", (e.stderr or b"").decode(errors="replace")[-200:], flush=True)
        media_id = None
        for attempt in range(1, a.retries + 1):
            try:
                media_id = ig.publish_reel(a.video_dir / f"{P['name']}.mp4", text, cover_url)
                break
            except SystemExit as e:
                # 2026-10-15 は rupload が一時的に 400 ProcessingFailedError を返し、以降の地点が全部止まった
                print(P["name"], f"投稿失敗 ({attempt}/{a.retries}):", str(e)[:300], flush=True)
                if attempt < a.retries:
                    time.sleep(120)
                    if text.split("\n", 1)[0] in {c.split("\n", 1)[0] for c in ig.recent_captions(10)}:
                        media_id = "posted"  # 応答だけ失敗して実は公開済みなら二重投稿しない
                        break
        if not media_id:
            failed.append(P["name"])
            continue
        print(P["name"], "published", media_id, time.strftime("%H:%M"), flush=True)
        fb_id = fb_reels.crosspost(a.video_dir / f"{P['name']}.mp4", text)  # 失敗しても警告だけ
        th_id = threads_posts.crosspost(a.video_dir / f"{P['name']}.mp4", text)  # 同上
        if a.log:
            with a.log.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"name": P["name"], "media_id": media_id, "fb_video_id": fb_id, "threads_id": th_id, "saturday": data.get("saturday"), "mode": RM.mode_of(data), "anchor": RM.anchor(data),
                                    "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}, ensure_ascii=False) + "\n")
    if failed:
        print("投稿できなかったポイント:", " ".join(failed), flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
