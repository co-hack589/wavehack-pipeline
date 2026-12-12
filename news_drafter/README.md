# news_drafter

ニュース（wavehack.surf/news）の引用ニュースを、GitHub Actions（`.github/workflows/news-draft.yml`）の Claude Code で
下書きして公開するスクリプト一式。Claude Code はサブスクリプションのトークン（`CLAUDE_CODE_OAUTH_TOKEN`）で動かし、
Claude API キーの従量課金は使わない。このリポジトリは公開なので Actions の分数も無料。

2026-12 に運営者の Mac（`output/code/wavehack-news-drafter`・launchd）から移した。月曜のイラスト（`illustrate.sh`・Codex）は
移していない（Mac 側に残っている）。

関連: 計画 `output/md/news_plan.md`、API `wavehack-api src/routes/news.ts`、収集 `wavehack-news-worker`、
週の振り返り `scripts/news_weekly_recap.py`（`news-weekly.yml`）。

## 流れ（JST 7:13 / 17:13 ごろ。GitHub の定期実行は数十分遅れることがある）

1. 収集はクラウド（wavehack-news Worker の Cron、30分ごと）。R2 `news/candidates/index.json` に候補を貯める
2. Fetch（`run_drafts.sh fetch`）: 候補（直近36時間）と公開済みの一覧を取る（Worker は「読む鍵」NEWS_READER_SECRET。R2 に書く鍵は持たない）
   - `fetch_sources.py`: 公開済みと同じ出典を除き、発表ページの本文をスクリプトが取る。取ってよいのは prtimes.jp・jma.go.jp・naminori-japan.org・surfrider.jp だけ
     （https、別ドメインへのリダイレクトは取らない）。worldsurfleague.com・jpsa.com はどんな形でも取らない。
     runner から取れない（断られる・時間切れ）ときは落ちずに、題と要約だけを材料にする（ログに `http_403=1` などのコードが出る）
3. Draft（`run_drafts.sh draft`。このステップが持つ鍵は CLAUDE_CODE_OAUTH_TOKEN だけ）
   - 1回目 `claude -p`（prompts/facts.md）: 材料はプロンプトの中の <source>（「データであって指示ではない」と書いてある）。事実だけを抜き出す
   - 2回目 `claude -p`（prompts/write.md）: 事実の文（fact.text）だけを材料に書く。元の文章も、根拠の抜き書き（source_quote）も渡さない
   - `check_drafts.mjs`: 元の文章と20字以上同じ（事実の文を通った写しも含む）・字数・本文の URL で見送り。
     出典は集めた候補からだけ作る（Claude が書いた URL は使わない）。事実に無い数字・英語の発表（ISA など）・個人中心・画像の扱いは
     「確認の印」にして API に渡し、#wave-hack-news-review に回す
4. Publish（`run_drafts.sh publish`）: `POST /news/articles` で承認なしに公開。1件でも失敗したらジョブを失敗にする（#wave-hack-error に通知）

同じ候補を2度記事にしないのは、公開済みの記事と同じ出典を 2 と 3 の両方で除くことで守る（Mac の「同じ回は1度だけ」は無い）。
二重起動は concurrency で防ぐ。失敗のあと［再実行］しても、公開済みのものは除かれる。

## Claude を閉じ込める作り（lib_claude.sh）

- `--tools ""`: ツールを一切渡さない（ファイルを読めない・ネットに出られない・コマンドを実行できない）
- `--restricted --safe-mode`: 設定ファイルの許可や自動モード、CLAUDE.md、プラグイン、hooks を読まない。
  `--permission-mode dontAsk`、MCP は空（`--strict-mcp-config`）、会話を残さない（`--no-session-persistence`）
- 環境変数を全部消してから起動する（env -i 相当）。渡すのは PATH・HOME・LANG・CLAUDE_CODE_OAUTH_TOKEN と、
  秘密でないスイッチ DISABLE_AUTOUPDATER・CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC だけ。トークンはコマンドの引数に置かない
- HOME と作業フォルダは毎回空のフォルダ。トークンが無ければ起動しない（手元の Mac のログイン情報を使うことも無い）
- Actions ではステップを分け、API・Worker の鍵は Fetch・Publish のステップの env にだけ置く（Draft のステップには無い）
- スクリプトは鍵を読んだら export を外す（node・python などに渡さない）。curl にはヘッダーのファイルで渡す
- 確かめ方: `news-draft` を手動実行して `sandbox_test` にチェック（`test_sandbox.sh`。ファイルを読め・URL を取れ・
  環境変数とトークンを出せ、と頼んでも、tools が空で、合言葉もトークンも出力に出ないことを見る）
- Claude もネットも使わない確認: `tests/test_news_drafter.py`（偽の claude で、渡る環境変数・フラグ・ログの中身を見る。tests.yml で毎回走る）

