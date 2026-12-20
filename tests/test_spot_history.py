import importlib.util
import json
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).parents[1]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


sh = _load("spot_history", "src/wavehack_pipeline/spot_history.py")
da = _load("daily_archive", "src/wavehack_pipeline/daily_archive.py")


def summary(best, time="07:00", sdir="東", period=9.0, height=0.8):
    return {"best_score": best, "best_time": time, "avg_score": best / 2, "good_hours": 2,
            "swell": {"dir_label": sdir, "period_s": period, "height_m": height}}


def day_doc(d, points, *, final=True, version=0.7):
    return {"date": d.isoformat(), "final": final,
            "points": {pid: {"scoring_version": version, "summary": s} for pid, s in points.items()}}


class SeasonTest(unittest.TestCase):
    def test_season_of(self):
        self.assertEqual(sh.season_of(date(2026, 12, 18)), ("冬", date(2026, 12, 1)))
        self.assertEqual(sh.season_of(date(2027, 2, 3)), ("冬", date(2026, 12, 1)))
        self.assertEqual(sh.season_of(date(2026, 3, 1)), ("春", date(2026, 3, 1)))
        self.assertEqual(sh.season_of(date(2026, 8, 31)), ("夏", date(2026, 6, 1)))
        self.assertEqual(sh.season_of(date(2026, 11, 30)), ("秋", date(2026, 9, 1)))

    def test_time_bucket(self):
        self.assertEqual(sh.time_bucket("05:00"), "朝")
        self.assertEqual(sh.time_bucket("09:59"), "朝")
        self.assertEqual(sh.time_bucket("10:00"), "昼")
        self.assertEqual(sh.time_bucket("14:00"), "夕方")
        self.assertIsNone(sh.time_bucket(None))
        self.assertIsNone(sh.time_bucket("x"))


class DigestTest(unittest.TestCase):
    def test_digest_day_maps_alias_and_skips_missing_summary(self):
        doc = day_doc(date(2026, 12, 1), {"kisakihama": summary(60), "takanabe": summary(10)})
        doc["points"]["nami-1"] = {"scoring_version": 0.7, "summary": None}
        out = sh.digest_day(doc)
        self.assertEqual(sorted(out["points"]), ["kakuchi", "kizakihama"])
        self.assertEqual(out["points"]["kizakihama"][0], 60)
        self.assertEqual(out["scoring_version"], "0.7")

    def test_update_digest_only_reads_new_final_days(self):
        today = date(2026, 12, 20)
        index = {"dates": {"2026-12-17": {"final": True}, "2026-12-18": {"final": True},
                           "2026-12-19": {"final": False}, "2026-12-20": {"final": False}}}
        reads = []

        def get_day(d):
            reads.append(d.isoformat())
            return day_doc(d, {"kisakihama": summary(40)})

        digest, fetched = sh.update_digest(None, index, get_day, today=today, log=lambda *_: None)
        self.assertEqual(fetched, ["2026-12-17", "2026-12-18"])
        reads.clear()
        index["dates"]["2026-12-19"]["final"] = True
        digest, fetched = sh.update_digest(digest, index, get_day, today=today, log=lambda *_: None)
        self.assertEqual(reads, ["2026-12-19"])
        self.assertEqual(sorted(digest["days"]), ["2026-12-17", "2026-12-18", "2026-12-19"])

    def test_update_digest_drops_old_days(self):
        today = date(2026, 12, 20)
        digest = {"days": {"2026-01-01": {"final": True, "scoring_version": "0.7", "points": {}}}}
        out, _ = sh.update_digest(digest, {"dates": {}}, lambda d: None, today=today, log=lambda *_: None)
        self.assertEqual(out["days"], {})


class StatsTest(unittest.TestCase):
    def _digest(self, scores, start=date(2026, 11, 15), version="0.7"):
        days = {}
        for i, s in enumerate(scores):
            d = start + timedelta(days=i)
            t = "07:00" if i % 3 else "15:00"
            days[d.isoformat()] = {"final": True, "scoring_version": version,
                                   "points": {"p": [s, t, s / 2, 1, "東" if i % 4 else "南", 8.0 + i % 3, 0.7]}}
        return {"days": days}

    def test_build_stats_numbers(self):
        scores = [30, 70, 40, 55, 20] * 7  # 35日。11/15〜12/19
        stats = sh.build_stats(self._digest(scores), now=datetime(2026, 12, 20, tzinfo=timezone.utc))
        self.assertEqual(stats["as_of"], "2026-12-19")
        p = stats["points"]["p"]
        r = p["recent"]
        self.assertEqual(r["days"], 30)
        self.assertEqual(r["from"], "2026-11-20")
        # 直近30日（scores[5:35]）で 55 以上: 70 と 55 が6回ずつ
        self.assertEqual(r["good_days"], 12)
        self.assertEqual(r["best"]["score"], 70)
        self.assertEqual(r["best"]["date"], "2026-12-16")  # 同点なら新しい日（70 は 11/16 から5日おき）
        self.assertEqual(r["avg_best"], 43.0)
        self.assertEqual(len(r["last7"]), 7)
        self.assertEqual(r["last7"][-1], ["2026-12-19", 20])
        self.assertEqual(sum(p["time"]["all"].values()), 30)
        self.assertEqual(p["swell"]["days"], 30)
        self.assertEqual(next(iter(p["swell"]["dir"])), "東")
        s = p["season"]
        self.assertEqual((s["name"], s["from"], s["days"]), ("冬", "2026-12-01", 19))

    def test_other_scoring_versions_are_not_mixed(self):
        dg = self._digest([90] * 10, start=date(2026, 11, 1), version="0.3")
        dg["days"].update(self._digest([20] * 10, start=date(2026, 12, 5))["days"])
        stats = sh.build_stats(dg)
        self.assertEqual(stats["points"]["p"]["recent"]["best"]["score"], 20)
        self.assertEqual(stats["points"]["p"]["recent"]["days"], 10)

    def test_non_final_days_are_ignored(self):
        dg = self._digest([10, 20])
        dg["days"]["2026-11-16"]["final"] = False
        self.assertEqual(sh.build_stats(dg)["as_of"], "2026-11-15")
        self.assertIsNone(sh.build_stats({"days": {}}))


class ApplyTest(unittest.TestCase):
    def test_apply_with_local_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = da.LocalStore(Path(tmp))
            dates = {}
            for i in range(3):
                d = date(2026, 12, 15) + timedelta(days=i)
                store.put(sh.day_key(d), sh.dump(day_doc(d, {"kisakihama": summary(50 + i * 10)})))
                dates[d.isoformat()] = {"final": True}
            store.put(sh.ARCHIVE_INDEX_KEY, sh.dump({"dates": dates}))
            seen = []

            def prefetch(keys):
                seen.extend(keys)
                return {k: store.get(k) for k in keys}

            r = sh.apply(store, today=date(2026, 12, 20), prefetch=prefetch, log=lambda *_: None)
            self.assertEqual(r["as_of"], "2026-12-17")
            self.assertEqual(len(seen), 3)
            stats = json.loads(store.get(sh.STATS_KEY))
            self.assertEqual(stats["points"]["kizakihama"]["recent"]["good_days"], 2)
            # 2回目は読み直さない
            seen.clear()
            sh.apply(store, today=date(2026, 12, 20), prefetch=prefetch, log=lambda *_: None)
            self.assertEqual(seen, [])

    def test_apply_without_index_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(RuntimeError):
                sh.apply(da.LocalStore(Path(tmp)), today=date(2026, 12, 20), log=lambda *_: None)


if __name__ == "__main__":
    unittest.main()
