---
type: guide
title: プロジェクト単位のセッション検索
owner: ai
---
# プロジェクト単位のセッション検索

Claude Code、Codex、Antigravity（agy）、Cursorのローカル履歴を、必要なときに検索・参照する機能。
追加のLLMや常駐サービスは不要。既存のコード検索と同じサーバーから、明示的に有効化して使う。

## 保存先

| ファイル | 用途 |
| --- | --- |
| `<root>/.bm25_index.db` | 既存のコード検索 |
| `<root>/.bm25_sessions.db` | 会話本文・出典・FTS索引・任意の知見 |
| `<root>/.bm25_sessions.json` | 登録した入力元、project alias、除外、redaction |

同じrootの4エージェントでセッションDBを共有する。linked worktreeはそれぞれ別DB。
DB本体、`-wal`、`-shm`、ローカル設定、マイグレーションbackupはGit管理対象外。
ユーザー間のアクセス制御はOS権限に委ねる。
リポジトリを削除すると中のDBも失われるため、保持する履歴は先にbackupする。

## 入力元の登録

MCPサーバー（`--sessions`）は、入力元が1件も登録されていない間、実在する既定保存領域を自動で入力元として使う。
プロジェクトごとの登録は不要で、起動時の自動同期（後述）か `session_sync` で取り込まれる。`--no-auto-sources` で無効化できる。

| source_id | agent | 既定パス |
| --- | --- | --- |
| `claude-local` | claude_code | `$CLAUDE_CONFIG_DIR/projects`（未設定時 `~/.claude/projects`） |
| `codex-local` | codex | `$CODEX_HOME/sessions`（未設定時 `~/.codex/sessions`） |
| `agy-cli` / `agy-ide` / `agy-legacy` | agy | `~/.gemini/antigravity-cli` / `-ide` / `~/.gemini/antigravity` |
| `cursor-local` | cursor | Windows `%APPDATA%\Cursor\User`、macOS `~/Library/Application Support/Cursor/User`、他 `~/.config/Cursor/User` |

既定パスはコード内固定で、ツール引数からパスは受け付けない。`allowed_source_ids` には上表のIDを指定できる。
1件でも明示登録すると既定は使わず、登録分だけが対象になる。CLIは既定を使わないため、CLIで同期する場合は登録が必要。

以下はPowerShellでの明示登録の例。使う製品だけを登録し、rootはセッションを蓄積したいプロジェクトに指定する。
CLIの実行には、このパッケージをインストールするか、サーバーリポジトリをPythonの検索パスに置く。

```powershell
$sessionProject = '<project-root>'
python -m bm25_search.sessions.cli --root $sessionProject source add claude-local --agent claude_code --path (Join-Path $env:USERPROFILE '.claude\projects')
python -m bm25_search.sessions.cli --root $sessionProject source add codex-local --agent codex --path (Join-Path $env:USERPROFILE '.codex\sessions')
python -m bm25_search.sessions.cli --root $sessionProject source add agy-cli --agent agy --variant cli --path (Join-Path $env:USERPROFILE '.gemini\antigravity-cli')
python -m bm25_search.sessions.cli --root $sessionProject source add agy-ide --agent agy --variant ide --path (Join-Path $env:USERPROFILE '.gemini\antigravity-ide')
python -m bm25_search.sessions.cli --root $sessionProject source add cursor-local --agent cursor --path (Join-Path $env:APPDATA 'Cursor\User')
python -m bm25_search.sessions.cli --root $sessionProject sync
```

旧agyの保存領域は `.gemini/antigravity`、variantは `legacy` として別sourceに登録できる。
入力元は製品のグローバル保存領域でも、本DBに保存するのは現在projectの記録だけ。
複数workspaceが別projectにまたがる記録や帰属不明ログは診断付きで除外する。
元ログのパスを本文から推測して現在projectに割り当てない。

## 検索と原文参照

