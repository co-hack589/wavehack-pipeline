import importlib.util
import json
import subprocess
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


da = _load("daily_archive", "src/wavehack_pipeline/daily_archive.py")
upd = _load("update_daily_archive", "scripts/update_daily_archive.py")

JST = timezone(timedelta(hours=9))


def make_dashboard(run_base_utc, *, score_fn=lambda t: 0.4, points=("kisakihama",), step=1, hours=72):
    """run_base_utc から hours 時間ぶん、step 時間おきの slot を持つ dashboard.json。6〜17時を日中とする。"""
    base = datetime.fromisoformat(run_base_utc)
    pts = []
    for pid in points:
        slots, tides = [], []
        for fh in range(0, hours, step):
            t = (base + timedelta(hours=fh)).astimezone(JST)
            slots.append({
                "timestamp_jst": t.isoformat(), "fhour": fh, "is_extended": False,
                "is_daylight": 6 <= t.hour <= 17, "composite": score_fn(t), "rank": "fair",
                "htsgw_m": 1.0 + t.hour / 100, "perpw_s": 10.0, "dirpw_deg": 350.0 if t.hour % 2 else 10.0,
                "swell1_m": 0.8, "swdir1_deg": 0.0, "wind_ms": 3.0, "wdir_deg": 270.0,
                "wind_label": "オフショア", "tide_m": 0.5, "tide_phase": "mid_flood",
            })
        start = base.astimezone(JST).replace(hour=0)
        for h in range(hours + 24):
            t = start + timedelta(hours=h)
            tides.append({"timestamp_jst": t.isoformat(), "tide_m": round((h % 12) / 10, 2)})
        pts.append({"point_name": pid, "name_en": pid.title(), "area": "宮崎",
                    "tide_station": {"point_id": pid}, "slots": slots, "tide_hourly": tides})
    return {"run_base_utc": run_base_utc, "generated_at": run_base_utc, "scoring_version": 0.7, "points": pts}


class SummaryTests(unittest.TestCase):
    def test_best_good_hours_and_average_daylight_only(self):
        # 2026-11-29: 10時だけ 0.8、ほかは 0.3。夜は 0.99 でも日中ではないので数えない
        def f(t):
            if not 6 <= t.hour <= 17:
                return 0.99
            return 0.8 if t.hour == 10 else 0.3
        dash = make_dashboard("2026-11-28T15:00:00+00:00", score_fn=f)  # 11-29 00:00 JST 始まり
        days = da.extract_run(dash)
        p = days[date(2026, 11, 29)]["kisakihama"]
        s = da.summarize_day(p["slots"], da._tide_series(p["tide"]), date(2026, 11, 29))
        self.assertEqual(s["best_score"], 80)
        self.assertEqual(s["best_time"], "10:00")
        self.assertEqual(s["good_hours"], 1.0)
        self.assertEqual(s["daylight_hours"], 12.0)
        self.assertAlmostEqual(s["avg_score"], (80 + 30 * 11) / 12, places=1)
        self.assertEqual(s["swell"]["dir_label"], "北")  # 350° と 10° の平均は 0°（180° にならない）
        self.assertEqual(s["wind"]["label"], "オフショア")
        self.assertEqual(s["tide"]["range_m"], 1.1)
        self.assertEqual(s["lead_days"], 0)

    def test_three_hour_slots_count_as_three_hours(self):
        dash = make_dashboard("2026-11-28T15:00:00+00:00", score_fn=lambda t: 0.6, step=3)
        p = da.extract_run(dash)[date(2026, 11, 29)]["kisakihama"]
        s = da.summarize_day(p["slots"], [], date(2026, 11, 29))
        # 日中の slot は 06,09,12,15 時 → 各3時間
        self.assertEqual(s["good_hours"], 12.0)

    def test_tide_name_from_moon_age(self):
        # 2026-01-03 は満月（月齢 ≈ 14〜15）→ 大潮。2026-01-18 は新月 → 大潮。上弦ごろ（1/26）は小潮
        self.assertEqual(da.tide_name(date(2026, 1, 3)), "大潮")
        self.assertEqual(da.tide_name(date(2026, 1, 18)), "大潮")
        self.assertEqual(da.tide_name(date(2026, 1, 26)), "小潮")
        self.assertLess(da.moon_age(date(2026, 1, 19)), 2.0)


class MergeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = da.LocalStore(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def day(self, d):
        return da.load_json(self.store, da.day_key(d))

    def test_newer_run_overwrites_per_hour_and_lead_is_kept(self):
        d = date(2026, 11, 30)
        old = make_dashboard("2026-11-28T15:00:00+00:00", score_fn=lambda t: 0.3)  # 11-29 発表 → 11-30 は1日前
        new = make_dashboard("2026-11-29T21:00:00+00:00", score_fn=lambda t: 0.7)  # 11-30 06時 JST 発表 → 当日
        da.apply_dashboard(self.store, old)
        self.assertEqual(self.day(d)["points"]["kisakihama"]["summary"]["best_score"], 30)
        da.apply_dashboard(self.store, new)
        pt = self.day(d)["points"]["kisakihama"]
        self.assertEqual(pt["summary"]["best_score"], 70)
        self.assertEqual(pt["summary"]["lead_days"], 0)
        # 0〜5時は古い回、6時以降は新しい回
        runs = {h["timestamp_jst"][11:13]: h["run_base_utc"] for h in da.hourly_from_cols(pt["hourly"], d)}
        self.assertEqual(runs["05"], "2026-11-28T15:00:00+00:00")
        self.assertEqual(runs["06"], "2026-11-29T21:00:00+00:00")
        self.assertEqual(pt["by_lead"]["1"]["best_score"], 30)
        self.assertEqual(pt["by_lead"]["1"]["run_base_utc"], "2026-11-28T15:00:00+00:00")
        self.assertNotIn("0", pt["by_lead"])

    def test_order_independent(self):
        runs = [make_dashboard("2026-11-28T15:00:00+00:00", score_fn=lambda t: 0.3),
                make_dashboard("2026-11-29T09:00:00+00:00", score_fn=lambda t: 0.5),
                make_dashboard("2026-11-29T21:00:00+00:00", score_fn=lambda t: 0.7)]
        now = datetime(2026, 12, 1, tzinfo=timezone.utc)
        for r in runs:
            da.apply_dashboard(self.store, r, now=now)
        forward = self.day(date(2026, 11, 30))
        with tempfile.TemporaryDirectory() as t2:
            s2 = da.LocalStore(Path(t2))
            for r in reversed(runs):
                da.apply_dashboard(s2, r, now=now)
            backward = da.load_json(s2, da.day_key(date(2026, 11, 30)))
        for doc in (forward, backward):
            doc.pop("final", None), doc.pop("finalized_at", None)
        self.assertEqual(forward["points"], backward["points"])

    def test_past_days_become_final_and_stop_changing(self):
        da.apply_dashboard(self.store, make_dashboard("2026-11-28T15:00:00+00:00"))
        self.assertFalse(self.day(date(2026, 11, 29))["final"])
        # 11-30 00時 JST 始まりの回 → 11-29 は確定
        res = da.apply_dashboard(self.store, make_dashboard("2026-11-29T15:00:00+00:00"))
        self.assertIn("2026-11-29", res["finalized"])
        self.assertTrue(self.day(date(2026, 11, 29))["final"])
        index = da.load_json(self.store, da.INDEX_KEY)
        self.assertTrue(index["dates"]["2026-11-29"]["final"])
        self.assertFalse(index["dates"]["2026-11-30"]["final"])
        self.assertNotIn("2026-11-29", res["written"])

    def test_refuses_to_overwrite_when_indexed_day_is_unreadable(self):
        da.apply_dashboard(self.store, make_dashboard("2026-11-28T15:00:00+00:00"))
        (Path(self.tmp.name) / da.day_key(date(2026, 11, 30))).unlink()
        before = da.load_json(self.store, da.INDEX_KEY)
        with self.assertRaises(RuntimeError):
            da.apply_dashboard(self.store, make_dashboard("2026-11-29T09:00:00+00:00"))
        self.assertEqual(da.load_json(self.store, da.INDEX_KEY), before)
        self.assertIsNone(self.day(date(2026, 11, 30)))

    def test_old_dashboard_without_point_id_uses_alias(self):
        dash = make_dashboard("2026-11-28T15:00:00+00:00", points=("kakuchi",))
        del dash["points"][0]["tide_station"]
        dash["points"][0]["name_en"] = "Kakuchi"
        da.apply_dashboard(self.store, dash, aliases={"Kakuchi": "takanabe"})
        self.assertIn("takanabe", self.day(date(2026, 11, 29))["points"])

    def test_archive_does_not_name_the_model_provider(self):
        dash = make_dashboard("2026-11-28T15:00:00+00:00")
        dash["source"] = "PROVIDER-NAME Wave model"
        da.apply_dashboard(self.store, dash)
        raw = (Path(self.tmp.name) / da.day_key(date(2026, 11, 29))).read_text(encoding="utf-8")
        self.assertNotIn("PROVIDER-NAME", raw)


class FormatTests(unittest.TestCase):
    def test_hourly_columns_round_trip_and_recover_run(self):
        dash = make_dashboard("2026-11-28T18:00:00+00:00")
        rows = sorted(da.extract_run(dash)[date(2026, 11, 29)]["kisakihama"]["slots"],
                      key=lambda r: r["timestamp_jst"])
        back = da.hourly_from_cols(da.hourly_to_cols(rows), date(2026, 11, 29))
        self.assertEqual(back, rows)
        self.assertEqual(back[0]["run_base_utc"], "2026-11-28T18:00:00+00:00")

    def test_workflow_runs_archive_after_publishing_without_failing_the_job(self):
        wf = (ROOT / ".github/workflows/daily-update.yml").read_text(encoding="utf-8")
        upload = wf.index("Upload dashboard.json to R2")
        step = wf.index("name: Update daily summary archive")
        self.assertLess(upload, step)
        self.assertIn("update_daily_archive.py --dashboard out/data/dashboard.json --store r2", wf)
        self.assertIn("continue-on-error: true", wf[step:step + 400])
        self.assertIn("steps.archive.outcome == 'failure'", wf)


class WranglerStoreTests(unittest.TestCase):
    def test_missing_key_is_none_but_other_errors_raise(self):
        def runner(cmd, **kw):
            return subprocess.CompletedProcess(cmd, 1, "", "✘ [ERROR] The specified key does not exist.")
        self.assertIsNone(upd.WranglerR2Store(runner=runner).get("archive/daily/index.json"))

        def broken(cmd, **kw):
            return subprocess.CompletedProcess(cmd, 1, "", "Authentication error [code: 10000]")
        with self.assertRaises(RuntimeError):
            upd.WranglerR2Store(runner=broken).get("archive/daily/index.json")

    def test_get_and_put_use_remote_bucket(self):
        calls = []

        def runner(cmd, **kw):
            calls.append(cmd)
            if cmd[5] == "get":
                Path(cmd[cmd.index("--file") + 1]).write_text(json.dumps({"ok": 1}))
            return subprocess.CompletedProcess(cmd, 0, "", "")
        store = upd.WranglerR2Store(runner=runner)
        self.assertEqual(json.loads(store.get("archive/daily/2026/11/29.json")), {"ok": 1})
        store.put("archive/daily/2026/11/29.json", b"{}")
        self.assertIn("wavehack-data/archive/daily/2026/11/29.json", calls[0])
        self.assertIn("--remote", calls[1])
        self.assertIn("application/json", calls[1])


if __name__ == "__main__":
    unittest.main()
