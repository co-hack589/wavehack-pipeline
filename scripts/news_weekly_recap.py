"""ニュース「今週の波の振り返り」を R2 の日ごとの要約アーカイブから作り、wavehack-api に公開を依頼する。

  # ローカルで確かめる（R2 は読むだけ。API には送らない）
  python3 scripts/news_weekly_recap.py --week-start 2026-11-23 --store r2 --out out/news/weekly.json
  python3 scripts/news_weekly_recap.py --week-start 2026-11-23 --store local --local-dir /tmp/archive --out out/news/weekly.json

  # 本番（GitHub Actions の news-weekly.yml）: 直前の月〜日を作って POST /news/articles（承認なしで自動公開）
  python3 scripts/news_weekly_recap.py --store r2 --publish

- --week-start を省くと、日本時間の今日から見た直前の月曜〜日曜
- 1日でも欠けている・確定していない日があれば止まる（--allow-partial で、欠けを本文に書いて続ける）
- --publish のときは先に GET /news/articles/weekly-YYYY-MM-DD を聞き、既にあれば何もしない（何度起動しても1本）
- 本文の数字が集計に無いものを含んでいたら止まる（news_weekly.check_numbers）
- --illustrate-cmd を付けると、記事を書き出した後にイラスト生成のコマンド（運営者の Mac の codex）を呼ぶ。
  Actions では使わない（Mac が要るため。news-drafter/illustrate.sh が後から差し替える）

env（--publish のとき）: WAVEHACK_API_URL / WAVEHACK_CRON_SECRET
R2 の読み込みは wrangler（CLOUDFLARE_ACCOUNT_ID / CLOUDFLARE_API_TOKEN）。読むだけで書かない。
外部ライブラリ不要。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


nw = _load("news_weekly", "src/wavehack_pipeline/news_weekly.py")
# R2 の読み込み（wrangler）はアーカイブの更新と同じ実装を使う（get だけ呼ぶ）
uda = _load("update_daily_archive", "scripts/update_daily_archive.py")


def make_getter(store: str, local_dir: Path | None):
    if store == "r2":
        r2 = uda.WranglerR2Store()

        def get(key: str):
            raw = r2.get(key)
            return None if raw is None else json.loads(raw.decode("utf-8"))
        return get
    root = Path(local_dir or ROOT / "output" / "archive")

    def get_local(key: str):
        p = root / key
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None
    return get_local


def api(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    base = os.environ["WAVEHACK_API_URL"].rstrip("/")
    req = urllib.request.Request(
        f"{base}{path}", method=method,
        data=None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"authorization": f"Bearer {os.environ['WAVEHACK_CRON_SECRET']}",
                 "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            return res.status, json.loads(res.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--week-start", help="月曜の日付 YYYY-MM-DD（省略時は直前の月〜日）")
    ap.add_argument("--store", choices=["r2", "local"], default="r2")
    ap.add_argument("--local-dir", type=Path)
    ap.add_argument("--allow-partial", action="store_true")
    ap.add_argument("--out", type=Path, help="記事 JSON の書き出し先")
    ap.add_argument("--recap-out", type=Path, help="集計 JSON の書き出し先")
    ap.add_argument("--prompt-out", type=Path, help="生成イラストのプロンプト（JSON: facts/prompt/alt）の書き出し先")
    ap.add_argument("--publish", action="store_true", help="wavehack-api に公開を依頼する")
    ap.add_argument("--illustrate-cmd", help="記事 JSON のパスを最後の引数に付けて呼ぶコマンド（Mac 用）")
    a = ap.parse_args(argv)

    today = datetime.now(nw.JST).date()
    start = date.fromisoformat(a.week_start) if a.week_start else nw.last_full_week(today)
    slug = f"weekly-{start.isoformat()}"

    if a.publish:
        status, _ = api("GET", f"/news/articles/{slug}")
        if status == 200:
            print(f"[news-weekly] {slug} は公開済み。何もしません")
            return 0
        if status not in (404,):
            print(f"[news-weekly] API の確認に失敗しました（{status}）", file=sys.stderr)
            return 1

    try:
        week = nw.load_week(make_getter(a.store, a.local_dir), start, allow_partial=a.allow_partial)
    except nw.MissingData as e:
        print(f"[news-weekly] {slug}: {e}", file=sys.stderr)
        return 3
    recap = nw.aggregate(week)
    article = nw.build_article(recap)
    bad = nw.check_numbers(article, recap)
    if bad:
        print(f"[news-weekly] 本文に集計に無い数字があります: {bad}", file=sys.stderr)
        return 2

    if a.recap_out:
        a.recap_out.parent.mkdir(parents=True, exist_ok=True)
        a.recap_out.write_text(nw.recap_to_json(recap), encoding="utf-8")
    if a.prompt_out:
        a.prompt_out.parent.mkdir(parents=True, exist_ok=True)
        a.prompt_out.write_text(json.dumps(nw.illustration_prompt(recap), ensure_ascii=False, indent=1), encoding="utf-8")
    if a.out:
        a.out.parent.mkdir(parents=True, exist_ok=True)
        a.out.write_text(json.dumps(article, ensure_ascii=False, indent=1), encoding="utf-8")
    # 公開リポジトリの Actions なのでログには題と件数だけを出す（本文は出さない）
    print(f"[news-weekly] {slug}: 題「{article['title']}」 地点={recap['total_points']} "
          f"欠け={recap['method']['missing_days']} 未確定={recap['method']['partial_days']}")

    if a.illustrate_cmd and a.out:
        subprocess.run([*a.illustrate_cmd.split(), str(a.out)], check=False)

    if a.publish:
        status, res = api("POST", "/news/articles", {"article": article, "checks": {"numbers_unmatched": bad}})
        if status not in (200, 201):
            print(f"[news-weekly] 公開に失敗しました（{status} {res.get('error')}）", file=sys.stderr)
            return 1
        print(f"[news-weekly] 公開しました: {res.get('url')} version={res.get('version')} review={res.get('review')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