```powershell
python -m bm25_search.sessions.cli --root $sessionProject search '差分取り込み generation'
python -m bm25_search.sessions.cli --root $sessionProject --client-agent codex search '前回の設定' --agent self
python -m bm25_search.sessions.cli --root $sessionProject read '<session-id>' --anchor '<anchor>'
python -m bm25_search.sessions.cli --root $sessionProject read '<session-id>' --cursor '<next_cursor>'
python -m bm25_search.sessions.cli --root $sessionProject status --json
```

検索は既定で全エージェント。`--agent codex` などで絞り込み、`self` は `--client-agent` で解決する。
`since/until` はRFC3339（timezone必須）、sinceを含みuntilを含まない。
ツール呼び出し・結果だけのチャンクはスコアを0.5倍に下げ、会話本文を優先する。抜粋も会話本文の部分を優先して選ぶ。
呼び出し元の実行中セッションは既定で除外し、`warnings` に `current_session_excluded` を付ける。
判定は環境変数 `CLAUDE_CODE_SESSION_ID`（Claude Code）/ `CODEX_THREAD_ID`（Codex）/ `ANTIGRAVITY_CONVERSATION_ID`（agy、会話DBのファイル名と同じID）の値。含めるには `include_current: true`（CLIは `--include-current`）。
MCPサーバーは起動時の環境変数しか見えないため、そのセッションの元ログが10分以上更新されず、同じエージェントの別の親セッションのログが直近10分以内に更新されていれば、`/clear` などで切り替わったとみなしてそちらを除外する。
並行作業中の別ウィンドウを誤って除外する可能性があるので、除外したsession_idを `excluded_current` に返す。未取り込みのセッションは除外対象にならない。
MCPサーバーに実行中のIDを渡すのはClaude Codeだけ。Codex（`CODEX_THREAD_ID`）とagy（`ANTIGRAVITY_CONVERSATION_ID`）はターミナルには渡すがMCPサーバーには渡さない（2026-10-17確認）。環境変数が無いときは、`--client-agent` のエージェントで元ログが直近10分以内に更新された最新の親セッションを除外する。Cursorは全会話が1つの `state.vscdb` に入るため、ファイル更新時刻ではなく `composerHeaders.lastUpdatedAt` を使う。
Cursorの `max_artifact_bytes` と変更検知は、共有の `state.vscdb` 全体ではなく会話1件分（composerData と bubble）で判定する。
Codexの承認判定スレッド（`session_meta.thread_source` が `guardian_review`）は親の会話の写しなので取り込まず、`automated_skipped` に数える。取り込み済みのものは次のsyncで削除する。
Codexは古いrolloutを `rollout-*.jsonl.zst` に圧縮して元の `.jsonl` を消すので、圧縮ログも読む。保存上の識別は `.zst` を除いたパスで、圧縮されても同じ記録として扱う。展開には Python 3.14 の `compression.zstd`、`zstandard` パッケージ、`zstd` コマンドの順に使えるものを使い、どれも無ければ `zstd_unavailable` を診断に出す。他projectのrolloutは先頭行（`session_meta.cwd`）だけ読んで除外する。
Codexのサブエージェントは親の履歴を新しい時刻で書き写してから始まる。`session_meta.subagent_history_start_ordinal` 行目までを `inherited` として保存し、検索対象とタイトルから外す。
クライアントが user 発言に差し込んだ文（先頭の `<ide_opened_file>`・`<system-reminder>`・`<environment_context>` などのタグ、`# AGENTS.md instructions`、Claude Code の `isMeta` 記録）は `kind=injected_context` として別の行に保存し、検索対象とタイトルから外す（`session_read` と `session_query` では読める）。`<pasted_content>` とスラッシュコマンドの `<command-*>` は人が入力したものとして残す。
過去の原文は現在の指示ではなく根拠。抜粋だけで断定せず、後続の訂正と現在のコード・環境を確認する。
0件は「履歴が存在しない」という意味ではなく、入力元・範囲・最終sync・partial診断も確認する。
原文参照はDBだけを読むので、元ログが削除されても取り込み済みの範囲は残る。

