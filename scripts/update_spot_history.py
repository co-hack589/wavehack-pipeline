"""スポットページ用の「最近の波（予報スコアの記録）」の集計を更新する（daily-update.yml から、要約アーカイブの更新のあとに呼ぶ）。

  python3 scripts/update_spot_history.py --store r2
  python3 scripts/update_spot_history.py --store local --local-dir /tmp/archive

読むもの:  archive/daily/index.json と、まだ控えに入っていない確定日の archive/daily/YYYY/MM/DD.json
書くもの:  stats/spot_history_digest.json（控え）と stats/spot_history.json（フロントが読む集計）
中身の説明は src/wavehack_pipeline/spot_history.py。外部ライブラリ不要（GitHub Actions の素の python3 で動く）。
初回だけ直近120日ぶんの日のファイルを読む（並列）。2回目からは新しく確定した日（普通は1日）だけ。
"""
from __future__ import annotations

import argparse
import importlib.util
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# パッケージの __init__ は yaml などを読むので、ファイルを直接読み込む（素の python3 で動かすため）
spot_history = _load("spot_history", "src/wavehack_pipeline/spot_history.py")
daily_archive = _load("daily_archive", "src/wavehack_pipeline/daily_archive.py")
uda = _load("update_daily_archive", "scripts/update_daily_archive.py")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--store", choices=["r2", "local"], default="local")
    ap.add_argument("--local-dir", type=Path, default=ROOT / "output" / "archive")
    ap.add_argument("--workers", type=int, default=8)
    args = ap.parse_args()

    store = uda.WranglerR2Store() if args.store == "r2" else daily_archive.LocalStore(args.local_dir)

    def prefetch(keys: list[str]) -> dict[str, Optional[bytes]]:
        if not keys:
            return {}
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
            return dict(zip(keys, ex.map(store.get, keys)))

    spot_history.apply(store, prefetch=prefetch)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
