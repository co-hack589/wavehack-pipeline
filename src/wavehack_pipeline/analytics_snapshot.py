"""運営ダッシュボード（wavehack.surf/admin）用に GA4 と Search Console の集計を作る。

GitHub Actions（.github/workflows/analytics-snapshot.yml）から scripts/analytics_snapshot.py 経由で呼ぶ。
Mac の wavehack-admin-collector/collect.py と同じ形の ga4 / gsc に加えて、
記事（/news/*・/guide/*・/howto/*）の閲覧状況 articles と、サイト全体の検索流入 search を作る。

- Google への問い合わせは関数（ga4_run / gsc_run）を外から渡す。テストでは応答の例を返す関数を渡す
- 外部ライブラリ不要（urllib だけ）
- /admin へのアクセス（運営者本人）は、記事・検索の数字から除く（パスで判定）
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta
from typing import Callable

GA4_PROPERTY = "properties/544235918"
# サービスアカウントは URL プレフィックスのプロパティにだけ追加してある（sc-domain は無し）
GSC_SITE = "https://wavehack.surf/"

ARTICLE_RE = r"/(news|guide|howto)/[^/?#]+/?"
_ARTICLE_PATH = re.compile(r"^/(news|guide|howto)/([^/?#]+)/?$")
# 指名検索。GSC の検索語は小文字になっている。RE2
BRAND_RE = r"wave ?hack|ウ[ェエ][ーイ]?ブ ?ハック"
CTA_EVENTS = ["news_cta_click", "guide_cta_click"]

CHANNEL_LABEL = {
    "Organic Social": "SNS",
    "Direct": "直接",
    "Organic Search": "検索",
    "Referral": "他サイト",
    "Paid Social": "SNS 広告",
    "Paid Search": "検索広告",
    "Unassigned": "不明",
}

Ga4Run = Callable[[dict], dict]  # {name: request} -> {name: response}
GscRun = Callable[[dict], dict]  # {name: body} -> {name: rows}


# ---- 小物 ------------------------------------------------------------------

def article_path(path: str) -> str | None:
    """/news/slug・/guide/slug・/howto/slug（末尾スラッシュ・クエリ・フルURL可）を /news/slug に揃える。記事でなければ None"""
    if not path:
        return None
    if path.startswith("http"):
        path = urllib.parse.urlparse(path).path
    path = path.split("?", 1)[0].split("#", 1)[0]
    m = _ARTICLE_PATH.match(path)
    return f"/{m.group(1)}/{m.group(2)}" if m else None


def url_path(url: str) -> str:
    p = urllib.parse.urlparse(url).path if url.startswith("http") else url
    return p if p == "/" else p.rstrip("/")


def _rows(resp: dict | None) -> list[list[str]]:
    """GA4 REST の応答を [次元..., 指標...] の文字列の行にする"""
    out = []
    for r in (resp or {}).get("rows", []) or []:
        out.append([v.get("value", "") for v in r.get("dimensionValues", [])]
                   + [v.get("value", "0") for v in r.get("metricValues", [])])
    return out


def _int(v) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def _ymd(s: str) -> str:
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}" if len(s) == 8 and s.isdigit() else s


def _sf(field: str, match: str, value: str) -> dict:
    return {"filter": {"fieldName": field, "stringFilter": {"matchType": match, "value": value}}}


def _and(*exprs: dict) -> dict:
    return {"andGroup": {"expressions": list(exprs)}}


def _not(expr: dict) -> dict:
    return {"notExpression": expr}


def _req(dims, mets, start, end="today", flt=None, order_date=False, limit=1000) -> dict:
    r = {
        "dimensions": [{"name": d} for d in dims],
        "metrics": [{"name": m} for m in mets],
        "dateRanges": [{"startDate": start, "endDate": end}],
        "limit": limit,
    }
    if flt:
        r["dimensionFilter"] = flt
    if order_date:
        r["orderBys"] = [{"dimension": {"dimensionName": "date"}}]
    return r


LANDING_ARTICLE = _sf("landingPage", "FULL_REGEXP", ARTICLE_RE)
PAGE_ARTICLE = _sf("pagePath", "FULL_REGEXP", ARTICLE_RE)
ORGANIC = _sf("sessionDefaultChannelGroup", "EXACT", "Organic Search")
NOT_ADMIN_LANDING = _not(_sf("landingPage", "BEGINS_WITH", "/admin"))


# ---- GA4 の問い合わせ --------------------------------------------------------

def ga4_overview_requests() -> dict[str, dict]:
    """ga4 キー用。Mac の collect.py と同じ問い合わせ（期間も同じく今日まで）。記事・検索とは別の batch で出す"""
    return {
        "overview_daily": _req(["date"], ["activeUsers", "newUsers", "sessions"], "59daysAgo", order_date=True),
        "overview_sources": _req(["sessionSource", "sessionDefaultChannelGroup"], ["sessions"], "27daysAgo"),
        "overview_devices": _req(["deviceCategory", "operatingSystem"], ["activeUsers"], "27daysAgo"),
    }


# 記事・検索の期間は昨日で締める（今日の途中の数字を混ぜない）。GA4 プロパティの時間帯は Asia/Tokyo
D7, D28, D56, END = "7daysAgo", "28daysAgo", "56daysAgo", "yesterday"


def ga4_content_requests() -> dict[str, dict]:
    """articles・search 用。名前 → runReport の本文（property は付けない）"""
    page = _and(PAGE_ARTICLE, NOT_ADMIN_LANDING)
    land = _and(LANDING_ARTICLE, NOT_ADMIN_LANDING)
    return {
        # 記事ごとの表示回数・ユーザー数（入口が /admin のセッションは除く）
        "views_7": _req(["pagePath"], ["screenPageViews", "totalUsers"], D7, END, flt=page),
        "views_28": _req(["pagePath"], ["screenPageViews", "totalUsers"], D28, END, flt=page),
        "titles_28": _req(["pagePath", "pageTitle"], ["screenPageViews"], D28, END, flt=page),
        "total_7": _req([], ["screenPageViews", "totalUsers"], D7, END, flt=page),
        "total_28": _req([], ["screenPageViews", "totalUsers"], D28, END, flt=page),
        # 記事が入口の、検索（Organic Search）からのセッション
        "organic_7": _req(["landingPage"], ["sessions"], D7, END, flt=_and(LANDING_ARTICLE, ORGANIC)),
        "organic_28": _req(["landingPage"], ["sessions"], D28, END, flt=_and(LANDING_ARTICLE, ORGANIC)),
        # 記事が入口のセッションが、どこへ進んだか（28日）
        "flow_land": _req(["landingPage"], ["sessions"], D28, END, flt=land),
        "flow_spots": _req(["landingPage"], ["sessions"], D28, END,
                           flt=_and(LANDING_ARTICLE, _sf("pagePath", "BEGINS_WITH", "/spots/"))),
        "flow_signup": _req(["landingPage"], ["sessions"], D28, END,
                            flt=_and(LANDING_ARTICLE, _sf("pagePath", "FULL_REGEXP", r"/(signup|pricing)(/.*)?"))),
        "flow_cta": _req(["landingPage"], ["sessions"], D28, END,
                         flt=_and(LANDING_ARTICLE, {"filter": {"fieldName": "eventName", "inListFilter": {"values": CTA_EVENTS}}})),
        "flow_trial": _req(["landingPage"], ["sessions"], D28, END,
                           flt=_and(LANDING_ARTICLE, _sf("eventName", "EXACT", "trial_start"))),
        # サイト全体の検索流入（日別。前の28日と比べるため 56 日）。/admin が入口のセッションは除く
        "organic_daily": _req(["date"], ["sessions"], D56, END, flt=_and(ORGANIC, NOT_ADMIN_LANDING), order_date=True),
    }


def ga4_requests() -> dict[str, dict]:
    """全部（テスト用）"""
    return {**ga4_overview_requests(), **ga4_content_requests()}


def ga4_optional_requests() -> dict[str, dict]:
    """GA4 のカスタム定義（イベントの position）が無いと 400 になる問い合わせ。失敗しても「計測なし」にする"""
    return {
        "flow_appstore": _req(["landingPage"], ["sessions"], D28, END, flt=_and(
            LANDING_ARTICLE,
            {"filter": {"fieldName": "eventName", "inListFilter": {"values": CTA_EVENTS}}},
            _sf("customEvent:position", "EXACT", "app_cta_appstore"),
        )),
    }


def gsc_range(today: date) -> dict[str, date]:
    """Search Console は 2〜3 日遅れで確定するので、3 日前までを見る"""
    end = today - timedelta(days=3)
    start = end - timedelta(days=27)
    prev_end = start - timedelta(days=1)
    return {
        "end": end,
        "start": start,
        "start7": end - timedelta(days=6),
        "prev_end": prev_end,
        "prev_start": prev_end - timedelta(days=27),
    }


def gsc_requests(today: date) -> dict[str, dict]:
    r = gsc_range(today)
    s, e = str(r["start"]), str(r["end"])
    article = {"dimensionFilterGroups": [{"filters": [
        {"dimension": "page", "operator": "includingRegex", "expression": r"/(news|guide|howto)/[^/?#]+"}]}]}
    return {
        # Mac の collect.py と同じ（gsc キー）
        "daily": {"startDate": s, "endDate": e, "dimensions": ["date"], "rowLimit": 100},
        "prev": {"startDate": str(r["prev_start"]), "endDate": str(r["prev_end"]), "rowLimit": 1},
        "queries": {"startDate": s, "endDate": e, "dimensions": ["query"], "rowLimit": 10},
        # 記事ごと
        "articles_28": {"startDate": s, "endDate": e, "dimensions": ["page"], "rowLimit": 500, **article},
        "articles_7": {"startDate": str(r["start7"]), "endDate": e, "dimensions": ["page"], "rowLimit": 500, **article},
        # サイト全体
        "pages": {"startDate": s, "endDate": e, "dimensions": ["page"], "rowLimit": 10},
        "brand": {"startDate": s, "endDate": e, "rowLimit": 1, "dimensionFilterGroups": [{"filters": [
            {"dimension": "query", "operator": "includingRegex", "expression": BRAND_RE}]}]},
        "nonbrand": {"startDate": s, "endDate": e, "rowLimit": 1, "dimensionFilterGroups": [{"filters": [
            {"dimension": "query", "operator": "excludingRegex", "expression": BRAND_RE}]}]},
    }


# ---- 組み立て（純粋関数） ------------------------------------------------------

def build_ga4(raw: dict) -> dict:
    """Mac の collect.py の ga4() と同じ形"""
    daily = [
        {"date": d, "activeUsers": _int(a), "newUsers": _int(n), "sessions": _int(s)}
        for d, a, n, s in _rows(raw.get("overview_daily"))
    ]
    daily.sort(key=lambda r: r["date"])
    sources: dict[str, int] = {}
    for src, ch, n in _rows(raw.get("overview_sources")):
        s = src.lower()
        if s in ("ig", "instagram", "l.instagram.com", "instagram.com"):
            name = "Instagram"
        elif s == "google" and ch == "Organic Search":
            name = "Google 検索"
        elif ch == "Organic Search":
            name = "その他の検索"
        else:
            name = CHANNEL_LABEL.get(ch, "その他")
        sources[name] = sources.get(name, 0) + _int(n)
    devices: dict[str, int] = {}
    for cat, os_name, n in _rows(raw.get("overview_devices")):
        if os_name == "iOS":
            name = "iPhone" if cat == "mobile" else "iPad"
        elif os_name == "Android":
            name = "Android"
        elif cat == "desktop":
            name = "PC"
        else:
            name = "その他"
        devices[name] = devices.get(name, 0) + _int(n)
    return {
        "collector": "actions",
        "daily": daily,
        "sources": [{"name": k, "sessions": v} for k, v in sorted(sources.items(), key=lambda x: -x[1])],
        "devices": [{"name": k, "users": v} for k, v in sorted(devices.items(), key=lambda x: -x[1])],
    }


def _gsc_daily(rows: list, start: date) -> list[dict]:
    by_day = {r["keys"][0]: r for r in rows or []}
    out = []
    for i in range(28):
        d = str(start + timedelta(days=i))
        r = by_day.get(d, {})
        out.append({"date": d, "clicks": _int(r.get("clicks")), "impressions": _int(r.get("impressions"))})
    return out


def _queries(rows: list) -> list[dict]:
    return [
        {"query": r["keys"][0], "clicks": _int(r.get("clicks")), "impressions": _int(r.get("impressions")),
         "position": round(float(r.get("position", 0)), 1)}
        for r in rows or []
    ]


def build_gsc(raw: dict, today: date, site: str = GSC_SITE) -> dict:
    """Mac の collect.py の gsc() と同じ形"""
    r = gsc_range(today)
    daily = _gsc_daily(raw.get("daily"), r["start"])
    prev = raw.get("prev") or []
    return {
        "collector": "actions",
        "site": site,
        "daily": daily,
        "queries": _queries(raw.get("queries")),
        "clicks28": sum(d["clicks"] for d in daily),
        "clicksPrev28": _int(prev[0].get("clicks")) if prev else 0,
    }


def _per_article(rows: list[list[str]]) -> dict[str, list[int]]:
    """GA4 の行を記事パスごとに足し合わせる（末尾スラッシュ違い・クエリ違いを1つに）"""
    out: dict[str, list[int]] = {}
    for row in rows:
        p = article_path(row[0])
        if not p:
            continue
        vals = [_int(v) for v in row[1:]]
        cur = out.setdefault(p, [0] * len(vals))
        for i, v in enumerate(vals):
            cur[i] += v
    return out


def _gsc_per_article(rows: list) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for r in rows or []:
        p = article_path(r["keys"][0])
        if not p:
            continue
        cur = out.setdefault(p, {"clicks": 0, "impressions": 0, "_pos": 0.0})
        imp = _int(r.get("impressions"))
        cur["clicks"] += _int(r.get("clicks"))
        cur["impressions"] += imp
        cur["_pos"] += float(r.get("position", 0)) * imp  # 表示回数で重み付けした平均順位
    for v in out.values():
        v["position"] = round(v.pop("_pos") / v["impressions"], 1) if v["impressions"] else None
    return out


def build_articles(ga4: dict | None, gsc: dict | None, today: date, optional: dict | None = None,
                   limit: int = 60) -> dict:
    """記事ごとの閲覧状況。ga4 / gsc のどちらかが取れなかったら、その数字は null"""
    optional = optional or {}
    paths: set[str] = set()
    v7 = _per_article(_rows(ga4.get("views_7"))) if ga4 else {}
    v28 = _per_article(_rows(ga4.get("views_28"))) if ga4 else {}
    o7 = _per_article(_rows(ga4.get("organic_7"))) if ga4 else {}
    o28 = _per_article(_rows(ga4.get("organic_28"))) if ga4 else {}
    flows = {k: _per_article(_rows(ga4.get(f"flow_{k}"))) if ga4 else {} for k in ("land", "spots", "signup", "cta", "trial")}
    appstore_ok = ga4 is not None and optional.get("flow_appstore") is not None
    appstore = _per_article(_rows(optional.get("flow_appstore"))) if appstore_ok else {}
    g7 = _gsc_per_article(gsc.get("articles_7")) if gsc else {}
    g28 = _gsc_per_article(gsc.get("articles_28")) if gsc else {}
    for m in (v7, v28, o7, o28, g7, g28, flows["land"]):
        paths.update(m)

    titles: dict[str, tuple[int, str]] = {}
    for p_raw, title, views in _rows(ga4.get("titles_28")) if ga4 else []:
        p = article_path(p_raw)
        if p and title and title != "(not set)" and _int(views) > titles.get(p, (-1, ""))[0]:
            titles[p] = (_int(views), title)

    def period(v, o, g):
        return lambda p: {
            "views": v.get(p, [0, 0])[0] if ga4 else None,
            "users": v.get(p, [0, 0])[1] if ga4 else None,
            "organic": o.get(p, [0])[0] if ga4 else None,
            "gscClicks": g.get(p, {}).get("clicks", 0) if gsc else None,
            "gscImpressions": g.get(p, {}).get("impressions", 0) if gsc else None,
            "gscPosition": g.get(p, {}).get("position") if gsc else None,
        }

    p7, p28 = period(v7, o7, g7), period(v28, o28, g28)

    def flow(p):
        if not ga4:
            return None
        f = {k: flows[k].get(p, [0])[0] for k in ("spots", "signup", "cta", "trial")}
        f["sessions"] = flows["land"].get(p, [0])[0]
        f["appStore"] = appstore.get(p, [0])[0] if appstore_ok else None
        return f

    items = [
        {
            "path": p,
            "kind": p.split("/")[1],
            "title": _clean_title(titles.get(p, (0, ""))[1]),
            "d7": p7(p),
            "d28": p28(p),
            "flow": flow(p),
        }
        for p in paths
    ]
    items.sort(key=lambda x: (-(x["d28"]["views"] or 0), -(x["d28"]["gscClicks"] or 0), x["path"]))

    def total(key):
        rows = _rows(ga4.get(key)) if ga4 else []
        if not ga4:
            return None
        return {"views": _int(rows[0][0]) if rows else 0, "users": _int(rows[0][1]) if rows else 0}

    def ftotal(k):
        return sum(v[0] for v in flows[k].values()) if ga4 else None

    r = gsc_range(today)
    return {
        "collector": "actions",
        "count": len(items),
        "items": items[:limit],
        "totals": {
            "d7": total("total_7"),
            "d28": total("total_28"),
            "organic7": sum(v[0] for v in o7.values()) if ga4 else None,
            "organic28": sum(v[0] for v in o28.values()) if ga4 else None,
            "gscClicks28": sum(v["clicks"] for v in g28.values()) if gsc else None,
            "gscImpressions28": sum(v["impressions"] for v in g28.values()) if gsc else None,
            "flow": None if not ga4 else {
                "sessions": ftotal("land"), "spots": ftotal("spots"), "signup": ftotal("signup"),
                "cta": ftotal("cta"), "trial": ftotal("trial"),
                "appStore": sum(v[0] for v in appstore.values()) if appstore_ok else None,
            },
        },
        "measured": {"ga4": ga4 is not None, "gsc": gsc is not None, "appStore": appstore_ok},
        "gscRange": {"start": str(r["start"]), "end": str(r["end"]), "start7": str(r["start7"])},
    }


def _clean_title(t: str) -> str:
    # 「題 | Wave Hack」「題 - Wave Hack」の後ろを落とす
    return re.sub(r"\s*[|｜\-–—]\s*Wave ?Hack.*$", "", t or "", flags=re.I).strip()


def build_search(ga4: dict | None, gsc: dict | None, today: date) -> dict:
    """サイト全体の検索流入"""
    out: dict = {"collector": "actions", "organic": None, "gsc": None}
    if ga4:
        by = {_ymd(d): _int(n) for d, n in _rows(ga4.get("organic_daily"))}
        days = [str(today - timedelta(days=i)) for i in range(56, 0, -1)]  # 昨日まで
        series = [{"date": d, "sessions": by.get(d, 0)} for d in days]
        out["organic"] = {
            "daily": series[-28:],
            "sessions28": sum(x["sessions"] for x in series[-28:]),
            "sessionsPrev28": sum(x["sessions"] for x in series[:28]),
        }
    if gsc:
        r = gsc_range(today)
        daily = _gsc_daily(gsc.get("daily"), r["start"])
        clicks = sum(d["clicks"] for d in daily)
        brand = _int((gsc.get("brand") or [{}])[0].get("clicks")) if gsc.get("brand") else 0
        nonbrand = _int((gsc.get("nonbrand") or [{}])[0].get("clicks")) if gsc.get("nonbrand") else 0
        prev = gsc.get("prev") or []
        out["gsc"] = {
            "start": str(r["start"]),
            "end": str(r["end"]),
            "daily": daily,
            "clicks": clicks,
            "impressions": sum(d["impressions"] for d in daily),
            "clicksPrev28": _int(prev[0].get("clicks")) if prev else 0,
            "queries": _queries(gsc.get("queries")),
            "pages": [
                {"path": url_path(r_["keys"][0]), "clicks": _int(r_.get("clicks")),
                 "impressions": _int(r_.get("impressions")), "position": round(float(r_.get("position", 0)), 1)}
                for r_ in gsc.get("pages") or []
            ],
            # 検索語の付かないクリック（匿名化された検索語）は、指名・指名以外のどちらにも入らない
            "brand": {"brand": brand, "nonBrand": nonbrand, "unknown": max(0, clicks - brand - nonbrand)},
        }
    return out


# ---- Google への問い合わせ（実物） ----------------------------------------------

class GoogleError(RuntimeError):
    def __init__(self, status: int, where: str):
        super().__init__(f"{where}: HTTP {status}")
        self.status = status


class RequestFailed(RuntimeError):
    """どの問い合わせ（名前）が、どのステータスで落ちたか。数字・応答の本文は持たない"""

    def __init__(self, failures: list[tuple[str, str]]):
        self.failures = failures
        super().__init__(", ".join(f"{name} {why}" for name, why in failures))


def _why(e: Exception) -> str:
    return f"HTTP {e.status}" if isinstance(e, GoogleError) else type(e).__name__


def _post_json(url: str, token: str, body: dict, timeout: int = 60) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"authorization": f"Bearer {token}", "content-type": "application/json"},
        method="POST",
    )
    where = urllib.parse.urlparse(url).netloc
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return json.loads(res.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        # 応答本文には数字が入り得るので出さない（公開リポジトリのログ）
        raise GoogleError(e.code, where) from None


def make_ga4_run(token: str, post: Callable[[str, str, dict], dict] = _post_json) -> Ga4Run:
    """batchRunReports（1 回 5 件まで）。まとめて落ちたら 1 件ずつ出し直して、落ちた名前を RequestFailed にする"""
    url = f"https://analyticsdata.googleapis.com/v1beta/{GA4_PROPERTY}:batchRunReports"

    def batch(reqs: list[dict]) -> list[dict]:
        reports = post(url, token, {"requests": reqs}).get("reports", [])
        if len(reports) != len(reqs):
            raise RuntimeError("GA4 の応答の数が合いません")
        return reports

    def run(requests: dict[str, dict]) -> dict[str, dict]:
        names = list(requests)
        out: dict[str, dict] = {}
        failures: list[tuple[str, str]] = []
        for i in range(0, len(names), 5):
            chunk = names[i:i + 5]
            try:
                out.update(zip(chunk, batch([requests[n] for n in chunk])))
                continue
            except Exception as e:  # noqa: BLE001
                if len(chunk) == 1:
                    failures.append((chunk[0], _why(e)))
                    continue
            for n in chunk:  # どれが落ちたかを確かめる
                try:
                    out[n] = batch([requests[n]])[0]
                except Exception as e:  # noqa: BLE001
                    failures.append((n, _why(e)))
        if failures:
            raise RequestFailed(failures)
        return out

    return run


def make_gsc_run(token: str, site: str = GSC_SITE, post: Callable[[str, str, dict], dict] = _post_json) -> GscRun:
    url = f"https://searchconsole.googleapis.com/webmasters/v3/sites/{urllib.parse.quote(site, safe='')}/searchAnalytics/query"

    def run(bodies: dict[str, dict]) -> dict[str, list]:
        out: dict[str, list] = {}
        failures: list[tuple[str, str]] = []
        for name, body in bodies.items():
            try:
                out[name] = post(url, token, body).get("rows", [])
            except Exception as e:  # noqa: BLE001
                failures.append((name, _why(e)))
        if failures:
            raise RequestFailed(failures)
        return out

    return run


def _fail(label: str, e: Exception) -> str:
    return f"{label}: {e}" if isinstance(e, RequestFailed) else f"{label}: {_why(e)}"


def collect(ga4_run: Ga4Run, gsc_run: GscRun, today: date, site: str = GSC_SITE) -> tuple[dict, list[str], list[str]]:
    """({キー: data}, 失敗の一覧, お知らせの一覧) を返す。

    - ga4 キー（Mac と同じ）は記事・検索とは別に問い合わせる。記事・検索が落ちても ga4 は送る
    - articles・search は、GA4（記事・検索）と GSC の両方が取れた回だけ作る（前回の値を欠けた値で上書きしない）
    - 失敗・お知らせには、問い合わせの名前とステータスだけを入れる（数字・本文は入れない）
    """
    errors: list[str] = []
    notes: list[str] = []
    overview = content = gsc_raw = None
    optional: dict = {}
    try:
        overview = ga4_run(ga4_overview_requests())
    except Exception as e:  # noqa: BLE001
        errors.append(_fail("ga4（ga4 キー）", e))
    try:
        content = ga4_run(ga4_content_requests())
    except Exception as e:  # noqa: BLE001
        errors.append(_fail("ga4（記事・検索）", e))
    if content is not None:
        for name, req in ga4_optional_requests().items():
            try:
                optional.update(ga4_run({name: req}))
            except Exception as e:  # noqa: BLE001
                optional[name] = None
                failed = e.failures[0][1] if isinstance(e, RequestFailed) and e.failures else _why(e)
                if failed == "HTTP 400":
                    notes.append(f"{name}: 計測なし（GA4 にカスタム定義が無いとみなす: {failed}）")
                else:
                    notes.append(f"{name}: 計測なし（問い合わせの失敗: {failed}）")
    try:
        gsc_raw = gsc_run(gsc_requests(today))
    except Exception as e:  # noqa: BLE001
        errors.append(_fail("gsc", e))

    out: dict[str, dict] = {}
    if overview is not None:
        out["ga4"] = build_ga4(overview)
    if gsc_raw is not None:
        out["gsc"] = build_gsc(gsc_raw, today, site)
    if content is not None and gsc_raw is not None:
        out["articles"] = build_articles(content, gsc_raw, today, optional)
        out["search"] = build_search(content, gsc_raw, today)
    elif content is not None or gsc_raw is not None:
        notes.append("articles・search: GA4 と Search Console の片方が取れなかったので送りません（前回の値のまま）")
    return out, errors, notes