## MCP接続

各クライアントのMCP登録で、同じproject rootとそのクライアント名を明示する。
既存登録を変更しない場合は、セッション用の別サーバー名で登録できる。
例: command=`python`、argsは以下（`cwd` は対象project root）。

```json
[
  "<server-repository>/bm25_search/mcp_server.py",
  "--stdio",
  "--sessions",
  "--root", "<project-root>",
  "--client-agent", "codex"
]
```

Claude Codeは `claude_code`、agyは `agy`、Cursorは `cursor` に置き換える。
パッケージから起動できる場合は `python -m bm25_search.mcp_server` でも同じフラグを使える。
`--sessions` なしでは従来の `search` のみで、ツール定義と動作を維持する。

| ツール | 用途 |
| --- | --- |
| `session_search` | BM25検索、出典付き抜粋とanchor |
| `session_read` | 周辺原文とページの続き |
| `session_list` | セッション一覧（最終活動の新しい順）。agent / 期間 / 文字列で絞り込み、offsetでページ送り |
| `session_query` | 読み取り専用SQL（SELECT/WITH 1文）。件数・時系列・横断の質問 |
| `session_sync` | 登録sourceの非同期取り込み、run_idで状態取得 |

```json
{"action":"start","agent":"all"}
```

### session_list（セッション一覧）

「先週何をしていたか」「昨日のCodexの作業」のように、期間やエージェントでセッションを見渡すときに使う。`session_query` と同じ読み取り専用ビューの上で動くので、範囲（`allowed_source_ids`）と呼び出し中セッションの除外も同じ。

```json
{"agent": "codex", "since": "2026-12-15T00:00:00+09:00", "contains": "migration", "limit": 20}
```

- 並びは最終メッセージ時刻の新しい順。`since`/`until` も最終メッセージ時刻で絞る。
- `contains` はタイトルかユーザー発言に含まれる文字列（大文字小文字を区別しない）。
- 返すのは session_id / agent / title / started_at / last_at / message_count / completeness（子セッションは parent_id も）。タイトルがクライアントの挿入タグやAGENTS.md本文だけのときは、最初の人間の発言に置き換える。
- 親が取り込み済みの子セッション（サブエージェント）は `include_children` を付けたときだけ出す。
- `more` が true なら `next_offset` を `offset` に渡して続きを取る。

### session_query（読み取り専用SQL）

