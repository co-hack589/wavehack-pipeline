"""連休の波予想のジョブ（.github/workflows/holiday-reel.yml から呼ぶ）。作りはうねり速報（swell_alert/swell_job.py）と同じで、
R2・Slack・動画の部品はそちらを使う。

  python holiday_alert/holiday_job.py due [--today 2026-12-30]
      今日（JST）に出す版があれば key を1行ずつ出す（無ければ何も出さない。workflow が重い準備を飛ばすため）
  python holiday_alert/holiday_job.py run --mode dry_run|live [--silent] [--edition KEY] [--force]
      R2 の dashboard.json を読み、holidays.json の今日の版（--edition で指定も可）を holiday_judge.py で選ぶ。
      sunrise の版は気象庁の府県天気予報（www.jma.go.jp/bosai/forecast/data/forecast/<office>.json）も読む。
      dry_run: #wave-hack-report に「試運転」のカード（根拠とキャプション案）だけ（記録は holiday-reels/state-dry.json）
      live   : 動画とカバーを作り R2 holiday-reels/ に置いて、カード → スレッドに動画 → キャプションと［投稿する］［見送る］
               ボタンはうねり速報と同じ action_id（wavehack-api が repository_dispatch swell-alert-publish を送る。
               id が YYYYMMDD-a9N なので holiday-reel.yml の publish が受け持つ）
      同じ版は1回だけ（state にあれば出さない。--force で出し直し）
  python holiday_alert/holiday_job.py publish --alert-id 20261230-a91
      R2 の holiday-reels/<id>.json を読み、期限内で未投稿なら Instagram（カバー付き）→ Facebook ページ（FB_REELS_ENABLED）
  python holiday_alert/holiday_job.py render --edition KEY --dashboard dashboard.json --out-dir out/ [--silent] [--weather w.json]
      手元で動画・カバー・キャプションだけ作る（R2・Slack・Instagram には何も送らない）。天気は --weather か気象庁から読む

環境変数: swell_job.py と同じ（CLOUDFLARE_* / SLACK_BOT_TOKEN / GEMINI_API_KEY / IG_* / FB_*）。HOLIDAY_REEL_CHANNEL（既定 #wave-hack-report）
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
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for d in ("holiday_alert", "swell_alert", "reel", "social", "edu", "report_reel"):
    sys.path.insert(0, str(ROOT / d))
import holiday_judge as H  # noqa: E402
import holiday_script as HS  # noqa: E402
import swell_job as SJ  # noqa: E402  R2・Slack の部品

JST = H.JST
PREFIX = "holiday-reels"
ID_RE = re.compile(r"^\d{8}-a9\d$")
JMA_URL = "https://www.jma.go.jp/bosai/forecast/data/forecast/{office}.json"
BG = SJ.BG


def state_key(mode: str) -> str:
    return f"{PREFIX}/state{'-dry' if mode == 'dry_run' else ''}.json"


def today_jst() -> date:
    return datetime.now(JST).date()


def deadline_label(al: dict) -> str:
    t = datetime.fromisoformat(al["deadline"])
    return f"{t.month}/{t.day} {t.hour}:{t.minute:02d}"


# ---------------------------------------------------------------- 天気（気象庁）
def offices_for(dashboard: dict, areas: list[str]) -> set[str]:
    names, _, _ = H.J.load_areas()
    out = set()
    for p in dashboard.get("points", []):
        a = H.J.area_of(p.get("point_name", ""), p.get("tide_port"), p.get("area"), names)
        if a in areas:
            c = H.class10_of(p["point_name"], a, p.get("area"))
            if c:
                out.add(H.office_of(c))
    return out


def fetch_weather(offices: set[str], d: date) -> dict[str, dict]:
    """{office: {class10: {...}}}。読めない府県は飛ばす（その地点は「天気は未取得」になる）。"""
    out = {}
    for o in sorted(offices):
        req = urllib.request.Request(JMA_URL.format(office=o), headers={"user-agent": "wavehack-pipeline/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                out[o] = H.parse_jma(json.loads(r.read().decode("utf-8")), d)
        except Exception as e:  # noqa: BLE001  天気が無くても波の予想は出せる
            print(f"気象庁 {o} を読めず: {str(e)[:120]}", flush=True)
        time.sleep(0.3)
    return out


def judge_edition(ed: dict, dashboard: dict, cfg: dict, weather: dict | None = None) -> dict:
    if ed["style"] == "sunrise" and weather is None:
        weather = fetch_weather(offices_for(dashboard, cfg["areas"]), date.fromisoformat(ed["days"][0]))
    al = H.judge(ed, dashboard, weather=weather, cfg=cfg)
    if weather is not None:
        al["weather_raw"] = weather
    return al


# ---------------------------------------------------------------- 動画
def episode(al: dict, dashboard: dict) -> dict:
    top = al.get("top") or {}
    hourly = H.hourly_for(dashboard, top.get("name", ""), date.fromisoformat(top["day"])) if top.get("day") else []
    ep = HS.build_episode(al, hourly)
    slug = BG.get(top.get("area", ""))
    ep["bg"] = f"../reel/assets/bg/{slug}.jpg" if slug and al["style"] != "sunrise" else None
    return ep


def render(al: dict, dashboard: dict, out_dir: Path, *, silent: bool = False) -> tuple[Path, Path, str, dict]:
    """(動画, カバー, キャプション, ep)。カバーは0秒目のコマ（見出しとサイズが出ている）。"""
    import render_edu
    from render_reel import FF
    out_dir.mkdir(parents=True, exist_ok=True)
    ep = episode(al, dashboard)
    (out_dir / "ep.json").write_text(json.dumps(ep, ensure_ascii=False, indent=1), encoding="utf-8")
    narr = (render_edu.silent if silent else render_edu.narrate)(ep, out_dir / "voice")
    video = out_dir / f"{al['id']}.mp4"
    render_edu.render(ep, narr, video, HERE / "template.html")
    cover = out_dir / f"{al['id']}-cover.jpg"
    subprocess.run([FF, "-v", "error", "-y", "-ss", "0.3", "-i", str(video), "-frames:v", "1", "-q:v", "2", str(cover)],
                   check=True, capture_output=True)
    import reel_render
    reel_render.alt_version(video)
    caption = HS.build_caption(al)
    (out_dir / "caption.txt").write_text(caption, encoding="utf-8")
    return video, cover, caption, ep


# ---------------------------------------------------------------- run
def do_run(mode: str, *, silent: bool = False, edition: str | None = None, force: bool = False,
           today: date | None = None, work: Path | None = None) -> str:
    cfg = H.load_config()
    errs = H.validate_config(cfg)
    if errs:
        raise SystemExit("holidays.json: " + " / ".join(errs))
    eds = H.editions_for(cfg, today or today_jst(), edition)
    if not eds:
        print("今日の版はありません", flush=True)
        return "none"
    work = work or Path(tempfile.mkdtemp(prefix="holiday-reel-"))
    skey = state_key(mode)
    state = SJ.r2_json(skey, work) or {"editions": {}}
    eds = [e for e in eds if force or not H.already(state, H.edition_id(e))]
    if not eds:
        print("今日の版はカードを出し済み", flush=True)
        return "already"
    dashboard = SJ.r2_json("dashboard.json", work)
    if not dashboard:
        raise SystemExit("dashboard.json がありません")
    channel = os.environ.get("HOLIDAY_REEL_CHANNEL", "").strip() or SJ.REPORT_CHANNEL
    now = datetime.now(timezone.utc)
    for ed in eds:
        al = judge_edition(ed, dashboard, cfg)
        print("版:", al["id"], al["key"], "top:", (al.get("top") or {}).get("name"), flush=True)
        if not al.get("top"):
            SJ.post(channel, f":warning: 連休の波予想（{al['key']}）: 出せる地点がありませんでした（{al['run_date']} の予報）", mention=True)
            continue
        caption = HS.build_caption(al)
        if mode == "dry_run":
            text, blocks = HS.card_blocks(al, dry_run=True)
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "*キャプション（案）*"}})
            blocks.append({"type": "rich_text", "elements": [{"type": "rich_text_preformatted",
                                                              "elements": [{"type": "text", "text": caption[:2800]}]}]})
            SJ.post(channel, text, blocks, mention=True)
            state = H.record(state, al, "dry_run", now)
            SJ.r2_put_json(state, skey, work)
            continue
        vdir = work / al["id"]
        video, cover, caption, _ = render(al, dashboard, vdir, silent=silent)
        key = f"{PREFIX}/{al['id']}"
        SJ.r2_put(video, f"{key}.mp4", "video/mp4")
        alt = video.with_name(video.stem + "-alt.mp4")
        if alt.exists():
            SJ.r2_put(alt, f"{key}-alt.mp4", "video/mp4")
        from publish_reels import upload_social
        cover_url = upload_social(cover, f"cover-holiday-{al['id']}.jpg")
        text, blocks = HS.card_blocks(al, dry_run=False)
        ts = SJ.post(channel, text, blocks, mention=True)
        state = H.record(state, al, "proposed", now)  # この後で落ちても同じカードを出し直さない
        SJ.r2_put_json(state, skey, work)
        from slack_files import share_video
        share_video(video, channel, ts, f"連休の波予想 {al['key']}", ":film_frames: リールの動画（ここで再生できます）")
        dtext, dblocks = HS.decision_blocks(al, caption, deadline_label(al))
        dts = SJ.post(channel, dtext, dblocks, thread_ts=ts)
        meta = {"alert": {k: v for k, v in al.items() if k != "weather_raw"}, "caption": caption, "video_key": f"{key}.mp4",
                "cover_url": cover_url, "deadline": al["deadline"], "status": "proposed",
                "slack": {"channel": channel, "ts": ts, "decision_ts": dts}, "created_at": now.isoformat(timespec="seconds")}
        SJ.r2_put_json(meta, f"{key}.json", work)
    return "posted"


# ---------------------------------------------------------------- publish（［投稿する］のあと）
def do_publish(alert_id: str, *, work: Path | None = None, now: datetime | None = None) -> str:
    import fb_reels
    from publish_reels import IG
    work = work or Path(tempfile.mkdtemp(prefix="holiday-reel-pub-"))
    key = f"{PREFIX}/{alert_id}"
    meta = SJ.r2_json(f"{key}.json", work)
    if not meta:
        raise SystemExit(f"{key}.json がありません")
    sl = meta.get("slack") or {}

    def say(text: str) -> None:
        if sl.get("channel") and sl.get("ts"):
            try:
                SJ.post(sl["channel"], text, thread_ts=sl["ts"], mention=True)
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
    if not SJ.r2_get(meta["video_key"], video):
        raise SystemExit(f"R2 から動画を取れませんでした: {meta['video_key']}")
    caption, head = meta["caption"], HS.head_line(meta["alert"])
    # 同じファイルは何度送っても ProcessingFailedError になることがある（12/30 乗り納めで発生）。
    # 波レポートと同じく、変換し直した版（-alt.mp4）と交互に送る edu/publish_edu.publish を使う
    SJ.r2_get(meta["video_key"].replace(".mp4", "-alt.mp4"), video.with_name(video.stem + "-alt.mp4"))  # 無くてもよい
    import publish_edu
    ig = IG()
    if head in {c.split("\n", 1)[0] for c in ig.recent_captions(20)}:
        media_id = "posted"  # 応答だけ失敗して実は公開済み
    else:
        media_id = publish_edu.publish(ig, video, caption, 300, waits=(60, 180, 300))
    fb = fb_reels.crosspost(video, caption)
    meta.update(status="published", ig_media_id=media_id, fb_video_id=fb,
                published_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    SJ.r2_put_json(meta, f"{key}.json", work)
    say(f":white_check_mark: 連休の波予想を Instagram に投稿しました（{alert_id}）" + ("。Facebook ページにも出しました" if fb else ""))
    return "published"


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    du = sub.add_parser("due")
    du.add_argument("--today")
    r = sub.add_parser("run")
    r.add_argument("--mode", choices=["dry_run", "live"], required=True)
    r.add_argument("--silent", action="store_true")
    r.add_argument("--edition", default="")
    r.add_argument("--force", action="store_true")
    p = sub.add_parser("publish")
    p.add_argument("--alert-id", required=True)
    v = sub.add_parser("render")
    v.add_argument("--edition", required=True)
    v.add_argument("--dashboard", type=Path, required=True)
    v.add_argument("--out-dir", type=Path, required=True)
    v.add_argument("--weather", type=Path)
    v.add_argument("--silent", action="store_true")
    a = ap.parse_args()
    if a.cmd == "due":
        t = date.fromisoformat(a.today) if a.today else today_jst()
        for e in H.editions_for(H.load_config(), t):
            print(e["key"])
    elif a.cmd == "run":
        print(do_run(a.mode, silent=a.silent, edition=a.edition or None, force=a.force), flush=True)
    elif a.cmd == "publish":
        if not ID_RE.match(a.alert_id or ""):
            print("alert_id の形が不正", flush=True)
            return 2
        print(do_publish(a.alert_id), flush=True)
    else:
        cfg = H.load_config()
        eds = H.editions_for(cfg, today_jst(), a.edition)
        if not eds:
            print("その版はありません", flush=True)
            return 2
        dash = json.loads(a.dashboard.read_text(encoding="utf-8"))
        weather = json.loads(a.weather.read_text(encoding="utf-8")) if a.weather else None
        al = judge_edition(eds[0], dash, cfg, weather)
        a.out_dir.mkdir(parents=True, exist_ok=True)
        (a.out_dir / "alert.json").write_text(json.dumps(al, ensure_ascii=False, indent=1), encoding="utf-8")
        video, cover, caption, _ = render(al, dash, a.out_dir, silent=a.silent)
        print(video, cover, flush=True)
        print(caption)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
