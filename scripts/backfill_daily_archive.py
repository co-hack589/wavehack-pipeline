"""過去分の取り込み（一度だけ実行する）: wavehack-api の git 履歴にある data/dashboard.json から、
「地点×日」の要約アーカイブをローカルのフォルダに作る。本番（R2）には書かない。

  python3 scripts/backfill_daily_archive.py --repo ../wavehack-api --ref origin/main \
      --since 2026-07-03 --out output/archive_backfill

- コミットを古い順に読み、同じ予報回（run_base_utc）が複数回コミットされていれば最後のものを使う
  （公開後に直したコミットを優先するため）
- 古い dashboard.json には tide_station.point_id が無いので、--ref 時点の dashboard.json の
  name_en → point_id の対応で地点 ID をそろえる（例: Kakuchi → takanabe）。エリア名が空の地点も同じ対応で埋める
- 結果は <out>/archive/daily/YYYY/MM/DD.json と index.json。最後に日数・地点数・欠けている日を表示する

R2 に上げるときは（運営者の確認のあと）この出力を wrangler r2 object put で archive/daily/ 以下へ置く。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# パッケージの __init__ は yaml などを読むので、このファイルだけを直接読み込む（素の python3 で動かすため）
_spec = importlib.util.spec_from_file_location("daily_archive", ROOT / "src/wavehack_pipeline/daily_archive.py")
daily_archive = importlib.util.module_from_spec(_spec)
sys.modules["daily_archive"] = daily_archive
_spec.loader.exec_module(daily_archive)

INDEX_KEY = daily_archive.INDEX_KEY
LocalStore = daily_archive.LocalStore
apply_dashboard = daily_archive.apply_dashboard
day_key = daily_archive.day_key
load_json = daily_archive.load_json


def git(repo: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True).stdout


def build_aliases(latest: dict) -> tuple[dict[str, str], dict[str, str]]:
    ids, areas = {}, {}
    for p in latest.get("points", []):
        pid = (p.get("tide_station") or {}).get("point_id")
        if p.get("name_en") and pid:
            ids[p["name_en"]] = pid
            areas[pid] = p.get("area") or ""
    return ids, areas


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True, type=Path)
    ap.add_argument("--ref", default="origin/main")
    ap.add_argument("--since", default="2026-07-03")
    ap.add_argument("--until", default=None, help="この日（JST）までに作られたコミットまで")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    log_args = ["log", args.ref, "--reverse", "--format=%H %cI", f"--since={args.since}T00:00:00+09:00"]
    if args.until:
        log_args.append(f"--until={args.until}T23:59:59+09:00")
    commits = [line.split(" ", 1) for line in git(args.repo, *log_args, "--", "data/dashboard.json")
               .decode().splitlines() if line.strip()]
    latest = json.loads(git(args.repo, "show", f"{args.ref}:data/dashboard.json"))
    aliases, areas = build_aliases(latest)

    # 予報回ごとに最後のコミットを採る
    by_run: dict[str, tuple[str, str]] = {}
    skipped: list[str] = []
    for h, committed in commits:
        try:
            d = json.loads(git(args.repo, "show", f"{h}:data/dashboard.json"))
        except Exception as e:  # noqa: BLE001
            skipped.append(f"{h[:7]} 読めない: {e}")
            continue
        run = d.get("run_base_utc")
        if not run or not d.get("points"):
            skipped.append(f"{h[:7]} run_base_utc か points が無い")
            continue
        by_run[run] = (h, committed)

    store = LocalStore(args.out)
    n = 0
    for run in sorted(by_run):
        h, committed = by_run[run]
        d = json.loads(git(args.repo, "show", f"{h}:data/dashboard.json"))
        for p in d["points"]:
            if not p.get("area"):
                pid = (p.get("tide_station") or {}).get("point_id") or aliases.get(p.get("name_en", ""))
                p["area"] = areas.get(pid, "")
        # 「確定」の時刻は、その予報回が実際にコミットされた時刻にする
        now = datetime.fromisoformat(committed.replace("Z", "+00:00")).astimezone(timezone.utc)
        apply_dashboard(store, d, aliases=aliases, now=now, log=lambda *_: None)
        n += 1
        if n % 25 == 0:
            print(f"  {n}/{len(by_run)} 回を取り込み", file=sys.stderr)

    index = load_json(store, INDEX_KEY) or {"dates": {}}
    dates = sorted(date.fromisoformat(x) for x in index["dates"])
    print(f"コミット {len(commits)} 件 → 予報回 {len(by_run)} 回を取り込み（読めず飛ばした {len(skipped)} 件）")
    for s in skipped:
        print("  skip", s)
    if not dates:
        return 1
    today = datetime.now(timezone(timedelta(hours=9))).date()
    future = [x for x in dates if x >= today]
    dates = [x for x in dates if x < today]  # 今日以降はまだ予報中（毎回の更新で上書きされる）
    if future:
        print(f"今日以降（予報中・確定前）: {future[0]} 〜 {future[-1]}（{len(future)} 日）")
    print(f"確定した日数 {len(dates)}（{dates[0]} 〜 {dates[-1]}）")
    all_days = [dates[0] + timedelta(days=i) for i in range((dates[-1] - dates[0]).days + 1)]
    missing = [x for x in all_days if x not in set(dates)]
    print("ファイルが無い日:", [x.isoformat() for x in missing] or "なし")

    # 日ごとの地点数と、その日の要約に使った最新予報回が何日前のものか
    by_count: dict[int, list[str]] = {}
    stale: list[str] = []
    for x in dates:
        doc = load_json(store, day_key(x))
        pts = doc["points"]
        with_sum = sum(1 for p in pts.values() if p.get("summary"))
        by_count.setdefault(with_sum, []).append(x.isoformat())
        leads = [p["summary"]["lead_days"] for p in pts.values() if p.get("summary")]
        if leads and min(leads) >= 1:
            stale.append(f"{x}（当日の予報回が無く {min(leads)} 日前の予報で確定）")
    for cnt in sorted(by_count):
        ds = by_count[cnt]
        print(f"要約のある地点 {cnt}: {len(ds)} 日（{ds[0]} 〜 {ds[-1]}）")
    print("当日の予報回が無い日:", stale or "なし")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
