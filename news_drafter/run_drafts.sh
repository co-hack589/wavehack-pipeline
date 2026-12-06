#!/bin/bash
# ==========================================================================
#  ニュースの下書き → 機械チェック → 公開（GitHub Actions の news-draft.yml から。JST 7:13 / 17:13 ごろ）
#
#  Claude Code（claude -p。CLAUDE_CODE_OAUTH_TOKEN＝サブスクリプションで動かし、API キーの従量課金は使わない）で
#    1回目: 公式発表から「事実」だけを抜き出す（prompts/facts.md。発表の文章を見るのはここだけ）
#    2回目: 事実の文だけを材料に記事を書く（prompts/write.md。元の文章も根拠の抜き書きも渡さない）
#  → check_drafts.mjs（元の文章との20字以上の一致・字数・数字・英語の発表は確認へ）
#  → POST /news/articles（承認なしで公開。確認が要るものは API が #wave-hack-news-review に回す）
#  月曜のイラスト（illustrate.sh・Codex）はここでは扱わない（運営者の Mac の wavehack-news-drafter に残っている）。
#
#  段階ごとに分け、各段階は自分の要る鍵だけを環境変数で受け取る（Actions でもステップを分けて、鍵はそのステップの env にだけ置く）
#    fetch   : WAVEHACK_API_URL / WAVEHACK_CRON_SECRET（公開済みの一覧）・NEWS_WORKER_URL / NEWS_READER_SECRET（候補を読むだけの鍵）
#              → 候補と公開済みを取り、fetch_sources.py が発表ページの本文を取る（決めたドメインだけ）
#    draft   : CLAUDE_CODE_OAUTH_TOKEN だけ → Claude 2回 → 機械チェック（checked.json）
#    publish : WAVEHACK_API_URL / WAVEHACK_CRON_SECRET → 通ったものを POST
#    all     : 3つを続けて（手元で試すとき。--dry-run なら publish の代わりに件数だけ出す）
#
#  安全のための作り
#    - Claude にはツールを一切渡さない（--tools ""）。材料はプロンプトの中に「データ」として入れる。起動は lib_claude.sh
#      （--restricted --safe-mode・MCP なし・会話を残さない・空のフォルダと空の HOME・環境変数は PATH/HOME/LANG とトークンだけ）
#    - 秘密の値は環境変数で受け取り、読んだら export を外す（子プロセスに渡さない）。curl にはヘッダーのファイルで渡す（ps に出さない）
#    - 公開リポジトリの Actions のログは誰でも見られるので、ログに出すのは件数・成否・理由のコード・公開した記事の URL だけ。
#      題・本文・事実・候補の題や URL・API の応答本文・curl や node のエラー本文は出さない（エラーは WORK の *.err に置くだけ）
#    - set -x は使わない
#
#  同じ候補を2度記事にしないのは、公開済みの一覧（GET /news/articles）と同じ出典を fetch_sources.py と
#  check_drafts.mjs の両方で除くことで守る。二重起動は Actions の concurrency で防ぐ。
#
#  使い方:
#    news_drafter/run_drafts.sh fetch|draft|publish|all [--dry-run]
#    NEWS_WORK_DIR   作業フォルダ（段階をまたいで同じものを使う。既定 $RUNNER_TEMP/wavehack-news）
#    NEWS_MAX_PER_RUN（既定 3）/ NEWS_CLAUDE_MODEL（既定 sonnet）/ CLAUDE_BIN_DIR（claude のあるフォルダ）
# ==========================================================================
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
CMD="${1:-}"
DRY=0
for a in "${@:2}"; do
  case "$a" in
    --dry-run) DRY=1 ;;
    *) echo "unknown option: $a" >&2; exit 2 ;;
  esac
done

WORK="${NEWS_WORK_DIR:-${RUNNER_TEMP:-${TMPDIR:-/tmp}}/wavehack-news}"
umask 077
mkdir -p "$WORK"
log() { echo "[news-draft $(date -u '+%F %TZ')] $*"; }
HDR="$(mktemp -d)" # 鍵を curl・python に渡すヘッダーのファイル（終わったら消す）
trap 'rm -rf "$HDR"' EXIT

# コマンドを、標準エラーを WORK/<名前>.err に置いて動かす（ログに本文が漏れないように）。失敗したら名前と終了コードだけ出す
quiet() {
  local name="$1" rc=0
  shift
  "$@" 2> "$WORK/$name.err" || rc=$?
  if [ "$rc" != 0 ]; then log "失敗: $name（終了コード $rc）"; fi
  return "$rc"
}

