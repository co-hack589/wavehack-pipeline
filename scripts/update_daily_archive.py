"""毎回の予報の後に「地点×日」の要約アーカイブを更新する（daily-update.yml から呼ぶ）。

  python3 scripts/update_daily_archive.py --dashboard out/data/dashboard.json --store r2
  python3 scripts/update_daily_archive.py --dashboard out/data/dashboard.json --store local --local-dir /tmp/archive

r2: wrangler で wavehack-data の archive/daily/ を読み書きする（CLOUDFLARE_ACCOUNT_ID / CLOUDFLARE_API_TOKEN は
dashboard.json の配信と同じもの）。中身の説明は src/wavehack_pipeline/daily_archive.py。
外部ライブラリ不要（GitHub Actions の素の python3 で動く）。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# パッケージの __init__ は yaml などを読むので、このファイルだけを直接読み込む（素の python3 で動かすため）
_spec = importlib.util.spec_from_file_location("daily_archive", ROOT / "src/wavehack_pipeline/daily_archive.py")
daily_archive = importlib.util.module_from_spec(_spec)
sys.modules["daily_archive"] = daily_archive
_spec.loader.exec_module(daily_archive)

LocalStore = daily_archive.LocalStore
apply_dashboard = daily_archive.apply_dashboard

BUCKET = "wavehack-data"
# wrangler が「キーが無い」ときに出す文言。これ以外の失敗は読み込み失敗として止める
MISSING_MARKERS = ("the specified key does not exist", "nosuchkey", "code: 10007")


class WranglerR2Store:
    def __init__(self, bucket: str = BUCKET, runner=subprocess.run):
        self.bucket = bucket
        self.run = runner
        self.tmp = Path(tempfile.mkdtemp(prefix="daily-archive-"))

    def _cmd(self, *args: str) -> list[str]:
        return ["npx", "-y", "wrangler@4", "r2", "object", *args, "--remote"]

    def get(self, key: str) -> bytes | None:
        local = self.tmp / key.replace("/", "_")
        local.unlink(missing_ok=True)
        r = self.run(self._cmd("get", f"{self.bucket}/{key}", "--file", str(local)),
                     capture_output=True, text=True)
        if r.returncode == 0 and local.exists():
            return local.read_bytes()
        msg = f"{r.stdout}\n{r.stderr}".lower()
        if any(m in msg for m in MISSING_MARKERS):
            return None
        raise RuntimeError(f"R2 から {key} を読めません: {(r.stderr or r.stdout)[-400:]}")

    def put(self, key: str, body: bytes) -> None:
        local = self.tmp / ("put_" + key.replace("/", "_"))
        local.write_bytes(body)
        self.run(self._cmd("put", f"{self.bucket}/{key}", "--file", str(local),
                           "--content-type", "application/json", "--cache-control", "no-cache"),
                 check=True, capture_output=True, text=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dashboard", required=True, type=Path)
    ap.add_argument("--store", choices=["r2", "local"], default="local")
    ap.add_argument("--local-dir", type=Path, default=ROOT / "output" / "archive")
    args = ap.parse_args()

    dashboard = json.loads(args.dashboard.read_text(encoding="utf-8"))
    store = WranglerR2Store() if args.store == "r2" else LocalStore(args.local_dir)
    apply_dashboard(store, dashboard)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
