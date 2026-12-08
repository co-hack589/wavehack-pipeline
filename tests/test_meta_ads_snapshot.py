"""運営ダッシュボードの Meta 広告の集計（src/wavehack_pipeline/meta_ads_snapshot.py）のテスト。
Meta にはつながない。Marketing API の Insights の応答（data・paging.next、数字は文字列）をまねた例を使う。"""
import importlib.util
import io
import json
import os
import sys
import unittest
import urllib.parse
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


cli = _load("meta_ads_snapshot_cli", "scripts/meta_ads_snapshot.py")
meta = cli.meta

TOKEN = "EAAtest-token-not-real"


def insight(day, adset, ad, spend, impressions, clicks=None):
    """Insights の 1 行（level=ad, time_increment=1）。クリックが無い日は inline_link_clicks が付かない"""
    r = {
        "date_start": day,
        "date_stop": day,
        "account_currency": "JPY",
        "campaign_id": "120200000000000001",
        "campaign_name": "Wave Hack DL",
        "adset_id": adset,
        "adset_name": {"120200000000000010": "湘南", "120200000000000020": "千葉"}[adset],
        "ad_id": ad,
        "ad_name": ad,
        "spend": spend,
        "impressions": impressions,
    }
    if clicks is not None:
        r["inline_link_clicks"] = clicks
    return r


PAGE1 = {
    "data": [
        insight("2026-12-08", "120200000000000010", "meta_a_shonan", "1500", "10000", "100"),
        insight("2026-12-08", "120200000000000020", "meta_b_chiba", "500.5", "4000", "20"),
    ],
    "paging": {"cursors": {"before": "MAZDZD", "after": "MQZDZD"},
               "next": "https://graph.facebook.com/v27.0/act_123/insights?after=MQZDZD&access_token=" + TOKEN},
}
PAGE2 = {
    "data": [insight("2026-12-09", "120200000000000010", "meta_a_shonan", "1200", "8000")],
    "paging": {"cursors": {"before": "MgZDZD", "after": "MgZDZD"}},
}


class FakeMeta:
    def __init__(self, pages):
        self.pages = list(pages)
        self.urls = []

    def __call__(self, url):
        self.urls.append(url)
        return self.pages.pop(0)


