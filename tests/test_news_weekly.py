"""ニュース「今週の波の振り返り」（src/wavehack_pipeline/news_weekly.py・scripts/news_weekly_recap.py）のテスト。
R2・API にはつながない（ローカルのフォルダを R2 の代わりにする）。"""
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).parents[1]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


nw = _load("news_weekly", "src/wavehack_pipeline/news_weekly.py")
cli = _load("news_weekly_recap", "scripts/news_weekly_recap.py")

START = date(2026, 11, 23)


def summary(score, *, hours=0.0, time="08:00", wave=1.06, period=8.31, wind=5.66, label="オフショア"):
    return {"best_score": score, "best_time": time, "good_hours": hours, "lead_days": 0,
            "at_best": {"htsgw_m": wave, "perpw_s": period, "wind_ms": wind, "wind_label": label,
                        "swell_dir_label": "北"}}


def day_doc(d, points, final=True):
    return {"schema_version": 1, "date": d.isoformat(), "final": final,
            "runs": [{"run_base_utc": f"{d.isoformat()}T00:00:00+00:00", "scoring_version": 0.7}],
            "points": points}


def week_docs(final_last=True):
    """3地点×7日。月曜の鳥取（小沢見）が週の最高 88 点、水曜は宮崎・和歌山が 55 点以上"""
    docs = {}
    for i in range(7):
        d = START + timedelta(days=i)
        pts = {
            "nami-a": {"point_name": "小沢見", "area": "鳥取", "summary": summary(88 if i == 0 else 40, hours=3 if i == 0 else 0)},
            "kisakihama": {"point_name": "木崎浜", "area": "宮崎", "summary": summary(60 if i in (2, 5) else 30, hours=2 if i in (2, 5) else 0, time="10:00")},
            "nami-c": {"point_name": "磯ノ浦", "area": "和歌山", "summary": summary(56 if i == 2 else 50, hours=1 if i == 2 else 0, time="07:00")},
        }
        docs[d] = day_doc(d, pts, final=(i < 6 or final_last))
    return docs


def getter(docs, index=True):
    def get(key):
        if key == nw.INDEX_KEY:
            return {"dates": {d.isoformat(): {"final": doc["final"]} for d, doc in docs.items()}} if index else None
        for d, doc in docs.items():
            if key == nw.day_key(d):
                return doc
        return None
    return get


class WeekBoundsTest(unittest.TestCase):
    def test_monday_only(self):
        self.assertEqual(nw.week_bounds(START), (START, date(2026, 11, 29)))
        with self.assertRaises(ValueError):
            nw.week_bounds(date(2026, 11, 22))

    def test_last_full_week(self):
        # 月曜の朝に実行すると前の週。日曜でも前の週（その日はまだ終わっていない）
        self.assertEqual(nw.last_full_week(date(2026, 11, 30)), START)
        self.assertEqual(nw.last_full_week(date(2026, 11, 29)), date(2026, 11, 16))


class LoadWeekTest(unittest.TestCase):
    def test_missing_day_stops(self):
        docs = week_docs()
        del docs[START + timedelta(days=5)]
        with self.assertRaises(nw.MissingData):
            nw.load_week(getter(docs), START)
        week = nw.load_week(getter(docs), START, allow_partial=True)
        self.assertEqual(week["missing"], ["2026-11-28"])

    def test_unfinished_day_stops(self):
        docs = week_docs(final_last=False)
        with self.assertRaises(nw.MissingData):
            nw.load_week(getter(docs), START)
        self.assertEqual(nw.load_week(getter(docs), START, allow_partial=True)["partial"], ["2026-11-29"])