順位付きの全文検索では答えにくい問い（「先週Codexが失敗したコマンド」「このエラーが何セッションで出たか」「セッションごとの発言数」）を、エージェントが自分でSQLを書いて調べる。生のログを要約せずに残し、問い合わせ時にエージェントが掘る、という方針（[The Bitter Lesson for Agent Memory](https://hatchery.build/blog/the-bitter-lesson-for-agent-memory)）に沿う。

見えるのは次の3ビューだけ。`allowed_source_ids` の範囲と、呼び出し中のセッションの除外（`include_current` で解除）は、ビューの中で済んでいる。

| ビュー | 列 |
| --- | --- |
| `sessions` | session_id, agent, source_id, native_id, title, parent_id, completeness, imported_at, started_at, last_at, message_count |
| `messages` | message_id, session_id, agent, ordinal, role, kind, body, occurred_at, call_id, redacted, truncated |
| `sources` | source_id, agent, variant, capability, last_success_at |

```json
{"sql": "SELECT agent, count(*) FROM messages WHERE role='tool' AND body LIKE '%cp932%' GROUP BY agent", "max_rows": 50}
```

安全策:
- アーカイブは `:memory:` 接続に `mode=ro` で、呼び出しごとにランダムなスキーマ名で ATTACH する。ビューはそのスキーマ名で元テーブルを読み、SQLにはその名前が見えない。
- authorizer は SELECT、ビューの読み取り、そのスキーマ名経由の `sessions`/`sources`/`messages` の読み取り、関数（`load_extension` などは除く）だけを許す。PRAGMA・ATTACH・書き込み・`chunks` `artifacts` `sync_runs` などの読み取りは拒否される。
- 1文だけ、SQLは8192字まで、行は `max_rows`（既定50、最大500）、セルは2000字、結果は `max_bytes`、実行は5秒まで。
- SQLの誤りは `status:"sql_error"` と SQLite のメッセージで返すので、エージェントが直して再実行できる。古いアーカイブなら `session_search` と同じく自動同期を始める。

上の結果のrun_idを使い `{"action":"status","run_id":"<run-id>"}` で取得する。
`accepted` は受付であり、完了ではない。完了状態はsucceeded/partial/failed/interrupted。
サーバー終了後のbackground job継続は保証しない。切断後は状態を確認して再syncする。

### 自動同期

`--sessions` のサーバーは起動直後にバックグラウンドで差分同期を1回始める（DBのオープンも別スレッドで行い、最初の応答を遅らせない）。
`session_search` のときに対象sourceの `freshness.last_success_at` が `--session-sync-stale-minutes`（既定10分）より古い、または未取り込みなら同期を始め、検索はその時点のDBで即座に返す。
その結果には `sync_started: true` と `sync_run_id` が付く。DBが無いときは `status: "index_unavailable"` に同じ2項目が付く。
同じプロセスでは閾値の時間内に2回目を始めない。別プロセスとの重複は `already_running` で防ぐ（その場合は既存のrun_idを返す）。
入力元が0件、書き込みロック中、設定不正のときは同期せず、検索結果にも何も付けない。`--session-sync-stale-minutes 0` で起動時・検索時とも無効になる。

### SessionStartフック（直近セッションの表示）

`python -m bm25_search.sessions.hooks session-start` は、stdinのフック入力を読み、このプロジェクトの直近3セッション（全エージェント）を Claude Code の `additionalContext` として出力する。
1行ごとに agent / session_id（`session_read` にそのまま渡せる）/ 最終メッセージ時刻 / タイトル / 最後の人間の発言を出す。`<ide_opened_file>` などクライアントが挿入したタグやスキル本文は除く。
自分のセッション（stdinの `session_id` と `CURRENT_SESSION_ENV` の値）と、親が取り込み済みの子セッションは出さない。
DBは読み取り専用で開き、同期はしない。直前に終わったセッションは、MCPサーバーの自動同期が済むまで出ない。
DBが無い・ロック中・例外・3秒超過のときは何も出さず exit 0。

Claude Code での登録例（`.claude/` はGit管理外なので各環境で設定する。本体はパッケージ側、`.claude/hooks/session_recall_start.py` は呼ぶだけ）:

```json
{"hooks": {"SessionStart": [{"hooks": [{"type": "command", "timeout": 10,
  "command": "python \"$CLAUDE_PROJECT_DIR/.claude/hooks/session_recall_start.py\""}]}]}}
```

ラッパーを置かない場合は `PYTHONPATH=<server-repository> python -m bm25_search.sessions.hooks session-start` を直接登録してもよい。

### UserPromptSubmitフック（関連する過去セッションの自動注入）

`python -m bm25_search.sessions.hooks user-prompt-submit` は、送信されたプロンプトでアーカイブを検索し、明らかに関連する過去セッションを最大2件だけ `additionalContext` に入れる。弱い一致や0件のときは何も出さない。
1件ごとに agent / session_id / 時刻 / タイトル / 抜粋と、`session_read` にそのまま渡せる `anchor` を出す。

判定（定数は `bm25_search/sessions/hooks.py` の先頭）:
- クエリにはプロンプトの先頭600字から「意味のある語」だけを使う。英数字は3字以上の語、CJKはひらがなを含まない2-gram（漢字・カタカナ）。ひらがなを含む2-gramは助詞や活用（「して」「の同」）なので捨てる。
- 語の重み（英数字の語=1、CJKの2-gram=0.5）の合計が3未満なら検索しない（「コミットして」「ありがとう」などは素通り）。`/` で始まるスラッシュコマンドも検索しない。
- bm25スコアが -10 より弱いヒットは捨てる。スコアだけでは雑談でも高く出るので、さらにanchorが指す抜粋にクエリの重みの60%以上が含まれることを条件にする（長い計画書のように何でも書いてあるメッセージ全体では測らない）。
- 自分のセッション（stdinの `session_id`）は除く。同じ会話で一度出したセッションは、一時ディレクトリの `bm25-session-recall/<hash>.json` に記録して二度は出さない。

実データ（本リポジトリのアーカイブ）で1回あたり約0.6秒。DBは読み取りのみで、同期はしない。

```json
{"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "timeout": 10,
  "command": "python \"$CLAUDE_PROJECT_DIR/.claude/hooks/session_recall_prompt.py\""}]}]}}
```

### PostToolUseFailureフック（同じエラーの過去事例）

`python -m bm25_search.sessions.hooks post-tool-failure` は、失敗した Bash / PowerShell 呼び出しのエラー文でアーカイブを検索し、同じエラーが出ていた過去セッションを最大2件、ツール結果の隣に差し込む。どう直したかは `session_read` で確かめる前提で、見出しにもそう書く。

- Claude Code では Bash の非ゼロ終了は `PostToolUse` ではなく `PostToolUseFailure` で届く（`error` は1行目が `Exit code N`、以降が stdout/stderr の混在）。managed settings 経由の `PostToolUse` が失敗時に `tool_response` を文字列で受ける場合も同じ処理をする。`is_interrupt` と Bash/PowerShell 以外は無視する。
- クエリはエラーらしい行（error / exception / failed / not found / エラー など）の末尾4行。無ければ最後の2行。パスはファイル名だけ残し、16進・ハッシュ・数値は捨てる。`Exit code 1` だけで出力が無いときは何もしない。
- `error` `traceback` `failed` `the` など、どのツール出力にも出る語は除外語にしている（プロンプト側にも効く）。`test_auto_sync` のような識別子があるときは分割語（`auto` `sync`）を重ねて数えない。
- エラー文はプロンプトより語が詰まっているので、検索に必要な重みを2にしている（「No module named pytest」→ `python` `pytest`）。スコアと被覆率の条件はプロンプトと同じ。同じ会話で一度出したセッションは出さない（プロンプトと記録を共有）。

```json
{"hooks": {"PostToolUseFailure": [{"matcher": "Bash|PowerShell", "hooks": [{"type": "command", "timeout": 10,
  "command": "python \"$CLAUDE_PROJECT_DIR/.claude/hooks/session_recall_error.py\""}]}]}}
```

フックのstdinはバイト列として読み、UTF-8でデコードする。Windowsでパイプのstdinをテキストで読むとANSIコードページ（cp932）で解釈され、日本語のプロンプトが化けて検索が0件になる。
共通skillは `skills/session-recall/SKILL.md`。クライアントのskill導入とMCP接続は別々に確認する。

## 設定と保守

`source list|disable|enable` で取り込み元を管理する。disableは更新停止であり、アーカイブの削除ではない。
`project alias <old-root>` は同じrootの移動前パスを登録する用途で、別worktreeの共有機能ではない。
移動・復元したDBは `project relocate` でrootとの照合を明示的に更新する。

```powershell
python -m bm25_search.sessions.cli --root $sessionProject backup '<new-backup-file>'
python -m bm25_search.sessions.cli --root $sessionProject rebuild-index
python -m bm25_search.sessions.cli --root $sessionProject forget --session '<session-id>'
python -m bm25_search.sessions.cli --root $sessionProject forget --session '<session-id>' --apply
```

forgetの初回は件数表示だけ。applyすると本文・chunks・FTS・知見の根拠を削除し、再取り込み抑止を記録する。
再取り込みを明示的に許可する場合のみ `allow-reimport --session <id>` を使う。
論理削除で古いbackupまで消えるわけではなく、backupの消去は別操作。

redactionはローカル設定の `redaction.rules` にpattern/replacementを指定する。
変更後のsyncは既存アーカイブ・FTS・知見の根拠にも適用する。過去backupには自動適用しない。
入力元の探索は登録したrootだけ。`exclude_paths` はローカルパスのglobで、`max_artifact_bytes` の既定は64MiB。
tool outputは既定16,000文字を保存し2,000文字を索引化。上限外・元ログ側の切り詰めを復元済みとは扱わない。
`sync --verify` は共有ファイルのhashキャッシュを使わず再確認する。
未知のschema versionはmigration_requiredとして停止し、既存DBを作り直さない。

## 任意の知見機能

MCPに `--knowledge`（`--sessions` 必須）を追加すると `knowledge_search/read/record` も公開する。
初回利用時はbackupを作ってschema v2へ移行する。
単なる検索で知見を自動保存せず、ホストが原文を確認してrecordを明示する。

recordにはtitle、claim、generated_by、session_idとanchorを持つevidenceが必要。
conditions、procedure、applies_to（agent/os/versions）、status、verificationを添えられる。
既定はproposed/unverified。acceptedとtestedは独立している。
testedには実際の実行成功を表すnative tool結果と対応callが必要で、assistantの主張では昇格しない。
現在の既知adapterでその判定情報を持つのはagyのRUN_COMMAND結果で、その他はobserved/unverifiedとして記録する。
これはコマンド成功の根拠を要求する仕組みであり、その実行がclaimを論理的に証明するかはホストが確認する。

根拠が変更・削除された知見は既定検索から除外し、明示readでstale/missingを報告する。
別知見による置換はsupersedes_idで指定し、古い記録を履歴として残す。
CLIは `knowledge search/read`、`knowledge record --file <json-file>`。

## 対応範囲と検証

- Claude/Codex: T0で確認したJSONL envelope、typed textとtool。内部推論・常設指示を除外。
- agy: step_format=0の既知本文、project metadata、RUN_COMMAND。その他toolはtranscriptのpartial取得。
- Cursor: workspace/globalの関連付け、inline/external bubble。帰属・日時・参照の欠落を診断。composer `_v` 18 以降の分割された会話順（`headerLog` と `composerConvHeaders:<id>:NNNNNN`）にも対応。`bubbleId:*` を直接走査すると破棄した分岐の発言も拾うので、会話順に載った発言だけを読む。
- 同一本文の重複はまとめるが、似ているだけの別結論を消さないため、曖昧な近似重複の統合は行わない。
- 入力ログは読み取り専用。WAL付きDBをimmutableで読まず、読み取れなければunavailableを報告する。
- Windows/WSLをまたぐ同じライブDBの同時利用、ネットワーク上のWAL DB、cloud履歴の取得、公式export全形式は初期対象外。
- VS Code（Copilot Chat）の履歴（`workspaceStorage/<id>/chatSessions/*.jsonl`）は対象外。

### WSL（2026-10-18 実機確認）

| 構成 | 結果 |
| --- | --- |
| エージェントCLI・MCPサーバー・リポジトリがすべてWSL内 | 動く。既定の入力元はWSL側の `~/.claude`・`~/.codex`・`~/.gemini` だけで、Windows側の履歴は読まない |
| Windowsのエディタから Remote-WSL / `\\wsl.localhost` で開いたWSL内リポジトリ | 取り込まれない。エディタは `vscode-remote://wsl%2Bubuntu/...` や `file://wsl.localhost/Ubuntu/...` で記録し、履歴もWindows側にある |
| WindowsのPythonで `\\wsl.localhost\...` 上のリポジトリを扱う | 動かない。SQLiteがDBを開けない（`unable to open database file`）。WSL内のリポジトリはWSL内のPythonで起動する |

検証範囲・実測値・未完了の受入確認は [実装検証記録](../research/session-recall/2026-10-17-implementation-report.md) を参照。
