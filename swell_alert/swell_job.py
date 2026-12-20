"""うねり速報のジョブ（.github/workflows/swell-alert.yml から呼ぶ）。

  python swell_alert/swell_job.py run --mode dry_run|live [--silent]
      R2 の dashboard.json・stats/spot_history.json・swell-alerts/state(-dry).json を読み、swell_judge.py で判定する。
      dry_run: 候補があれば #wave-hack-report に「候補あり（投稿はしない）」と判定の根拠だけ出す（動画は作らない）。
               同じ候補を何度も出さないよう swell-alerts/state-dry.json に記録する（本番の state とは別）
      live   : 動画（Gemini TTS Aoede、失敗時 Cloud TTS Autonoe）とカバーを作って R2 swell-alerts/ に置き、
               #wave-hack-report にカード（判定の根拠）→ スレッドに動画 → キャプションと［投稿する］［見送る］を出す。
               ボタンは wavehack-api の /slack/interactions が受け、［投稿する］で repository_dispatch（swell-alert-publish）を送る
  python swell_alert/swell_job.py publish --alert-id 20261224-a07
      R2 の swell-alerts/<id>.json を読み、期限内で未投稿なら Instagram（カバー付き）→ Facebook ページ（FB_REELS_ENABLED）に出す。
      結果をカードのスレッドに返す（竹田さんメンション）。投稿済み・期限切れなら何もしない
  python swell_alert/swell_job.py render --alert alert.json --dashboard dashboard.json --out-dir out/ [--silent]
      手元で動画・カバー・キャプションだけ作る（R2・Slack・Instagram には何も送らない）

環境変数: CLOUDFLARE_ACCOUNT_ID / CLOUDFLARE_API_TOKEN（wrangler）/ SLACK_BOT_TOKEN / GEMINI_API_KEY（+ GOOGLE_ACCESS_TOKEN）
          IG_USER_ID / IG_ACCESS_TOKEN / IG_API_VERSION / FB_PAGE_TOKEN / FB_REELS_ENABLED
          SWELL_ALERT_CHANNEL（既定 #wave-hack-report C0CLN6ZQZ1U）
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for d in ("swell_alert", "reel", "social", "edu", "report_reel"):
    sys.path.insert(0, str(ROOT / d))
import swell_judge as J  # noqa: E402
import swell_script as SC  # noqa: E402

JST = timezone(timedelta(hours=9))
BUCKET = "wavehack-data"
PREFIX = "swell-alerts"
REPORT_CHANNEL = "C0CLN6ZQZ1U"  # #wave-hack-report（wavehack-api の SLACK_REPORTS_CHANNEL_ID と同じ）
ID_RE = re.compile(r"^\d{8}-a\d{2}(-u)?$")
BG = {"千葉北": "chiba-north", "伊豆・伊東": "izu", "宮崎": "miyazaki"}  # reel/template/reel.html の BG と同じ
DEADLINE_HOUR = 21  # 対象日の前日この時刻（JST）を過ぎたら投稿しない


def state_key(mode: str) -> str:
    return f"{PREFIX}/state{'-dry' if mode == 'dry_run' else ''}.json"


def deadline_of(al: dict) -> datetime:
    d = date.fromisoformat(al["day"]) - timedelta(days=1)
    return datetime(d.year, d.month, d.day, DEADLINE_HOUR, tzinfo=JST)


def deadline_label(al: dict) -> str:
    t = deadline_of(al)
    return f"{t.month}/{t.day} {t.hour}:00"


# ---------------------------------------------------------------- R2（wrangler。CLOUDFLARE_* は環境変数から）
MISSING = ("the specified key does not exist", "nosuchkey", "code: 10007")


def r2_get(key: str, local: Path) -> bool:
    local.unlink(missing_ok=True)
    r = subprocess.run(["npx", "-y", "wrangler@4", "r2", "object", "get", f"{BUCKET}/{key}", "--file", str(local), "--remote"],
                       capture_output=True, text=True)
    if r.returncode == 0 and local.exists():
        return True
    if any(m in f"{r.stdout}\n{r.stderr}".lower() for m in MISSING):
        return False
    raise SystemExit(f"R2 から {key} を読めません: {(r.stderr or r.stdout)[-300:]}")


def r2_put(local: Path, key: str, content_type: str) -> None:
    subprocess.run(["npx", "-y", "wrangler@4", "r2", "object", "put", f"{BUCKET}/{key}", "--file", str(local),
                    "--content-type", content_type, "--cache-control", "no-cache", "--remote"], check=True, capture_output=True)


def r2_json(key: str, work: Path) -> dict | None:
    f = work / key.replace("/", "_")
    return json.loads(f.read_text(encoding="utf-8")) if r2_get(key, f) else None


def r2_put_json(obj: dict, key: str, work: Path) -> None:
    f = work / ("put_" + key.replace("/", "_"))
    f.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    r2_put(f, key, "application/json")


# ---------------------------------------------------------------- Slack
def slack(method: str, params: dict) -> dict:
    from slack_files import _call
    token = os.environ.get("SLACK_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("SLACK_BOT_TOKEN がありません")
    body = {k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v) for k, v in params.items()}
    return _call(token, method, body, timeout=30)


def post(channel: str, text: str, blocks: list | None = None, thread_ts: str | None = None, mention: bool = False) -> str:
    from slack_files import with_owner_mention
    if mention:
        text = with_owner_mention(text)
        if blocks and blocks[0].get("type") == "section":
            blocks = [{**blocks[0], "text": {**blocks[0]["text"], "text": with_owner_mention(blocks[0]["text"]["text"])}}, *blocks[1:]]
    params = {"channel": channel, "text": text, "unfurl_links": "false"}
    if blocks:
        params["blocks"] = blocks
    if thread_ts:
        params["thread_ts"] = thread_ts
    return slack("chat.postMessage", params)["ts"]


# ---------------------------------------------------------------- 動画
def enrich(al: dict, dashboard: dict) -> dict:
    """地図に置くため、地点の緯度経度を足す（判定には使わない）。"""
    pos = {p.get("point_name"): (p.get("point_lat"), p.get("point_lon")) for p in dashboard.get("points", [])}
    out = json.loads(json.dumps(al))
    for p in out.get("points", []) + ([out["top"]] if out.get("top") else []):
        lat, lon = pos.get(p["name"], (None, None))
        p["lat"], p["lon"] = lat, lon
    return out


def episode(al: dict, dashboard: dict) -> dict:
    top = al.get("top") or {}
    ep = SC.build_episode(al, J.hourly_for(dashboard, top.get("name", ""), date.fromisoformat(al["day"])))
    pos = {p["name"]: p for p in al.get("points", [])}
    for p in ep["alert"]["points"]:
        src = pos.get(p["name"]) or {}
        p["lat"], p["lon"] = src.get("lat"), src.get("lon")
    slug = BG.get(al["area"])
    ep["bg"] = f"../reel/assets/bg/{slug}.jpg" if slug else None
    proj = json.loads((ROOT / "reel/assets/maps/projection.json").read_text(encoding="utf-8")).get(al["area"])
    ep["map"] = {**proj, "src": f"../reel/assets/maps/{proj['file']}"} if proj else None
    return ep


def render(al: dict, dashboard: dict, out_dir: Path, *, silent: bool = False) -> tuple[Path, Path, str, dict]:
    """(動画, カバー, キャプション, ep)。カバーは0秒目のコマ（見出しとサイズが出ている）。"""
    import render_edu  # playwright を読むので動画を作るときだけ
    from render_reel import FF
    out_dir.mkdir(parents=True, exist_ok=True)
    al = enrich(al, dashboard)
    ep = episode(al, dashboard)
    (out_dir / "ep.json").write_text(json.dumps(ep, ensure_ascii=False, indent=1), encoding="utf-8")
    narr = (render_edu.silent if silent else render_edu.narrate)(ep, out_dir / "voice")
    video = out_dir / f"{al['id']}.mp4"
    render_edu.render(ep, narr, video, HERE / "template.html")
    cover = out_dir / f"{al['id']}-cover.jpg"
    subprocess.run([FF, "-v", "error", "-y", "-ss", "0.3", "-i", str(video), "-frames:v", "1", "-q:v", "2", str(cover)],
                   check=True, capture_output=True)
    import reel_render  # noqa: F401  alt_version（publish_edu と同じ変換し直した版）
    reel_render.alt_version(video)
    caption = SC.build_caption(al)
    (out_dir / "caption.txt").write_text(caption, encoding="utf-8")
    return video, cover, caption, ep


# ---------------------------------------------------------------- run（判定 → 試運転の知らせ / 動画とカード）
def do_run(mode: str, *, silent: bool = False, work: Path | None = None) -> str:
    work = work or Path(tempfile.mkdtemp(prefix="swell-alert-"))
    dashboard = r2_json("dashboard.json", work)
    if not dashboard:
        raise SystemExit("dashboard.json がありません")
    spot_history = r2_json("stats/spot_history.json", work)
    skey = state_key(mode)
    state = r2_json(skey, work) or {"alerts": []}
    dec, rd = J.judge(dashboard, spot_history, state, today=datetime.now(JST).date())
    for s in dec.skipped:
        print("同じうねりのため出さない:", s["area"], s["day"], s["reason"], flush=True)
    alerts = ([dec.new] if dec.new else []) + dec.updates
    if not alerts:
        print(f"候補なし（{rd} の予報）", flush=True)
        return "none"
    channel = os.environ.get("SWELL_ALERT_CHANNEL", "").strip() or REPORT_CHANNEL
    now = datetime.now(timezone.utc)
    for al in alerts:
        print("候補:", al["id"], al["area"], al["day"], al["kind"], flush=True)
        if mode == "dry_run":
            text, blocks = SC.card_blocks(al, dry_run=True)
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "*キャプション（案）*"}})
            blocks.append({"type": "rich_text", "elements": [{"type": "rich_text_preformatted",
                                                              "elements": [{"type": "text", "text": SC.build_caption(al)[:2800]}]}]})
            post(channel, text, blocks, mention=True)
            state = J.record(state, al, "dry_run", now)
            continue
        vdir = work / al["id"]
        video, cover, caption, _ = render(al, dashboard, vdir, silent=silent)
        key = f"{PREFIX}/{al['id']}"
        r2_put(video, f"{key}.mp4", "video/mp4")
        alt = video.with_name(video.stem + "-alt.mp4")
        if alt.exists():
            r2_put(alt, f"{key}-alt.mp4", "video/mp4")
        from publish_reels import upload_social
        cover_url = upload_social(cover, f"cover-swell-{al['id']}.jpg")
        text, blocks = SC.card_blocks(al, dry_run=False)
        ts = post(channel, text, blocks, mention=True)
        # ここで記録する（この後で落ちても、次の判定で同じカードを出し直さない）
        state = J.record(state, al, "proposed", now)
        r2_put_json(J.prune(state, rd), skey, work)
        from slack_files import share_video
        share_video(video, channel, ts, f"うねり速報 {al['area']} {al['day']}", ":film_frames: リールの動画（ここで再生できます）")
        dtext, dblocks = SC.decision_blocks(al, caption, deadline_label(al))
        dts = post(channel, dtext, dblocks, thread_ts=ts)
        meta = {"alert": al, "caption": caption, "video_key": f"{key}.mp4", "cover_url": cover_url,
                "deadline": deadline_of(al).isoformat(), "status": "proposed",
                "slack": {"channel": channel, "ts": ts, "decision_ts": dts}, "created_at": now.isoformat(timespec="seconds")}
        r2_put_json(meta, f"{key}.json", work)
    r2_put_json(J.prune(state, rd), skey, work)
    return "posted"


# ---------------------------------------------------------------- publish（［投稿する］のあと）
def do_publish(alert_id: str, *, work: Path | None = None, now: datetime | None = None) -> str:
    import fb_reels
    from publish_reels import IG
    work = work or Path(tempfile.mkdtemp(prefix="swell-alert-pub-"))
    key = f"{PREFIX}/{alert_id}"
    meta = r2_json(f"{key}.json", work)
    if not meta:
        raise SystemExit(f"{key}.json がありません")
    sl = meta.get("slack") or {}

    def say(text: str, mention: bool = True) -> None:
        if sl.get("channel") and sl.get("ts"):
            try:
                post(sl["channel"], text, thread_ts=sl["ts"], mention=mention)
            except SystemExit as e:
                print("Slack に返せず:", str(e)[:200], flush=True)

    if meta.get("status") == "published":
        print("投稿済み", flush=True)
        return "already"
    now = now or datetime.now(JST)
    if now > datetime.fromisoformat(meta["deadline"]):
        say(f":hourglass: 期限（{deadline_label(meta['alert'])}）を過ぎたので投稿しませんでした（{alert_id}）")
        return "expired"
    video = work / f"{alert_id}.mp4"
    if not r2_get(meta["video_key"], video):
        raise SystemExit(f"R2 から動画を取れませんでした: {meta['video_key']}")
    caption, head = meta["caption"], SC.head_line(meta["alert"])
    ig = IG()
    media_id = None
    for attempt in (1, 2):
        if head in {c.split("\n", 1)[0] for c in ig.recent_captions(20)}:
            media_id = "posted"  # 応答だけ失敗して実は公開済み
            break
        try:
            media_id = ig.publish_reel(video, caption, meta.get("cover_url"))
            break
        except SystemExit as e:
            print(f"Instagram 投稿失敗（{attempt}/2）:", str(e)[:300], flush=True)
            if attempt == 2:
                raise
            time.sleep(120)
    fb = fb_reels.crosspost(video, caption)
    meta.update(status="published", ig_media_id=media_id, fb_video_id=fb,
                published_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    r2_put_json(meta, f"{key}.json", work)
    say(f":white_check_mark: うねり速報を Instagram に投稿しました（{alert_id}）" + ("。Facebook ページにも出しました" if fb else ""))
    return "published"


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--mode", choices=["dry_run", "live"], required=True)
    r.add_argument("--silent", action="store_true", help="TTS を使わない（見た目の確認用）")
    p = sub.add_parser("publish")
    p.add_argument("--alert-id", required=True)
    v = sub.add_parser("render")
    v.add_argument("--alert", type=Path, required=True)
    v.add_argument("--dashboard", type=Path, required=True)
    v.add_argument("--out-dir", type=Path, required=True)
    v.add_argument("--silent", action="store_true")
    a = ap.parse_args()
    if a.cmd == "run":
        print(do_run(a.mode, silent=a.silent), flush=True)
    elif a.cmd == "publish":
        if not ID_RE.match(a.alert_id or ""):
            print("alert_id の形が不正", flush=True)
            return 2
        print(do_publish(a.alert_id), flush=True)
    else:
        al = json.loads(a.alert.read_text(encoding="utf-8"))
        video, cover, caption, _ = render(al, json.loads(a.dashboard.read_text(encoding="utf-8")), a.out_dir, silent=a.silent)
        print(video, cover, flush=True)
        print(caption)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