class AggregateAndArticleTest(unittest.TestCase):
    def setUp(self):
        self.recap = nw.aggregate(nw.load_week(getter(week_docs()), START))
        self.article = nw.build_article(self.recap, published_at="2026-11-30T07:00:00+09:00")

    def test_daily_counts(self):
        nd = {d["date"]: d for d in self.recap["national_daily"]}
        self.assertEqual(nd["2026-11-25"]["points_good"], 2)
        self.assertEqual(nd["2026-11-23"]["points_good"], 1)
        self.assertEqual(nd["2026-11-23"]["top"]["point_name"], "小沢見")
        self.assertEqual(self.recap["total_points"], 3)

    def test_alias_to_spot_page(self):
        row = next(r for r in self.recap["points"] if r["point_id"] == "kisakihama")
        self.assertEqual(row["spot_id"], "kizakihama")
        self.assertIn("kizakihama", self.article["spots"])
        self.assertIn("(/spots/kizakihama)", self.article["body_md"])

    def test_article_shape(self):
        a = self.article
        self.assertEqual(a["slug"], "weekly-2026-11-23")
        self.assertEqual(a["kind"], "weekly")
        self.assertTrue(a["title"].startswith("先週の波の振り返り（11/23〜11/29）"))
        self.assertNotIn("今週の波の振り返り", a["title"])
        self.assertNotIn("いちばん広く良かった", a["title"])
        self.assertIn("最も多かったのは25日（水）", a["title"])
        self.assertIn("週の最高は88点（鳥取）", a["title"])
        self.assertEqual(a["category"], "波の振り返り")
        self.assertIn("::figure[daily]", a["body_md"])
        self.assertEqual([i["value"] for i in a["figures"]["daily"]["items"]], [1, 0, 2, 0, 0, 1, 0])
        self.assertTrue(a["figures"]["daily"]["items"][2]["highlight"])
        self.assertIsNone(a["image"])
        self.assertTrue(a["image_hint"]["generate"])
        # 実測ではない、の固定文
        self.assertIn("実際に海で測った値ではありません", a["body_md"])
        self.assertTrue(any("実際に海で測った値ではありません" in n for n in a["data_note"]))
        # 提供元の名前を出さない
        blob = json.dumps(a, ensure_ascii=False)
        self.assertNotIn("GFS", blob)
        self.assertNotIn("NOAA", blob)

    def test_never_good_area(self):
        self.assertNotIn("和歌山は、この週は一度も", self.article["body_md"])  # 和歌山は水曜に 56 点
        docs = week_docs()
        for doc in docs.values():
            doc["points"]["nami-c"]["summary"]["best_score"] = 50
            doc["points"]["nami-c"]["summary"]["good_hours"] = 0
        recap = nw.aggregate(nw.load_week(getter(docs), START))
        art = nw.build_article(recap)
        self.assertIn("和歌山は、この週は一度も55点に届きませんでした", art["body_md"])

    def test_numbers_all_from_recap(self):
        self.assertEqual(nw.check_numbers(self.article, self.recap), [])
        bad = dict(self.article, body_md=self.article["body_md"] + "\n波は3.7mでした。\n")
        self.assertEqual(nw.check_numbers(bad, self.recap), ["3.7"])
        # 集計のどこかにある数字（小沢見の火曜以降の 40 点）でも、記事を作るときに入れていない数字は通さない
        self.assertIn(40, [v["best_score"] for r in self.recap["points"] for v in r["daily"].values()])
        sneaky = dict(self.article, body_md=self.article["body_md"] + "\n小沢見は40点でした。\n")
        self.assertEqual(nw.check_numbers(sneaky, self.recap), ["40"])
        # 入れた数字が集計に無ければ（テンプレートの書き損じ）それも見つける
        broken = dict(self.article, number_trace=self.article["number_trace"] + ["77.7"])
        self.assertEqual(nw.check_numbers(broken, self.recap), ["77.7"])

    def test_ties_on_other_days_are_all_counted(self):
        docs = week_docs()
        docs[START + timedelta(days=6)]["points"]["kisakihama"]["summary"] = summary(88, hours=4, time="15:00")
        recap = nw.aggregate(nw.load_week(getter(docs), START))
        best, occ = nw.week_max_occasions(recap["points"])
        self.assertEqual(best, 88)
        self.assertEqual([(o["date"], o["time"]) for o in occ], [("2026-11-23", "08:00"), ("2026-11-29", "15:00")])
        art = nw.build_article(recap)
        self.assertIn("週の最高は88点（鳥取・宮崎）", art["title"])
        self.assertIn("88点は2回あり", art["summary"])
        self.assertIn("週でいちばん高い88点は、2回ありました。", art["body_md"])
        self.assertIn("29日（日）15時の宮崎・[木崎浜](/spots/kizakihama)", art["body_md"])
        self.assertEqual(nw.check_numbers(art, recap), [])

    def test_area_lists_sorted_by_points_and_truncated(self):
        n = lambda v: str(v)
        items = [("静岡", 15), ("茨城", 7), ("神奈川", 21), ("愛知", 9), ("三重", 4), ("徳島", 5)]
        self.assertEqual(nw._names_list(items, 5, n), "神奈川（21地点）・静岡（15地点）・愛知（9地点）・茨城（7地点）・徳島（5地点）など")
        self.assertEqual(nw._names_list(items[:2], 5, n), "静岡（15地点）・茨城（7地点）")

    def test_numbers_real_week_shape(self):
        # 欠けた日があっても本文は作れ、欠けたことを書く
        docs = week_docs()
        del docs[START + timedelta(days=3)]
        recap = nw.aggregate(nw.load_week(getter(docs), START, allow_partial=True))
        art = nw.build_article(recap)
        self.assertIn("26日（木）は集計に入っていません", art["body_md"])
        self.assertIn("| 26日（木） | 集計なし | ― |", art["body_md"])
        self.assertEqual(nw.check_numbers(art, recap), [])


class IllustrationPromptTest(unittest.TestCase):
    def test_prompt_from_best_day(self):
        recap = nw.aggregate(nw.load_week(getter(week_docs()), START))
        p = nw.illustration_prompt(recap)
        self.assertIn("woodblock", p["prompt"])
        self.assertIn("NOT a photograph", p["prompt"])
        self.assertIn("no recognizable people", p["prompt"])
        self.assertIn("late autumn", p["prompt"])
        self.assertTrue(p["alt"].startswith("版画風のイラスト。秋"))
        self.assertIn("25日（水）", p["facts"][0])


class CliTest(unittest.TestCase):
    def test_local_run_writes_article(self):
        docs = week_docs()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for d, doc in docs.items():
                p = root / nw.day_key(d)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            (root / nw.INDEX_KEY).write_text(json.dumps({"dates": {}}), encoding="utf-8")
            out = root / "out" / "a.json"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["--week-start", "2026-11-23", "--store", "local", "--local-dir", str(root), "--out", str(out)])
            self.assertEqual(rc, 0)
            art = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(art["slug"], "weekly-2026-11-23")
            # ログに本文を出さない（公開リポジトリの Actions）
            self.assertNotIn("##", buf.getvalue())

    def test_missing_archive_exit_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            err = io.StringIO()
            with redirect_stderr(err), redirect_stdout(io.StringIO()):
                rc = cli.main(["--week-start", "2026-11-23", "--store", "local", "--local-dir", tmp])
            self.assertEqual(rc, 3)
            self.assertIn("アーカイブが足りません", err.getvalue())


if __name__ == "__main__":
    unittest.main()
