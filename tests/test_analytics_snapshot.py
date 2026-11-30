"""運営ダッシュボードの GA4・Search Console 集計（src/wavehack_pipeline/analytics_snapshot.py）のテスト。
Google にはつながない。GA4 Data API / Search Console API の応答の形をまねた例を使う。"""
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).parents[1]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


snap = _load("analytics_snapshot", "src/wavehack_pipeline/analytics_snapshot.py")
cli = _load("analytics_snapshot_cli", "scripts/analytics_snapshot.py")

TODAY = date(2026, 11, 30)


def report(*rows):
    """GA4 runReport の応答。rows は (次元のタプル, 指標のタプル)"""
    return {
        "rows": [
            {"dimensionValues": [{"value": d} for d in dims], "metricValues": [{"value": str(m)} for m in mets]}
            for dims, mets in rows
        ],
        "rowCount": len(rows),
    }


GA4 = {
    "overview_daily": report((("20261129",), (40, 10, 50)), (("20261130",), (12, 3, 14))),
    "overview_sources": report(
        (("ig", "Organic Social"), (30,)), (("google", "Organic Search"), (20,)),
        (("bing", "Organic Search"), (2,)), (("(direct)", "Direct"), (9,)),
    ),
    "overview_devices": report((("mobile", "iOS"), (25,)), (("desktop", "Macintosh"), (5,)), (("tablet", "iOS"), (1,))),
    # /news/a は末尾スラッシュ違いの2行 → 1つにまとめる。/news/（一覧）と /spots/x は記事でないので落とす
    "views_7": report((("/news/a",), (10, 8)), (("/news/a/",), (2, 2)), (("/guide/b",), (5, 4)), (("/news/",), (99, 50))),
    "views_28": report((("/news/a",), (40, 30)), (("/guide/b",), (60, 45)), (("/news/c",), (1, 1)), (("/spots/x/",), (9, 9))),
    "titles_28": report(
        (("/news/a", "週末の波 | Wave Hack"), (39,)), (("/news/a", "(not set)"), (1,)),
        (("/guide/b", "サーフィンの始め方 - Wave Hack"), (60,)),
    ),
    "total_7": report(((), (17, 13))),
    "total_28": report(((), (101, 70))),
    "organic_7": report((("/guide/b",), (3,))),
    "organic_28": report((("/guide/b",), (20,)), (("/news/a",), (4,))),
    "flow_land": report((("/guide/b",), (30,)), (("/news/a",), (12,))),
    "flow_spots": report((("/guide/b",), (9,)), (("/news/a",), (5,))),
    "flow_signup": report((("/guide/b",), (2,))),
    "flow_cta": report((("/guide/b",), (4,)), (("/news/a",), (1,))),
    "flow_trial": report(),
    "organic_daily": report((("20261129",), (3,)), (("20261110",), (5,)), (("20261020",), (7,))),
}


def gsc_row(key, clicks, imp, pos):
    return {"keys": [key] if key is not None else [], "clicks": clicks, "impressions": imp, "ctr": 0.1, "position": pos}


GSC = {
    "daily": [gsc_row("2026-11-27", 3, 100, 8.0), gsc_row("2026-10-31", 1, 10, 20.0)],
    "prev": [{"clicks": 2, "impressions": 50, "ctr": 0.04, "position": 12.3}],
    "queries": [gsc_row("wave hack", 2, 10, 1.2), gsc_row("サーフィン 始め方", 1, 80, 9.87)],
    "articles_28": [
        gsc_row("https://wavehack.surf/guide/b/", 2, 90, 9.0),
        gsc_row("https://wavehack.surf/guide/b", 0, 10, 19.0),
        gsc_row("https://wavehack.surf/news/d/", 0, 5, 30.0),
    ],
    "articles_7": [gsc_row("https://wavehack.surf/guide/b/", 1, 20, 8.0)],
    "pages": [gsc_row("https://wavehack.surf/", 2, 30, 3.0), gsc_row("https://wavehack.surf/guide/b/", 2, 90, 9.0)],
    "brand": [{"clicks": 2, "impressions": 10, "ctr": 0.2, "position": 1.2}],
    "nonbrand": [{"clicks": 1, "impressions": 100, "ctr": 0.01, "position": 9.0}],
}


