#!/bin/bash
# ==========================================================================
#  下書きの段（run_drafts.sh draft）を、作り物の材料で通しで動かす（公開はしない。API の鍵も使わない）
#
#  使い方: CLAUDE_CODE_OAUTH_TOKEN=... news_drafter/test_drafts.sh
#    サブスクリプションの範囲で sonnet を2回呼ぶ（1回目・2回目）
#
#  見ること（2026-12 の「11回続けて0件」を受けて）
#    - サーフィンの発表（2件）から話題が1件以上選ばれる
#    - サーフィンと関係のない発表は選ばれず、skipped に理由のコードが付く
#    - 題に NUL が混じった材料（PR TIMES で実際にあった）でも落ちない・NUL の warning が出ない
#    - 材料を大きくしても（Linux の引数1つ 128KiB を超える量）起動できる（プロンプトは標準入力で渡す）
# ==========================================================================
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
T="$(mktemp -d)"
trap 'rm -rf "$T"' EXIT

python3 - "$T/materials.json" << 'PY'
import json, sys
nsa = ("日本サーフィン連盟は、第59回全日本サーフィン選手権大会を2027年3月14日から17日まで千葉県一宮町の釣ヶ崎海岸で開催すると発表した。"
       "ショートボード男子・女子、ロングボード、ボディボードの各部門で約800人が出場予定。エントリーは1月10日から各支部で受け付ける。")
kids = ("株式会社オーシャンラボは、宮崎県日向市のお倉ヶ浜で12月20日にサーフィン初心者向けの無料体験会を開く。"
        "定員30名、ボードとウェットスーツは無料で貸し出す。")
soft = "株式会社サンプルは、新しい柔軟剤『サーフブルー』を12月10日にドラッグストアで発売する。海の香りで、価格は税込598円。"
filler = "（この段落は材料を大きくするための繰り返しです。）" * 400  # 約 3万字（UTF-8 で 128KiB を超える）
def item(i, feed, pub, title, body, pad=""):
    return {"id": f"t{i}", "feed": feed, "publisher": pub, "title": title, "url": f"https://prtimes.jp/main/html/rd/p/{i}.html",
            "published_at": "2026-12-05T08:00:00Z", "summary": body[:60], "group": None,
            "page_text": body + "\n" + pad, "page_status": "ok", "lang": "ja"}
mats = [item(1, "prtimes-nsa", "日本サーフィン連盟", "第59回全日本サーフィン選手権大会の開催\x00決定", nsa, filler),
        item(2, "prtimes", "PR TIMES", "宮崎・日向でサーフィン初心者の無料体験会", kids),
        item(3, "prtimes", "PR TIMES", "柔軟剤『サーフブルー』発売", soft)]
json.dump({"candidates": mats}, open(sys.argv[1], "w", encoding="utf-8"), ensure_ascii=True)  # \u0000 のまま置く
PY
echo '{"articles": []}' > "$T/published.json"

fail=0
NEWS_WORK_DIR="$T" bash "$HERE/run_drafts.sh" draft > "$T/log.txt" 2>&1 || { echo "NG: run_drafts.sh draft が失敗"; fail=1; }
cat "$T/log.txt"
if grep -q "null byte" "$T/log.txt"; then echo "NG: NUL の warning が出た"; fail=1; fi
python3 - "$T/facts.json" << 'PY' || fail=1
import json, sys
f = json.load(open(sys.argv[1], encoding="utf-8"))
topics = f.get("topics", [])
chosen = {i for t in topics for i in t.get("candidate_ids", [])}
skipped = {x.get("candidate_id"): x.get("reason") for x in f.get("skipped") or []}
ok = True
if not topics:
    print("NG: 話題が0件"); ok = False
if "t3" in chosen:
    print("NG: 関係のない発表（柔軟剤）が選ばれた"); ok = False
if "t3" not in skipped:
    print("NG: 選ばなかった発表に skipped の理由が無い"); ok = False
if ok:
    print(f"OK: 話題 {len(topics)} 件（{sorted(chosen)}）、skipped {skipped}")
sys.exit(0 if ok else 1)
PY
[ -f "$T/checked.json" ] || { echo "NG: checked.json が無い（2回目か機械チェックまで進んでいない）"; fail=1; }
[ "$fail" = 0 ] && echo "test_drafts: OK" || { echo "test_drafts: NG"; exit 1; }
