"""運営ダッシュボード（wavehack.surf/admin）の Meta 広告の成績を集めて API に送る。

  # GitHub Actions（analytics-snapshot.yml の meta-ads ジョブ）
  META_ADS_ACCESS_TOKEN=... META_AD_ACCOUNT_ID=... WAVEHACK_API_URL=... WAVEHACK_CRON_SECRET=... \\
    python3 scripts/meta_ads_snapshot.py --post

  # 送らずにファイルへ書く（確認用。数字が入るので公開の場所に置かない）
  META_ADS_ACCESS_TOKEN=... META_AD_ACCOUNT_ID=... python3 scripts/meta_ads_snapshot.py --out meta_ads.json

META_ADS_ACCESS_TOKEN・META_AD_ACCOUNT_ID のどちらかが無いときは「未設定」と出して何もしない（成功で終わる）。
任意: IG_USER_ID・IG_ACCESS_TOKEN（あれば Instagram の日ごとのフォロー数と今のフォロワー数も data["instagram"] に入れる。
  取れなくても広告の数字は送る）・IG_API_HOST（既定 graph.facebook.com。IG_ACCESS_TOKEN は Facebook ページのトークン）・IG_API_VERSION（既定 v26.0）
任意: META_ADS_SINCE（広告開始日 YYYY-MM-DD。既定 2026-12-08）・META_ADS_API_VERSION（既定 v27.0）
送るキー: meta_ads（POST /admin/snapshot、metrics_snapshots の key ごとに上書き）
公開リポジトリなので、ログには数字・トークンを出さない（日数・件数だけ）。外部ライブラリ不要。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
# 広告アカウントのタイムゾーン（Asia/Tokyo で作る）と日付をそろえる
TOKYO = ZoneInfo("Asia/Tokyo")


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


meta = _load("meta_ads_snapshot", "src/wavehack_pipeline/meta_ads_snapshot.py")


def post_snapshot(api: str, secret: str, data: dict) -> None:
    req = urllib.request.Request(
        f"{api.rstrip('/')}/admin/snapshot",
        data=json.dumps({"key": "meta_ads", "data": data}, ensure_ascii=False).encode(),
        headers={"authorization": f"Bearer {secret}", "content-type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=90) as res:
            if res.status != 200:
                raise RuntimeError(f"API {res.status}")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"API {e.code}") from None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--post", action="store_true", help="API の /admin/snapshot に送る")
    ap.add_argument("--out", type=Path, help="集計を JSON に書き出す（数字が入るので公開の場所に置かない）")
    args = ap.parse_args(argv)

    token = os.environ.get("META_ADS_ACCESS_TOKEN", "").strip()
    account = os.environ.get("META_AD_ACCOUNT_ID", "").strip()
    if not token or not account:
        print("Meta 広告は未設定です（META_ADS_ACCESS_TOKEN・META_AD_ACCOUNT_ID が無いので何もしません）")
        return 0
    if args.post and not (os.environ.get("WAVEHACK_API_URL") and os.environ.get("WAVEHACK_CRON_SECRET")):
        print("WAVEHACK_API_URL / WAVEHACK_CRON_SECRET がありません", file=sys.stderr)
        return 1

    since = os.environ.get("META_ADS_SINCE", "").strip() or meta.DEFAULT_SINCE
    version = os.environ.get("META_ADS_API_VERSION", "").strip() or meta.API_VERSION
    today = datetime.now(TOKYO).date()
    try:
        data = meta.collect(meta.http_get, account, token, today, since, version)
    except Exception as e:  # noqa: BLE001
        # MetaError は HTTP ステータスとエラーコードだけ。それ以外は種類だけ（URL にトークンが入るため）
        msg = str(e) if isinstance(e, (meta.MetaError, ValueError)) else type(e).__name__
        print(f"取得できませんでした: {msg[:120]}", file=sys.stderr)
        return 1
    if data is None:
        print(f"広告開始日（{since}）の前なので送りません")
        return 0

    ig_user = os.environ.get("IG_USER_ID", "").strip()
    ig_token = os.environ.get("IG_ACCESS_TOKEN", "").strip()
    ig = None
    if ig_user and ig_token:
        ig = meta.collect_instagram_follows(
            meta.http_get, ig_user, ig_token, today,
            os.environ.get("IG_API_HOST", "").strip() or meta.IG_API_HOST,
            os.environ.get("IG_API_VERSION", "").strip() or meta.IG_API_VERSION,
        )
        ig_out: dict = {}
        if ig and ig.get("follows"):
            ig_out.update({"follows": ig["follows"], "source": ig.get("source")})
        followers = meta.collect_instagram_followers(
            meta.http_get, ig_user, ig_token,
            os.environ.get("IG_API_HOST", "").strip() or meta.IG_API_HOST,
            os.environ.get("IG_API_VERSION", "").strip() or meta.IG_API_VERSION,
        )
        if followers is not None:
            # { その日の終わりの時点の日: 数 }。API が前の記録と合わせて日ごとの履歴にする
            ig_out["followers"] = {meta.followers_day(time.time()): followers}
        print("Instagram: フォロワー数 " + ("取得" if followers is not None else "取れませんでした"))
        if ig_out:
            data["instagram"] = ig_out
    print(meta.describe_instagram(ig))
    print("actions の種類: " + (", ".join(data.get("actionTypes") or []) or "なし"))

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    if args.post:
        try:
            post_snapshot(os.environ["WAVEHACK_API_URL"], os.environ["WAVEHACK_CRON_SECRET"], data)
        except Exception as e:  # noqa: BLE001
            print(f"meta_ads: 送信できませんでした {str(e)[:80]}", file=sys.stderr)
            return 1
        print(f"meta_ads: 送信しました（{meta.describe(data)}）")
    else:
        print(f"meta_ads: 集計しました（{meta.describe(data)}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
