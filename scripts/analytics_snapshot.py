"""運営ダッシュボード（wavehack.surf/admin）の GA4・Search Console の数字を集めて API に送る。

  # GitHub Actions（analytics-snapshot.yml）: google-github-actions/auth が作ったアクセストークンで読む
  GOOGLE_ACCESS_TOKEN=... WAVEHACK_API_URL=... WAVEHACK_CRON_SECRET=... python3 scripts/analytics_snapshot.py --post

  # 送らずにファイルへ書く（確認用）
  GOOGLE_ACCESS_TOKEN=... python3 scripts/analytics_snapshot.py --out analytics.json

送るキー（POST /admin/snapshot、metrics_snapshots の key ごとに上書き）:
  ga4 / gsc — Mac の wavehack-admin-collector/collect.py と同じ形（collector: "actions" 付き）
  articles  — 記事（/news/*・/guide/*）ごとの閲覧状況
  search    — サイト全体の検索流入

公開リポジトリなので、ログには数字を出さない（送ったキーと件数だけ）。
外部ライブラリ不要。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# GA4 プロパティの時間帯と同じ。GA4 の yesterday・Search Console の3日前と日付をそろえる
TOKYO = ZoneInfo("Asia/Tokyo")


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


snap = _load("analytics_snapshot", "src/wavehack_pipeline/analytics_snapshot.py")


def post_snapshot(api: str, secret: str, key: str, data: dict) -> None:
    req = urllib.request.Request(
        f"{api.rstrip('/')}/admin/snapshot",
        data=json.dumps({"key": key, "data": data}, ensure_ascii=False).encode(),
        headers={"authorization": f"Bearer {secret}", "content-type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=90) as res:
            if res.status != 200:
                raise RuntimeError(f"API {res.status}")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"API {e.code}") from None


def describe(key: str, data: dict) -> str:
    if key == "articles":
        return f"記事 {data.get('count', 0)} 件"
    if key == "ga4":
        return f"{len(data.get('daily', []))} 日分"
    if key == "gsc":
        return f"{len(data.get('daily', []))} 日分"
    if key == "search":
        parts = [k for k in ("organic", "gsc") if data.get(k)]
        return "・".join(parts) or "空"
    return ""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--post", action="store_true", help="API の /admin/snapshot に送る")
    ap.add_argument("--out", type=Path, help="集計を JSON に書き出す（数字が入るので公開の場所に置かない）")
    ap.add_argument("--site", default=os.environ.get("GSC_SITE", snap.GSC_SITE))
    args = ap.parse_args(argv)

    token = os.environ.get("GOOGLE_ACCESS_TOKEN", "").strip()
    if not token:
        print("GOOGLE_ACCESS_TOKEN がありません（Google の認証に失敗した可能性）", file=sys.stderr)
        return 1
    if args.post and not (os.environ.get("WAVEHACK_API_URL") and os.environ.get("WAVEHACK_CRON_SECRET")):
        print("WAVEHACK_API_URL / WAVEHACK_CRON_SECRET がありません", file=sys.stderr)
        return 1

    today = datetime.now(TOKYO).date()
    data, errors, notes = snap.collect(snap.make_ga4_run(token), snap.make_gsc_run(token, args.site), today, args.site)
    # 問い合わせの名前とステータスだけ（数字・応答の本文は出さない）
    for e in errors:
        print(f"取得できませんでした: {e}", file=sys.stderr)
    for note in notes:
        print(note)

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    failed = bool(errors)
    if args.post:
        for key, value in data.items():
            try:
                post_snapshot(os.environ["WAVEHACK_API_URL"], os.environ["WAVEHACK_CRON_SECRET"], key, value)
                print(f"{key}: 送信しました（{describe(key, value)}）")
            except Exception as e:  # noqa: BLE001
                failed = True
                print(f"{key}: 送信できませんでした {str(e)[:80]}", file=sys.stderr)
    else:
        for key, value in data.items():
            print(f"{key}: 集計しました（{describe(key, value)}）")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
