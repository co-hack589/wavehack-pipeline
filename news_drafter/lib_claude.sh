# shellcheck shell=bash
# ==========================================================================
#  Claude Code の起動（run_drafts.sh と test_sandbox.sh で共用）
#
#  - ツールなし（--tools ""）: ファイルを読めない・ネットに出られない・コマンドを実行できない
#  - 利用者・プロジェクトの設定を読まない（--restricted --safe-mode）: settings.json の許可・自動モード・
#    CLAUDE.md・プラグイン・hooks を使わない。MCP は空（--strict-mcp-config）。--permission-mode dontAsk（聞かずに断る）
#  - 環境変数は PATH・HOME・LANG・CLAUDE_CODE_OAUTH_TOKEN と、秘密でない2つのスイッチ
#    （DISABLE_AUTOUPDATER・CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC）だけ。ほかは全部消してから起動する（env -i 相当）。
#    トークンはコマンドの引数に置かない（ps に出さない）。サブシェルで export し直してから exec する
#  - HOME は毎回空のフォルダ（~/.claude の設定・ログイン情報を使わない。トークンが無ければ起動しない）
#  - 作業フォルダも毎回空のフォルダ。会話を残さない（--no-session-persistence）
#
#  使う環境変数
#    CLAUDE_CODE_OAUTH_TOKEN  `claude setup-token` で作ったサブスクリプションのトークン（API キーの従量課金は使わない）
#    CLAUDE_BIN_DIR           claude のあるフォルダ（無ければ PATH の claude）
#    NEWS_CLAUDE_MODEL        既定 sonnet
# ==========================================================================

_claude_bin_dir() {
  if [ -n "${CLAUDE_BIN_DIR:-}" ] && [ -x "$CLAUDE_BIN_DIR/claude" ]; then
    printf '%s' "$CLAUDE_BIN_DIR"
  elif command -v claude > /dev/null 2>&1; then
    dirname "$(command -v claude)"
  else
    return 1
  fi
}

# トークンを読んで、このシェルの環境変数からは外す（node・python などほかの子プロセスに渡さない）
claude_take_token() {
  _NEWS_CLAUDE_TOKEN="${CLAUDE_CODE_OAUTH_TOKEN:-}"
  export -n CLAUDE_CODE_OAUTH_TOKEN 2> /dev/null || true
  unset CLAUDE_CODE_OAUTH_TOKEN
  if [ -z "$_NEWS_CLAUDE_TOKEN" ]; then
    echo "[claude] CLAUDE_CODE_OAUTH_TOKEN がありません（Secrets に入れてください）" >&2
    return 1
  fi
}

# 閉じ込めた claude を起動する。$1=標準出力の行き先 $2=標準エラーの行き先 残り=claude に渡す引数（-p などの後）
#   標準入力は _NEWS_CLAUDE_IN（呼ぶ側の local。無ければ /dev/null）。run_claude はプロンプトをここから渡す
claude_sandboxed() {
  local out="$1" err="$2" in="${_NEWS_CLAUDE_IN:-/dev/null}" bindir box home rc
  shift 2
  case "$in" in /*) ;; *) in="$PWD/$in" ;; esac # 下で空のフォルダに cd するので絶対パスにしておく
  [ -n "${_NEWS_CLAUDE_TOKEN:-}" ] || { echo "[claude] トークンが読み込まれていません" >&2; return 1; }
  bindir="$(_claude_bin_dir)" || { echo "[claude] claude が見つかりません（CLAUDE_BIN_DIR）" >&2; return 1; }
  box="$(mktemp -d)"
  home="$(mktemp -d)"
  (
    cd "$box" || exit 1
    tok="$_NEWS_CLAUDE_TOKEN"
    # env -i 相当: 環境変数を全部消してから、決めたものだけを入れる
    for v in $(compgen -e); do unset "$v" 2> /dev/null || true; done
    export PATH="$bindir:/usr/bin:/bin" HOME="$home" LANG="C.UTF-8"
    export DISABLE_AUTOUPDATER=1 CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
    export CLAUDE_CODE_OAUTH_TOKEN="$tok"
    unset tok
    exec "$bindir/claude" -p --restricted --safe-mode --tools "" --permission-mode dontAsk \
      --strict-mcp-config --mcp-config '{"mcpServers":{}}' --no-session-persistence "$@" \
      < "$in" > "$out" 2> "$err"
  )
  rc=$?
  rm -rf "$box" "$home"
  return $rc
}

# run_claude <プロンプトのファイル> <JSON スキーマのファイル（空なら付けない）> <出力> [model]
#   標準エラーは <出力>.err に置く（ログには出さない。元の文章やモデルの出力が混じることがあるため）
#   プロンプトは引数ではなく標準入力で渡す。Linux は引数1つが 128KiB（MAX_ARG_STRLEN）までで、材料が多いと
#   起動できなくなるため。また "$(cat …)" は NUL を黙って落とす（bash の warning が出る）ので使わない
run_claude() {
  local schema=() _NEWS_CLAUDE_IN="$1"
  [ -n "$2" ] && schema=(--json-schema "$(cat "$2")")
  claude_sandboxed "$3" "$3.err" --model "${4:-${NEWS_CLAUDE_MODEL:-sonnet}}" --output-format json \
    "${schema[@]}"
}

# claude -p --output-format json の結果から、ログに出してよいもの（成否のコード・ターン数・所要時間）だけを1行にする
claude_status_line() {
  python3 - "$1" << 'PY' 2> /dev/null || echo "結果を読めない"
import json, sys
try:
    d = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    print("結果が JSON ではない")
    raise SystemExit(0)
keys = ("subtype", "is_error", "num_turns", "duration_ms", "api_error_status")
line = " ".join(f"{k}={d.get(k)}" for k in keys if k in d)
# 読んだ量・書いた量（トークン数。中身は出さない）。0件のときに「材料が届いていたか」を見分ける手がかり
u = d.get("usage") or {}
if isinstance(u, dict) and u:
    tin = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    line += f" in_tokens={tin} out_tokens={u.get('output_tokens')}"
line += f" structured={'yes' if isinstance(d.get('structured_output'), dict) else 'no'}"
print(line)
PY
}
