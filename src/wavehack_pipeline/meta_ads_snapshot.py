"""運営ダッシュボード（wavehack.surf/admin）用に Meta 広告（Facebook・Instagram 広告）の成績を集める。

GitHub Actions（.github/workflows/analytics-snapshot.yml の meta-ads ジョブ）から
scripts/meta_ads_snapshot.py 経由で呼ぶ。API の POST /admin/snapshot に key "meta_ads" で送る。

- Marketing API の Insights を広告アカウント単位で読む:
    GET https://graph.facebook.com/{版}/act_{広告アカウントID}/insights
      level=ad, time_increment=1（日別）, time_range={since, until}
  広告 × 日の行（消化額・表示回数・リンクのクリック）だけを送り、日別・直近7日・累計・
  広告セット別・広告別の集計は API（wavehack-api の src/lib/meta-ads.ts）でする
- 必要な権限は ads_read だけ（システムユーザーのトークン）
- Meta への問い合わせは関数（get）を外から渡す。テストでは応答の例を返す関数を渡す
- 外部ライブラリ不要（urllib だけ）
- 公開リポジトリなので、ログに数字・トークン・応答の本文を出さない
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import date, timedelta

# Marketing API の版。v24.0 は 2026-10-06 で終了。v27.0 は 2026-11-04 公開（Graph API の changelog で確認）
API_VERSION = "v27.0"
# 広告開始日（App Store の ct=meta_* を付けた広告）。META_ADS_SINCE で変えられる
DEFAULT_SINCE = "2026-12-08"
# 送る期間の上限（日）。metrics_snapshots の 1 行を大きくしすぎない
MAX_DAYS = 120

FIELDS = [
    "date_start",
    "date_stop",
    "account_currency",
    "campaign_id",
    "campaign_name",
    "adset_id",
    "adset_name",
    "ad_id",
    "ad_name",
    "spend",
    "impressions",
    "inline_link_clicks",
    "actions",
]

MetaGet = Callable[[str], dict]  # URL（access_token 付き）-> JSON


class MetaError(RuntimeError):
    """Meta の失敗。HTTP ステータスとエラーコードだけを持つ（本文・トークンは持たない）"""

    def __init__(self, status: int, code: object = None, subcode: object = None, kind: object = None):
        self.status = status
        self.code = code
        parts = [f"HTTP {status}"]
        if code is not None:
            parts.append(f"code {code}")
        if subcode is not None:
            parts.append(f"subcode {subcode}")
        if kind:
            parts.append(str(kind)[:40])
        super().__init__("Meta: " + " ".join(parts))


def account_path(account_id: str) -> str:
    """'act_123' でも '123' でも act_123 にする。数字以外が混ざれば ValueError"""
    a = (account_id or "").strip()
    a = a.removeprefix("act_")
    if not a.isdigit():
        raise ValueError("META_AD_ACCOUNT_ID は数字（act_ 付きでも可）にしてください")
    return f"act_{a}"


def date_range(today: date, since: str = DEFAULT_SINCE) -> tuple[str, str] | None:
    """(since, until)。広告開始前は None。MAX_DAYS を超えたら直近 MAX_DAYS 日"""
    start = date.fromisoformat(since)
    if today < start:
        return None
    start = max(start, today - timedelta(days=MAX_DAYS - 1))
    return str(start), str(today)


def insights_url(account_id: str, since: str, until: str, token: str, version: str = API_VERSION) -> str:
    q = urllib.parse.urlencode({
        "level": "ad",
        "time_increment": "1",
        "time_range": json.dumps({"since": since, "until": until}, separators=(",", ":")),
        "fields": ",".join(FIELDS),
        "limit": "500",
        "access_token": token,
    })
    return f"https://graph.facebook.com/{version}/{account_path(account_id)}/insights?{q}"


def fetch_rows(get: MetaGet, first_url: str, max_pages: int = 50) -> list[dict]:
    """paging.next をたどって data を全部集める"""
    rows: list[dict] = []
    url: str | None = first_url
    for _ in range(max_pages):
        if not url:
            return rows
        body = get(url)
        rows.extend(body.get("data") or [])
        url = (body.get("paging") or {}).get("next")
    if url:
        raise RuntimeError(f"Meta: {max_pages} ページを超えました")
    return rows


def _num(v) -> float:
    try:
        n = float(v)
    except (TypeError, ValueError):
        return 0.0
    return n if n >= 0 else 0.0


def _int_or_float(n: float):
    return int(n) if n == int(n) else round(n, 2)


def _landing_page_views(actions: object) -> int:
    """actions（[{"action_type": ..., "value": "12"}]）から landing_page_view の数。無ければ 0"""
    if not isinstance(actions, list):
        return 0
    for a in actions:
        if isinstance(a, dict) and a.get("action_type") == "landing_page_view":
            return int(_num(a.get("value")))
    return 0


def build_snapshot(raw: list[dict], since: str, until: str) -> dict:
    """Insights の行（広告 × 日）を API に送る形にする（純粋関数）。

    数字は Insights では文字列（"1500" など）。無い指標（クリック 0 の日など）は 0 にする。
    """
    rows = []
    currency = None
    for r in raw:
        day = r.get("date_start")
        ad_id, adset_id = r.get("ad_id"), r.get("adset_id")
        if not day or not ad_id or not adset_id:
            continue
        currency = currency or r.get("account_currency")
        rows.append({
            "date": day,
            "campaignId": r.get("campaign_id"),
            "campaignName": r.get("campaign_name"),
            "adsetId": adset_id,
            "adsetName": r.get("adset_name"),
            "adId": ad_id,
            "adName": r.get("ad_name"),
            "spend": _int_or_float(_num(r.get("spend"))),
            "impressions": int(_num(r.get("impressions"))),
            "linkClicks": int(_num(r.get("inline_link_clicks"))),
            "landingPageViews": _landing_page_views(r.get("actions")),
        })
    rows.sort(key=lambda x: (x["date"], x["adsetId"], x["adId"]))
    return {
        "collector": "actions",
        "currency": currency,
        "since": since,
        "until": until,
        "rows": rows,
    }


def describe(data: dict) -> str:
    """ログ用（件数だけ。金額などは出さない）"""
    rows = data.get("rows") or []
    days = len({r["date"] for r in rows})
    ads = len({r["adId"] for r in rows})
    return f"{days} 日分・広告 {ads} 件・{len(rows)} 行"


# ---- Meta への問い合わせ（実物） ----------------------------------------------

def http_get(url: str, timeout: int = 60) -> dict:
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return json.loads(res.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        # 本文の message はログに出さない（公開リポジトリ）。コードと種類だけ
        code = subcode = kind = None
        try:
            err = (json.loads(e.read().decode() or "{}") or {}).get("error") or {}
            code, subcode, kind = err.get("code"), err.get("error_subcode"), err.get("type")
        except Exception:  # noqa: BLE001, S110 — 本文が JSON でなければステータスだけ
            pass
        raise MetaError(e.code, code, subcode, kind) from None
    except urllib.error.URLError as e:
        # URL（トークン入り）を例外に残さない
        raise RuntimeError(f"Meta: 接続できませんでした（{type(e.reason).__name__}）") from None


def collect(get: MetaGet, account_id: str, token: str, today: date, since: str = DEFAULT_SINCE,
            version: str = API_VERSION) -> dict | None:
    """送る data を返す。広告開始前は None"""
    rng = date_range(today, since)
    if rng is None:
        return None
    s, u = rng
    raw = fetch_rows(get, insights_url(account_id, s, u, token, version))
    return build_snapshot(raw, s, u)