class MetaAdsSnapshotTest(unittest.TestCase):
    def test_account_path(self):
        self.assertEqual(meta.account_path("act_123"), "act_123")
        self.assertEqual(meta.account_path(" 123 "), "act_123")
        with self.assertRaises(ValueError):
            meta.account_path("act_12a")
        with self.assertRaises(ValueError):
            meta.account_path("")

    def test_date_range(self):
        self.assertIsNone(meta.date_range(date(2026, 12, 7), "2026-12-08"), "開始前は取らない")
        self.assertEqual(meta.date_range(date(2026, 12, 8), "2026-12-08"), ("2026-12-08", "2026-12-08"))
        s, u = meta.date_range(date(2027, 6, 1), "2026-12-08")
        self.assertEqual(u, "2027-06-01")
        self.assertEqual((date.fromisoformat(u) - date.fromisoformat(s)).days, meta.MAX_DAYS - 1, "長くなったら直近 MAX_DAYS 日")

    def test_insights_url(self):
        url = meta.insights_url("123", "2026-12-08", "2026-12-16", TOKEN)
        p = urllib.parse.urlparse(url)
        q = urllib.parse.parse_qs(p.query)
        self.assertEqual(p.netloc, "graph.facebook.com")
        self.assertEqual(p.path, "/v27.0/act_123/insights")
        self.assertEqual(q["level"], ["ad"])
        self.assertEqual(q["time_increment"], ["1"])
        self.assertEqual(json.loads(q["time_range"][0]), {"since": "2026-12-08", "until": "2026-12-16"})
        for f in ("spend", "impressions", "inline_link_clicks", "adset_name", "ad_name", "account_currency"):
            self.assertIn(f, q["fields"][0].split(","))
        self.assertEqual(urllib.parse.urlparse(meta.insights_url("1", "2026-12-08", "2026-12-08", TOKEN, "v26.0")).path,
                         "/v26.0/act_1/insights")

    def test_collect_follows_paging_and_normalizes(self):
        fake = FakeMeta([PAGE1, PAGE2])
        data = meta.collect(fake, "act_123", TOKEN, date(2026, 12, 16))
        self.assertEqual(len(fake.urls), 2, "paging.next をたどる")
        self.assertEqual(fake.urls[1], PAGE1["paging"]["next"])
        self.assertEqual(data["collector"], "actions")
        self.assertEqual(data["currency"], "JPY")
        self.assertEqual((data["since"], data["until"]), ("2026-12-08", "2026-12-16"))
        self.assertEqual(len(data["rows"]), 3)
        first = data["rows"][0]
        self.assertEqual(first, {
            "date": "2026-12-08", "campaignId": "120200000000000001", "campaignName": "Wave Hack DL",
            "adsetId": "120200000000000010", "adsetName": "湘南", "adId": "meta_a_shonan", "adName": "meta_a_shonan",
            "spend": 1500, "impressions": 10000, "linkClicks": 100, "landingPageViews": 0,
        })
        self.assertEqual(data["rows"][1]["spend"], 500.5, "小数の消化額はそのまま")
        self.assertEqual(data["rows"][2]["linkClicks"], 0, "inline_link_clicks が無い行は 0")
        self.assertEqual(meta.describe(data), "2 日分・広告 2 件・3 行")

    def test_landing_page_views_from_actions(self):
        raw = [{"date_start": "2026-12-08", "ad_id": "a", "adset_id": "s", "spend": "10",
                "actions": [{"action_type": "link_click", "value": "9"},
                            {"action_type": "landing_page_view", "value": "4"}]}]
        self.assertEqual(meta.build_snapshot(raw, "2026-12-08", "2026-12-08")["rows"][0]["landingPageViews"], 4)
        self.assertEqual(meta._landing_page_views(None), 0)

    def test_collect_before_start(self):
        fake = FakeMeta([])
        self.assertIsNone(meta.collect(fake, "123", TOKEN, date(2026, 12, 5)))
        self.assertEqual(fake.urls, [], "開始前は問い合わせない")

    def test_build_snapshot_skips_bad_rows(self):
        data = meta.build_snapshot([{"date_start": "2026-12-08"}, {"ad_id": "x", "adset_id": "y"},
                                    {"date_start": "2026-12-08", "ad_id": "a", "adset_id": "s", "spend": "abc", "impressions": "-3"}],
                                   "2026-12-08", "2026-12-08")
        self.assertEqual(len(data["rows"]), 1)
        self.assertEqual((data["rows"][0]["spend"], data["rows"][0]["impressions"]), (0, 0))
        self.assertIsNone(data["currency"])

    def test_fetch_rows_page_limit(self):
        loop = {"data": [], "paging": {"next": "https://graph.facebook.com/next"}}
        with self.assertRaises(RuntimeError):
            meta.fetch_rows(lambda _u: loop, "https://graph.facebook.com/first", max_pages=3)

    def test_meta_error_has_no_body(self):
        e = meta.MetaError(400, 190, 463, "OAuthException")
        self.assertEqual(str(e), "Meta: HTTP 400 code 190 subcode 463 OAuthException")

    # ---- scripts/meta_ads_snapshot.py ----

    def run_cli(self, env, argv=None, get=None):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out), redirect_stderr(err):
            if get is not None:
                with mock.patch.object(meta, "http_get", get):
                    code = cli.main(argv or [])
            else:
                code = cli.main(argv or [])
        return code, out.getvalue(), err.getvalue()

    def test_cli_not_configured(self):
        for env in ({}, {"META_ADS_ACCESS_TOKEN": TOKEN}, {"META_AD_ACCOUNT_ID": "123"}):
            code, out, err = self.run_cli(env, ["--post"])
            self.assertEqual(code, 0, "未設定は成功で終わる")
            self.assertIn("未設定", out)
            self.assertEqual(err, "")

    def test_cli_posts_without_logging_numbers_or_token(self):
        sent = []
        env = {"META_ADS_ACCESS_TOKEN": TOKEN, "META_AD_ACCOUNT_ID": "123", "META_ADS_SINCE": "2026-12-08",
               "WAVEHACK_API_URL": "https://api.test", "WAVEHACK_CRON_SECRET": "s"}
        with mock.patch.object(cli, "post_snapshot", lambda api, secret, data: sent.append(data)), \
                mock.patch.object(cli, "datetime") as dt:
            dt.now.return_value.date.return_value = date(2026, 12, 16)
            code, out, err = self.run_cli(env, ["--post"], get=FakeMeta([PAGE1, PAGE2]))
        self.assertEqual(code, 0, err)
        self.assertEqual(len(sent), 1)
        self.assertEqual(len(sent[0]["rows"]), 3)
        logs = out + err
        self.assertNotIn(TOKEN, logs)
        for number in ("1500", "10000", "500.5"):
            self.assertNotIn(number, logs, "数字はログに出さない")

    def test_cli_meta_error_is_short(self):
        def fail(_url):
            raise meta.MetaError(400, 190, None, "OAuthException")

        env = {"META_ADS_ACCESS_TOKEN": TOKEN, "META_AD_ACCOUNT_ID": "123", "META_ADS_SINCE": "2020-01-01"}
        code, out, err = self.run_cli(env, [], get=fail)
        self.assertEqual(code, 1)
        self.assertIn("code 190", err)
        self.assertNotIn(TOKEN, out + err)

    def test_cli_unexpected_error_hides_message(self):
        def fail(url):
            raise RuntimeError("boom " + url)  # URL にはトークンが入る

        env = {"META_ADS_ACCESS_TOKEN": TOKEN, "META_AD_ACCOUNT_ID": "123", "META_ADS_SINCE": "2020-01-01"}
        code, out, err = self.run_cli(env, [], get=fail)
        self.assertEqual(code, 1)
        self.assertNotIn(TOKEN, out + err)
        self.assertIn("RuntimeError", err)

    # ---- Instagram のフォロー数 ----

    @staticmethod
    def follows_body(n):
        return {"data": [{"name": "follows_and_unfollows", "period": "day", "id": "1/insights/follows_and_unfollows/day",
                          "total_value": {"breakdowns": [{"dimension_keys": ["follow_type"], "results": [
                              {"dimension_values": ["FOLLOWER"], "value": n},
                              {"dimension_values": ["NON_FOLLOWER"], "value": 2}]}]}}]}

    def test_jst_day_bounds(self):
        s, u = meta.jst_day_bounds(date(2026, 12, 7))
        self.assertEqual(s, 1796569200)  # 2026-12-06T15:00:00Z
        self.assertEqual(u - s, 86400)

    def test_collect_instagram_follows(self):
        calls = []

        def get(url):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            calls.append(q)
            day = date(1970, 1, 1) + __import__("datetime").timedelta(seconds=int(q["since"][0]) + 9 * 3600)
            return self.follows_body(day.day)

        ig = meta.collect_instagram_follows(get, "17841400000000000", TOKEN, date(2026, 12, 8))
        self.assertEqual(ig["source"], "follows_and_unfollows")
        self.assertEqual(len(ig["follows"]), meta.IG_DAYS)
        self.assertEqual(ig["follows"]["2026-12-07"], 7, "前日")
        self.assertEqual(ig["follows"]["2026-11-30"], 30, "前週の同じ曜日")
        self.assertEqual(calls[0]["metric"], ["follows_and_unfollows"])
        self.assertEqual(calls[0]["breakdown"], ["follow_type"])
        self.assertEqual(calls[0]["metric_type"], ["total_value"])

    def test_followers_day(self):
        # 2026-12-09 08:03 JST（= 12-08 23:03Z）に取った値は 12/8 の終わりの時点
        self.assertEqual(meta.followers_day(1796771000 - 0), "2026-12-08")
        self.assertEqual(meta.followers_day(meta.jst_day_bounds(date(2026, 12, 9))[0] + 9 * 3600 - 1), "2026-12-08")
        self.assertEqual(meta.followers_day(meta.jst_day_bounds(date(2026, 12, 9))[0] + 9 * 3600), "2026-12-09")

    def test_collect_instagram_followers(self):
        urls = []

        def get(url):
            urls.append(url)
            return {"followers_count": 2944}

        self.assertEqual(meta.collect_instagram_followers(get, "17841400000000000", TOKEN), 2944)
        self.assertIn("fields=followers_count", urls[0])
        self.assertTrue(urls[0].startswith("https://graph.facebook.com/v26.0/17841400000000000?"))
        self.assertIsNone(meta.collect_instagram_followers(lambda u: {}, "1", TOKEN))
        self.assertIsNone(meta.collect_instagram_followers(lambda u: (_ for _ in ()).throw(RuntimeError(u)), "1", TOKEN))
        self.assertIsNone(meta.collect_instagram_followers(get, "abc", TOKEN))

    def test_parse_follows_total(self):
        self.assertEqual(meta.parse_follows_total(self.follows_body("23")), 23)
        self.assertEqual(meta.parse_follows_total({"data": [{"name": "follows_and_unfollows", "total_value": {"value": 0}}]}), 0)
        self.assertIsNone(meta.parse_follows_total({"data": []}))

    def test_collect_instagram_falls_back_to_follower_count(self):
        def get(url):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            if q["metric"] == ["follows_and_unfollows"]:
                raise meta.MetaError(400, 100, None, "OAuthException")
            return {"data": [{"name": "follower_count", "period": "day", "values": [
                {"value": 23, "end_time": "2026-12-07T08:00:00+0000"},
                {"value": 5, "end_time": "2026-12-08T08:00:00+0000"}]}]}

        ig = meta.collect_instagram_follows(get, "1", TOKEN, date(2026, 12, 8))
        self.assertEqual(ig, {"follows": {"2026-12-06": 23, "2026-12-07": 5}, "source": "follower_count"})

    def test_collect_instagram_never_raises(self):
        def fail(url):
            raise RuntimeError("boom " + url)

        ig = meta.collect_instagram_follows(fail, "1", TOKEN, date(2026, 12, 8))
        self.assertEqual(ig["follows"], {})
        self.assertNotIn(TOKEN, ig["error"])
        self.assertIn("取れませんでした", meta.describe_instagram(ig))

    def test_cli_adds_instagram_without_logging_numbers(self):
        sent = []
        env = {"META_ADS_ACCESS_TOKEN": TOKEN, "META_AD_ACCOUNT_ID": "123", "META_ADS_SINCE": "2026-12-08",
               "WAVEHACK_API_URL": "https://api.test", "WAVEHACK_CRON_SECRET": "s",
               "IG_USER_ID": "17841400000000000", "IG_ACCESS_TOKEN": "IGtoken-not-real"}
        pages = [PAGE1, PAGE2]

        def get(url):
            if "17841400000000000/insights" in url:
                return self.follows_body(4321)
            if "/17841400000000000?" in url:
                return {"followers_count": 2944, "id": "17841400000000000"}
            return pages.pop(0)

        with mock.patch.object(cli, "post_snapshot", lambda api, secret, data: sent.append(data)), \
                mock.patch.object(cli, "datetime") as dt:
            dt.now.return_value.date.return_value = date(2026, 12, 16)
            code, out, err = self.run_cli(env, ["--post"], get=get)
        self.assertEqual(code, 0, err)
        self.assertEqual(sent[0]["instagram"]["follows"]["2026-12-15"], 4321)
        self.assertEqual(list(sent[0]["instagram"]["followers"].values()), [2944])
        self.assertNotIn("2944", out + err)
        self.assertIn("Instagram: フォロー 8 日分", out)
        self.assertNotIn("4321", out + err)
        self.assertNotIn("IGtoken-not-real", out + err)

    def test_cli_instagram_failure_still_posts_ads(self):
        sent = []
        env = {"META_ADS_ACCESS_TOKEN": TOKEN, "META_AD_ACCOUNT_ID": "123", "META_ADS_SINCE": "2026-12-08",
               "WAVEHACK_API_URL": "https://api.test", "WAVEHACK_CRON_SECRET": "s",
               "IG_USER_ID": "1", "IG_ACCESS_TOKEN": "IGtoken-not-real"}
        pages = [PAGE1, PAGE2]

        def get(url):
            if "/v26.0/1/insights" in url or "/v26.0/1?" in url:
                raise meta.MetaError(400, 10, None, "OAuthException")
            return pages.pop(0)

        with mock.patch.object(cli, "post_snapshot", lambda api, secret, data: sent.append(data)), \
                mock.patch.object(cli, "datetime") as dt:
            dt.now.return_value.date.return_value = date(2026, 12, 16)
            code, out, err = self.run_cli(env, ["--post"], get=get)
        self.assertEqual(code, 0, err)
        self.assertNotIn("instagram", sent[0])
        self.assertEqual(len(sent[0]["rows"]), 3)
        self.assertIn("code 10", out)


if __name__ == "__main__":
    unittest.main()
