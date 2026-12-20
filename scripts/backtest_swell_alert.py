"""うねり速報の判定（swell_alert/swell_judge.py）を過去の予報に当てはめて、月に何件・どのエリアで出たかを数える。

  python3 scripts/backtest_swell_alert.py --dir <archive の1日ファイルを置いたフォルダ> --from 2026-10-01 --to 2026-12-20 [--json out.json]

フォルダには R2 wavehack-data の archive/daily/YYYY/MM/DD.json を置く（YYYY/MM/DD.json の階層でも、
archive_daily_YYYY_MM_DD.json の平らな名前でもよい）。R2 には書かない。
毎日1回、その日に出た最新の予報（archive の by_lead）で判定した場合の件数。本番は1日2回見るので、出る日が半日早まることがある。
"""
from __future__ import annotations

import argparse
import collections
import json
import re
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "swell_alert"))
import swell_judge as J  # noqa: E402


def load_docs(folder: Path) -> dict[str, dict]:
    docs = {}
    for f in folder.rglob("*.json"):
        m = re.search(r"(\d{4})[_/](\d{2})[_/](\d{2})\.json$", f.as_posix())
        if not m:
            continue
        doc = json.loads(f.read_text(encoding="utf-8"))
        docs[doc.get("date") or "-".join(m.groups())] = doc
    return docs


def describe(al: dict) -> str:
    top = al.get("top") or {}
    pts = " ".join(f"{p['name']}:{p['size_text']}/{p['per']:.0f}s/{p['best']}点/x{p['ratio']}" for p in al["points"][:3])
    head = f"{al['run_date']} → {al['day']}（{al['lead']}日後）{al['area']} {al['kind']}"
    if al["is_update"]:
        return f"{head} 更新: {al['reason']}"
    return head + (f" ほかにも {','.join(al['others'])}" if al["others"] else "") + f" | {pts or top.get('name', '')}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", type=Path, required=True)
    ap.add_argument("--from", dest="start", default="2026-10-01")
    ap.add_argument("--to", dest="end", default=None)
    ap.add_argument("--json", type=Path)
    a = ap.parse_args()
    docs = load_docs(a.dir)
    end = date.fromisoformat(a.end) if a.end else date.fromisoformat(max(docs))
    alerts = J.backtest(docs, date.fromisoformat(a.start), end)
    for al in alerts:
        print(describe(al))
    new = [al for al in alerts if not al["is_update"]]
    upd = [al for al in alerts if al["is_update"]]
    by_month = collections.Counter(al["day"][:7] for al in new)
    by_area = collections.Counter(al["area"] for al in new)
    by_kind = collections.Counter(al["kind"] for al in new)
    print(f"\n速報 {len(new)} 件 / 更新 {len(upd)} 件")
    print("月ごと（対象日の月）:", dict(sorted(by_month.items())))
    print("更新（月ごと）:", dict(sorted(collections.Counter(al["day"][:7] for al in upd).items())))
    print("エリアごと（主役）:", dict(by_area.most_common()))
    print("ほかにもで載ったエリア:", dict(collections.Counter(o for al in new for o in al["others"]).most_common()))
    print("種類:", dict(by_kind))
    if a.json:
        a.json.write_text(json.dumps(alerts, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