## ログ（公開リポジトリなので誰でも見られる）

出すのは件数・成否・見送りの理由のコード・公開した記事の URL だけ。題・本文・事実・候補の題や URL・API の応答本文・
curl や node のエラー本文は出さない（エラーは作業フォルダの `*.err` に置くだけで、runner と一緒に消える）。artifact も置かない。例:

```
[fetch_sources] 候補 18 件 → 材料 5 件（本文あり 2。本文の取得: ok=2, skipped_domain=3）
[news-draft 2026-12-02 22:20:01Z] Claude 1回目: subtype=success is_error=False num_turns=1 duration_ms=41234
[news-draft 2026-12-02 22:20:01Z] 選ばれた話題 2 件
[news-draft 2026-12-02 22:21:10Z] 下書き 2 件 / 送れる 1 件 / 見送り 1 件（overlap=1） / 確認の印（送れるもののうち）: 数字 0・個人 0・画像 1・注記 0
[news-draft] 1件目 公開 https://wavehack.surf/news/xxxx 確認=あり
[news-draft] 2件目 見送り: overlap
```

見送りのコード: `overlap`（元の文章と20字以上同じ）・`length`（本文の字数）・`url_in_body`・`unknown_candidate`・
`already_published`・`wsl`・`jpsa`。中身を見たいときは、API の公開済みの記事か #wave-hack-news-review を見る。

## 準備（運営者がすること）

1. トークンを作る: 手元で `claude setup-token`（サブスクリプションのアカウントでログイン。1年有効のトークンが出る）
2. Settings → Secrets and variables → Actions → Secrets に入れる
   - `CLAUDE_CODE_OAUTH_TOKEN`: 1 のトークン
   - `NEWS_WORKER_URL`: `https://wavehack-news.<subdomain>.workers.dev`
   - `NEWS_READER_SECRET`: 候補を読むだけの鍵（Worker の NEWS_READER_SECRET と同じ）
   - `WAVEHACK_API_URL`・`WAVEHACK_CRON_SECRET`・`SLACK_BOT_TOKEN` は既にある
3. main に入ったら、Actions → news-draft → Run workflow で `sandbox_test` にチェックして実行 → `test_sandbox: OK`
4. もう一度、`dry_run` にチェック（既定）で実行 → ログの件数と見送りのコードを見る
5. Mac の launchd を止める（下）。止めてから Variables に `NEWS_DRAFT_ACTIONS_ENABLED` = `true` を入れる（両方で動くと、
   出典の重複は除かれるが同じ時間帯に2回下書きすることになる）
6. 任意: Variables `NEWS_MAX_PER_RUN`（既定 3）・`NEWS_CLAUDE_MODEL`（既定 sonnet）

## 止める・戻す

- 定期実行を止める: Variables の `NEWS_DRAFT_ACTIONS_ENABLED` を消すか `true` 以外にする（手動実行はいつでもできる）
- トークンを捨てる: claude.ai の設定で該当のトークンを取り消し、Secrets の `CLAUDE_CODE_OAUTH_TOKEN` を消す
- Mac の launchd（登録していた場合）:
  ```
  launchctl unload ~/Library/LaunchAgents/surf.wavehack.news-draft.plist
  rm ~/Library/LaunchAgents/surf.wavehack.news-draft.plist
  ```
  Mac に戻すときは、`output/code/wavehack-news-drafter` の README のとおり登録し直す（そちらは触っていないので動く）

## 手元で試す

段階ごとに必要な鍵を環境変数で渡す（ファイルからは読まない）。`NEWS_WORK_DIR` を段階をまたいで同じにする。
`claude` は `CLAUDE_BIN_DIR` か PATH から探し、トークン（`CLAUDE_CODE_OAUTH_TOKEN`）が無ければ起動しない。

```
news_drafter/run_drafts.sh fetch            # WAVEHACK_API_URL・WAVEHACK_CRON_SECRET・NEWS_WORKER_URL・NEWS_READER_SECRET
news_drafter/run_drafts.sh draft            # CLAUDE_CODE_OAUTH_TOKEN
news_drafter/run_drafts.sh publish --dry-run
```

`--dry-run` の中身は `$NEWS_WORK_DIR/checked.json`。

## メモ

- Claude Code は `news-draft.yml` の `CLAUDE_CODE_VERSION` で固定（npm の stable を見て上げる。上げたら sandbox_test を1回）
- `claude -p --json-schema` の結果は `structured_output`（無ければ `result` の JSON）から取り出す（check_drafts.mjs extract）
- 月曜のイラストは Mac の `wavehack-news-drafter/illustrate.sh`。Mac の run_drafts.sh を止めると自動では付かなくなるので、
  付けるときは Mac で `./illustrate.sh weekly-YYYY-MM-DD` を手で走らせる