def ga4_run(requests):
    missing = set(requests) - set(GA4)
    if missing:
        raise AssertionError(f"例の無い問い合わせ: {missing}")
    return {n: GA4[n] for n in requests}


def gsc_run(bodies):
    assert set(bodies) == set(GSC), set(bodies) ^ set(GSC)
    return {n: GSC[n] for n in bodies}


class ArticlePathTest(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(snap.article_path("/news/a/"), "/news/a")
        self.assertEqual(snap.article_path("/guide/b?utm_source=x"), "/guide/b")
        self.assertEqual(snap.article_path("https://wavehack.surf/guide/b/"), "/guide/b")
        for p in ("/news/", "/news", "/guide", "/spots/x/", "/admin", "/news/a/b", ""):
            self.assertIsNone(snap.article_path(p), p)


class RequestsTest(unittest.TestCase):
    def test_ga4_requests_exclude_admin_and_use_article_filter(self):
        reqs = snap.ga4_requests()
        self.assertEqual(set(reqs), set(GA4))
        self.assertIn("/admin", json.dumps(reqs["organic_daily"]))
        self.assertIn("notExpression", json.dumps(reqs["organic_daily"]))
        self.assertIn(snap.ARTICLE_RE, json.dumps(reqs["flow_spots"]))
        self.assertIn("/spots/", json.dumps(reqs["flow_spots"]))
        for name in ("views_7", "views_28", "titles_28", "total_7", "total_28", "flow_land"):
            self.assertIn('"/admin"', json.dumps(reqs[name]), name)
            self.assertIn("notExpression", json.dumps(reqs[name]), name)

    def test_ga4_periods_end_yesterday_and_overview_is_separate(self):
        content = snap.ga4_content_requests()
        overview = snap.ga4_overview_requests()
        self.assertEqual(set(overview), {"overview_daily", "overview_sources", "overview_devices"})
        self.assertFalse(set(overview) & set(content))
        for name, r in {**content, **snap.ga4_optional_requests()}.items():
            self.assertEqual(r["dateRanges"][0]["endDate"], "yesterday", name)
        self.assertEqual(content["views_7"]["dateRanges"][0]["startDate"], "7daysAgo")
        self.assertEqual(content["views_28"]["dateRanges"][0]["startDate"], "28daysAgo")
        self.assertEqual(content["organic_daily"]["dateRanges"][0]["startDate"], "56daysAgo")
        for r in overview.values():  # ga4 キーは Mac と同じ（今日まで）
            self.assertEqual(r["dateRanges"][0]["endDate"], "today")

    def test_gsc_dates_end_three_days_ago(self):
        reqs = snap.gsc_requests(TODAY)
        self.assertEqual(reqs["daily"]["endDate"], "2026-11-27")
        self.assertEqual(reqs["daily"]["startDate"], "2026-10-31")
        self.assertEqual(reqs["articles_7"]["startDate"], "2026-11-21")
        self.assertEqual(reqs["prev"]["endDate"], "2026-10-30")
        self.assertEqual(reqs["brand"]["dimensionFilterGroups"][0]["filters"][0]["operator"], "includingRegex")
        self.assertEqual(reqs["nonbrand"]["dimensionFilterGroups"][0]["filters"][0]["operator"], "excludingRegex")

    def test_brand_regex(self):
        import re
        rx = re.compile(snap.BRAND_RE)
        for q in ("wave hack", "wavehack", "wavehack 波予報", "ウェーブハック", "ウェイブハック", "ウェーブ ハック"):
            self.assertTrue(rx.search(q), q)
        for q in ("サーフィン 始め方", "波予報 千葉", "wave"):
            self.assertFalse(rx.search(q), q)


class BuildTest(unittest.TestCase):
    def setUp(self):
        self.out, self.errors, self.notes = snap.collect(ga4_run, gsc_run, TODAY)

    def test_keys(self):
        self.assertEqual(self.errors, [])
        self.assertEqual(set(self.out), {"ga4", "gsc", "articles", "search"})

    def test_ga4_same_shape_as_mac(self):
        g = self.out["ga4"]
        self.assertEqual(g["daily"][0], {"date": "20261129", "activeUsers": 40, "newUsers": 10, "sessions": 50})
        self.assertEqual(g["sources"][0], {"name": "Instagram", "sessions": 30})
        self.assertIn({"name": "その他の検索", "sessions": 2}, g["sources"])
        self.assertEqual(g["devices"], [{"name": "iPhone", "users": 25}, {"name": "PC", "users": 5}, {"name": "iPad", "users": 1}])

    def test_gsc_same_shape_as_mac(self):
        g = self.out["gsc"]
        self.assertEqual(len(g["daily"]), 28)
        self.assertEqual(g["daily"][0], {"date": "2026-10-31", "clicks": 1, "impressions": 10})
        self.assertEqual(g["clicks28"], 4)
        self.assertEqual(g["clicksPrev28"], 2)
        self.assertEqual(g["queries"][1]["position"], 9.9)
        self.assertEqual(g["site"], "https://wavehack.surf/")

    def test_articles(self):
        a = self.out["articles"]
        by = {x["path"]: x for x in a["items"]}
        self.assertEqual(set(by), {"/news/a", "/guide/b", "/news/c", "/news/d"})
        self.assertEqual(a["items"][0]["path"], "/guide/b")  # 28日の表示回数が多い順
        b = by["/guide/b"]
        self.assertEqual(b["title"], "サーフィンの始め方")
        self.assertEqual(b["kind"], "guide")
        self.assertEqual(b["d28"]["views"], 60)
        self.assertEqual(b["d28"]["organic"], 20)
        self.assertEqual(b["d28"]["gscClicks"], 2)
        self.assertEqual(b["d28"]["gscImpressions"], 100)
        self.assertEqual(b["d28"]["gscPosition"], 10.0)  # 表示回数で重み付け (9*90+19*10)/100
        self.assertEqual(b["d7"]["gscClicks"], 1)
        self.assertEqual(b["flow"], {"spots": 9, "signup": 2, "cta": 4, "trial": 0, "sessions": 30, "appStore": None})
        n = by["/news/a"]
        self.assertEqual(n["title"], "週末の波")
        self.assertEqual(n["d7"]["views"], 12)  # 末尾スラッシュ違いを足す
        self.assertEqual(n["d7"]["users"], 10)
        self.assertEqual(n["d7"]["gscClicks"], 0)
        self.assertIsNone(n["d7"]["gscPosition"])
        self.assertEqual(by["/news/d"]["d28"]["views"], 0)  # GSC にだけある記事
        self.assertEqual(a["totals"]["d28"], {"views": 101, "users": 70})
        self.assertEqual(a["totals"]["flow"]["sessions"], 42)
        self.assertEqual(a["totals"]["flow"]["spots"], 14)
        self.assertIsNone(a["totals"]["flow"]["appStore"])
        self.assertEqual(a["measured"], {"ga4": True, "gsc": True, "appStore": False})

    def test_appstore_when_custom_dimension_exists(self):
        def run(requests):
            if "flow_appstore" in requests:
                return {"flow_appstore": report((("/guide/b/",), (3,)))}
            return ga4_run(requests)
        out, _, _ = snap.collect(run, gsc_run, TODAY)
        b = next(x for x in out["articles"]["items"] if x["path"] == "/guide/b")
        self.assertEqual(b["flow"]["appStore"], 3)
        self.assertTrue(out["articles"]["measured"]["appStore"])

    def test_search(self):
        s = self.out["search"]
        o = s["organic"]
        self.assertEqual(len(o["daily"]), 28)
        self.assertEqual(o["daily"][-1], {"date": "2026-11-29", "sessions": 3})
        self.assertEqual(o["sessions28"], 3 + 5)
        self.assertEqual(o["sessionsPrev28"], 7)
        g = s["gsc"]
        self.assertEqual(g["clicks"], 4)
        self.assertEqual(g["brand"], {"brand": 2, "nonBrand": 1, "unknown": 1})
        self.assertEqual(g["pages"][0]["path"], "/")
        self.assertEqual(g["pages"][1]["path"], "/guide/b")

    def test_gsc_down_sends_ga4_but_not_articles_search(self):
        def bad(_):
            raise snap.RequestFailed([("daily", "HTTP 403")])
        out, errors, notes = snap.collect(ga4_run, bad, TODAY)
        self.assertEqual(set(out), {"ga4"})  # 前回の articles・search を欠けた値で上書きしない
        self.assertEqual(errors, ["gsc: daily HTTP 403"])
        self.assertTrue(any(n.startswith("articles・search:") for n in notes))

    def test_ga4_content_400_still_sends_ga4_and_gsc(self):
        def run(requests):
            if "views_7" in requests:
                raise snap.RequestFailed([("views_7", "HTTP 400")])
            return ga4_run(requests)
        out, errors, _ = snap.collect(run, gsc_run, TODAY)
        self.assertEqual(set(out), {"ga4", "gsc"})
        self.assertEqual(errors, ["ga4（記事・検索）: views_7 HTTP 400"])

    def test_ga4_overview_down_still_sends_articles(self):
        def run(requests):
            if "overview_daily" in requests:
                raise snap.GoogleError(500, "analyticsdata.googleapis.com")
            return ga4_run(requests)
        out, errors, _ = snap.collect(run, gsc_run, TODAY)
        self.assertEqual(set(out), {"gsc", "articles", "search"})
        self.assertEqual(errors, ["ga4（ga4 キー）: HTTP 500"])

    def test_appstore_notes_tell_missing_definition_from_failure(self):
        for status, word in (("HTTP 400", "カスタム定義が無い"), ("HTTP 503", "問い合わせの失敗")):
            def run(requests, status=status):
                if "flow_appstore" in requests:
                    raise snap.RequestFailed([("flow_appstore", status)])
                return ga4_run(requests)
            out, errors, notes = snap.collect(run, gsc_run, TODAY)
            self.assertEqual(errors, [])
            self.assertIn("articles", out)
            self.assertEqual(len(notes), 1)
            self.assertIn(word, notes[0])
            self.assertIn(status, notes[0])

    def test_both_down_sends_nothing(self):
        def bad(_):
            raise snap.GoogleError(401, "x")
        out, errors, _ = snap.collect(bad, bad, TODAY)
        self.assertEqual(out, {})
        self.assertEqual(len(errors), 3)  # ga4 キー・記事検索・gsc


class TransportTest(unittest.TestCase):
    def test_ga4_batch_failure_names_the_request(self):
        reqs = snap.ga4_content_requests()
        bad_body = reqs["views_28"]
        calls = []

        def post(url, token, body):
            calls.append(len(body["requests"]))
            if bad_body in body["requests"]:
                raise snap.GoogleError(400, "analyticsdata.googleapis.com")
            return {"reports": [report() for _ in body["requests"]]}
        with self.assertRaises(snap.RequestFailed) as cm:
            snap.make_ga4_run("t", post=post)(reqs)
        self.assertEqual(cm.exception.failures, [("views_28", "HTTP 400")])
        self.assertEqual(str(cm.exception), "views_28 HTTP 400")
        self.assertEqual(calls[0], 5)
        self.assertIn(1, calls)  # 落ちた batch は 1 件ずつ出し直す

    def test_gsc_failure_names_the_request(self):
        def post(url, token, body):
            if body.get("dimensions") == ["page"]:
                raise snap.GoogleError(403, "searchconsole.googleapis.com")
            return {"rows": []}
        with self.assertRaises(snap.RequestFailed) as cm:
            snap.make_gsc_run("t", post=post)(snap.gsc_requests(TODAY))
        self.assertEqual(sorted(n for n, _ in cm.exception.failures), ["articles_28", "articles_7", "pages"])

    def test_ga4_batches_by_five(self):
        calls = []

        def post(url, token, body):
            calls.append((url, len(body["requests"])))
            return {"reports": [report() for _ in body["requests"]]}
        run = snap.make_ga4_run("t", post=post)
        out = run(snap.ga4_requests())
        self.assertEqual(set(out), set(GA4))
        self.assertEqual([n for _, n in calls], [5, 5, 5, 1])
        self.assertTrue(calls[0][0].endswith("properties/544235918:batchRunReports"))

    def test_gsc_url_prefix_site(self):
        urls = []

        def post(url, token, body):
            urls.append(url)
            return {"rows": [gsc_row("x", 1, 1, 1)]}
        out = snap.make_gsc_run("t", post=post)({"daily": {}})
        self.assertIn("https%3A%2F%2Fwavehack.surf%2F", urls[0])
        self.assertEqual(len(out["daily"]), 1)


class CliTest(unittest.TestCase):
    def test_posts_every_key_without_printing_numbers(self):
        sent = []
        env = {"GOOGLE_ACCESS_TOKEN": "tok", "WAVEHACK_API_URL": "https://api.example", "WAVEHACK_CRON_SECRET": "s"}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(cli.snap, "make_ga4_run", lambda token: ga4_run), \
                mock.patch.object(cli.snap, "make_gsc_run", lambda token, site: gsc_run), \
                mock.patch.object(cli, "post_snapshot", lambda api, secret, key, data: sent.append(key)):
            buf, err = io.StringIO(), io.StringIO()
            with redirect_stdout(buf), redirect_stderr(err):
                rc = cli.main(["--post"])
        self.assertEqual(rc, 0)
        self.assertEqual(sorted(sent), ["articles", "ga4", "gsc", "search"])
        log = buf.getvalue()
        self.assertIn("記事 4 件", log)
        self.assertNotIn("60", log)  # 表示回数などの数字は出さない

    def test_dry_run_failure_logs_only_names_and_status(self):
        def run(requests):
            if "overview_daily" in requests:
                raise cli.snap.RequestFailed([("overview_daily", "HTTP 400")])  # CLI が読み込んだ方のクラス
            return ga4_run(requests)
        with mock.patch.dict(os.environ, {"GOOGLE_ACCESS_TOKEN": "tok"}), \
                mock.patch.object(cli.snap, "make_ga4_run", lambda token: run), \
                mock.patch.object(cli.snap, "make_gsc_run", lambda token, site: gsc_run):
            buf, err = io.StringIO(), io.StringIO()
            with redirect_stdout(buf), redirect_stderr(err):
                rc = cli.main([])
        self.assertEqual(rc, 1)
        self.assertEqual(err.getvalue().strip(), "取得できませんでした: ga4（ga4 キー）: overview_daily HTTP 400")
        self.assertIn("articles: 集計しました（記事 4 件）", buf.getvalue())
        self.assertNotIn("ga4: 集計しました", buf.getvalue())

    def test_out_file_and_missing_token(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict(os.environ, {"GOOGLE_ACCESS_TOKEN": "tok"}), \
                mock.patch.object(cli.snap, "make_ga4_run", lambda token: ga4_run), \
                mock.patch.object(cli.snap, "make_gsc_run", lambda token, site: gsc_run):
            with redirect_stdout(io.StringIO()):
                rc = cli.main(["--out", f"{d}/a.json"])
            self.assertEqual(rc, 0)
            self.assertEqual(set(json.loads(Path(d, "a.json").read_text())), {"ga4", "gsc", "articles", "search"})
        with mock.patch.dict(os.environ, {"GOOGLE_ACCESS_TOKEN": ""}), redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main([]), 1)


if __name__ == "__main__":
    unittest.main()