# 秘密を読んで export を外す（このシェルの中だけの変数にする）
take_secret() {
  local name="$1" val
  val="${!name:-}"
  export -n "$name" 2> /dev/null || true
  if [ -z "$val" ]; then log "$name がありません（Secrets を確認）"; return 1; fi
  printf -v "$name" '%s' "$val"
}

# GET して JSON をファイルに置く。ログには HTTP の番号だけ
get_json() { # $1=名前 $2=ヘッダーのファイル $3=URL $4=出力 $5=タイムアウト秒
  local code
  code="$(curl -sS --max-time "$5" -H @"$2" -o "$4" -w '%{http_code}' "$3" 2> "$WORK/$1.err")" || true
  if [ "$code" != 200 ]; then
    log "失敗: $1 の取得（HTTP ${code:-なし}）"
    return 1
  fi
}

do_fetch() {
  take_secret WAVEHACK_API_URL
  take_secret WAVEHACK_CRON_SECRET
  take_secret NEWS_WORKER_URL
  take_secret NEWS_READER_SECRET
  printf 'authorization: Bearer %s\n' "$NEWS_READER_SECRET" > "$HDR/reader"
  printf 'authorization: Bearer %s\n' "$WAVEHACK_CRON_SECRET" > "$HDR/api_header"

  rm -f "$WORK"/*.json "$WORK"/*.md "$WORK"/*.err
  get_json candidates "$HDR/reader" "${NEWS_WORKER_URL%/}/internal/news/candidates?hours=36" "$WORK/candidates.json" 30
  get_json published "$HDR/api_header" "${WAVEHACK_API_URL%/}/news/articles?limit=100" "$WORK/published.json" 90
  quiet fetch_sources python3 "$HERE/fetch_sources.py" "$WORK/candidates.json" "$WORK/published.json" "$WORK/materials.json" --max 12
}

# facts.json の skipped を理由のコードごとの件数にする（候補の題・URL は出さない）
skipped_summary() {
  python3 - "$1" << 'PY' 2> /dev/null || echo "読めない"
import json, sys
sk = json.load(open(sys.argv[1], encoding="utf-8")).get("skipped") or []
c = {}
for x in sk:
    r = x.get("reason") if isinstance(x, dict) else None
    r = r if isinstance(r, str) and r.isascii() and r.replace("_", "").isalnum() and len(r) <= 20 else "invalid"
    c[r] = c.get(r, 0) + 1
print(", ".join(f"{k}={v}" for k, v in sorted(c.items())) or "なし")
PY
}

n_materials() {
  python3 -c 'import json,sys; print(len(json.load(open(sys.argv[1]))["candidates"]))' "$WORK/materials.json"
}

do_draft() {
  # shellcheck source=lib_claude.sh
  . "$HERE/lib_claude.sh"
  claude_take_token
  rm -f "$WORK/checked.json"
  [ -f "$WORK/materials.json" ] || { log "materials.json がありません（先に fetch）"; return 1; }
  local n max
  n="$(n_materials)"
  if [ "$n" = 0 ]; then
    log "材料なし"
    return 0
  fi
  max="${NEWS_MAX_PER_RUN:-3}"

  log "1回目: 事実の抜き出し（材料 $n 件・多くても $max 件）"
  quiet facts_prompt python3 - "$HERE/prompts/facts.md" "$WORK/materials.json" "$max" > "$WORK/facts_prompt.md" << 'PY'
import json, sys
tpl, mats, mx = open(sys.argv[1], encoding="utf-8").read(), json.load(open(sys.argv[2], encoding="utf-8")), sys.argv[3]
blocks = []
for c in mats["candidates"]:
    blocks.append(f'<source id="{c["id"]}" feed="{c["feed"]}" lang="{c["lang"]}">\n'
                  f'発表元: {c["publisher"]}\n題: {c["title"]}\n日時: {c["published_at"]}\nURL: {c["url"]}\n'
                  f'要約: {c["summary"]}\n本文:\n{c["page_text"] or "（本文は取得できず。題と要約だけを使う）"}\n</source>')
print(tpl.replace("{{MAX}}", mx).replace("{{SOURCES}}", "\n\n".join(blocks)))
PY
  if ! run_claude "$WORK/facts_prompt.md" "$HERE/schemas/facts.schema.json" "$WORK/facts_raw.json"; then
    log "失敗: Claude 1回目（$(claude_status_line "$WORK/facts_raw.json")）"
    return 1
  fi
  log "Claude 1回目: $(claude_status_line "$WORK/facts_raw.json")"
  quiet facts_extract node "$HERE/check_drafts.mjs" extract "$WORK/facts_raw.json" > "$WORK/facts.json"
  local n_topics
  n_topics="$(python3 -c 'import json,sys; print(len(json.load(open(sys.argv[1])).get("topics", [])))' "$WORK/facts.json")"
  log "選ばれた話題 $n_topics 件（選ばなかった理由: $(skipped_summary "$WORK/facts.json")）"
  if [ "$n_topics" = 0 ]; then
    # 材料があるのに0件。理由のコードと、読んだトークン数（上の Claude 1回目の行の in_tokens）で「本当に該当なし」かを見分ける
    echo "::warning title=news-draft::材料 $n 件から話題が0件（理由のコードはログの「選ばなかった理由」）"
    return 0
  fi

  log "2回目: 事実の文だけから記事を書く（元の文章・根拠の抜き書きは渡さない）"
  quiet write_prompt python3 - "$HERE/prompts/write.md" "$WORK/facts.json" > "$WORK/write_prompt.md" << 'PY'
import json, sys
tpl, facts = open(sys.argv[1], encoding="utf-8").read(), json.load(open(sys.argv[2], encoding="utf-8"))
topics = [{"candidate_ids": t.get("candidate_ids", []), "section": t.get("section"), "org_name": t.get("org_name"),
           "event": t.get("event"), "unknowns": t.get("unknowns", []),
           "facts": [{"no": i, "text": f["text"], "japan": f.get("japan", False)} for i, f in enumerate(t.get("facts", []))],
           "person_centric": t.get("person_centric", False), "image_needs_check": t.get("image_needs_check", False)}
          for t in facts.get("topics", [])]
print(tpl.replace("{{FACTS}}", json.dumps({"topics": topics}, ensure_ascii=False, indent=1)))
PY
  if ! run_claude "$WORK/write_prompt.md" "$HERE/schemas/drafts.schema.json" "$WORK/drafts_raw.json"; then
    log "失敗: Claude 2回目（$(claude_status_line "$WORK/drafts_raw.json")）"
    return 1
  fi
  log "Claude 2回目: $(claude_status_line "$WORK/drafts_raw.json")"
  quiet drafts_extract node "$HERE/check_drafts.mjs" extract "$WORK/drafts_raw.json" > "$WORK/drafts.json"

  log "機械チェック"
  quiet check node "$HERE/check_drafts.mjs" check "$WORK/drafts.json" "$WORK/materials.json" "$WORK/facts.json" "$WORK/published.json" > "$WORK/checked.json"
  log "$(node "$HERE/check_drafts.mjs" summary "$WORK/checked.json")"
}

do_publish() {
  if [ ! -f "$WORK/checked.json" ]; then
    log "送る下書きなし"
    return 0
  fi
  if [ "$DRY" = 1 ]; then
    log "--dry-run: 送らずに終わります（$(node "$HERE/check_drafts.mjs" summary "$WORK/checked.json")）"
    return 0
  fi
  take_secret WAVEHACK_API_URL
  take_secret WAVEHACK_CRON_SECRET
  printf 'Bearer %s' "$WAVEHACK_CRON_SECRET" > "$HDR/api_auth"
  # 失敗は HTTP の番号か例外の種類だけ（応答の本文は出さない）。1件でも失敗したら終了コード 1（Slack に通知される）
  quiet publish python3 - "$WORK/checked.json" "$HDR/api_auth" "$WAVEHACK_API_URL" << 'PY'
import json, sys, urllib.request, urllib.error
checked, hdr_file, api = sys.argv[1], sys.argv[2], sys.argv[3].rstrip("/")
auth = open(hdr_file).read().strip()
failed = 0
for i, d in enumerate(json.load(open(checked, encoding="utf-8"))["drafts"], 1):
    if not d["ok"]:
        print(f"[news-draft] {i}件目 見送り: {','.join(d.get('fail_codes') or ['unknown'])}")
        continue
    req = urllib.request.Request(api + "/news/articles", method="POST",
                                 headers={"authorization": auth, "content-type": "application/json"},
                                 data=json.dumps({"article": d["article"], "checks": d["checks"]}, ensure_ascii=False).encode())
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            res = json.loads(r.read())
        print(f"[news-draft] {i}件目 公開 {res.get('url')} 確認={'あり' if res.get('review') else 'なし'}")
    except urllib.error.HTTPError as e:
        failed += 1
        print(f"[news-draft] {i}件目 失敗: HTTP {e.code}")
    except Exception as e:  # noqa: BLE001 — 種類だけ出す
        failed += 1
        print(f"[news-draft] {i}件目 失敗: {type(e).__name__}")
sys.exit(1 if failed else 0)
PY
}

case "$CMD" in
  fetch) do_fetch ;;
  draft) do_draft ;;
  publish) do_publish ;;
  all)
    do_fetch
    do_draft
    do_publish
    ;;
  *)
    echo "使い方: $0 fetch|draft|publish|all [--dry-run]" >&2
    exit 2
    ;;
esac
log "終わり（${CMD}）"
