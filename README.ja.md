# agent-hooks-bridge

[English](README.md) | **日本語**

Claude Code のフックを書き換えずに、他のコーディングエージェントでもそのまま動かすためのブリッジツールです。

Claude Code のフックは `~/.claude/settings.json`（および `.claude/settings*.json`）に置き、Claude Code のイベント名・ツール名（`Bash`・`Write`・`Edit`・`WebFetch`・`mcp__<server>__<tool>` など）・入力キー（`command`・`file_path`・`content` など）を前提に書きます。他のエージェントでは、それぞれ別の理由でそのまま動きません。

- **Antigravity CLI（`agy`）**: `~/.claude/settings.json` のフックを読み込みません（[公式移行ガイド](https://antigravity.google/docs/migration/claude-code/)）。独自の `hooks.json` は camelCase のペイロード（`toolCall.name`, `toolCall.args`）を送り、終了コード `2` を見ずに stdout の JSON（`{"decision": "deny"}`）で判断します。
- **Grok Build**（Cursor プリセット含む）: `~/.claude/settings.json` のフック自体は読み込みますが、ツール名に独自の名前（`run_terminal_command`・`Shell`・`write`・`search_replace`・`StrReplace`・`web_fetch`・`<server>__<tool>` など）や独自の引数キー（`path`・`contents`・`target_notebook` など）を渡すため、`tool_name == "Bash"` や `tool_input["file_path"]` で判定するフックが素通りします。
- **OpenCode（2.x）**: `~/.claude/settings.json` のフックを読み込まず、独自の JavaScript/TypeScript プラグイン API（`ctx.tool.hook`, `ctx.session.hook`, `ctx.permission.hook`）を使います。ツール名も小文字の独自名（`shell`・`read`・`write`・`edit`・`webfetch`・`subagent` など）で、ブロックは例外の送出で行います。

`agent-hooks-bridge` は Python 3.8 以上の標準ライブラリだけで動く 1 ファイルのブリッジです。フックは Claude Code 用のまま 1 か所で管理しつつ、各エージェントの差分を吸収します。

## 対応エージェント

| エージェント | 仕組み | 入れ方 |
|---|---|---|
| **Antigravity CLI（`agy`）** | `hooks.json` に `run agy` を登録。イベントのたびに Claude Code の設定ファイルを読み込み、ペイロードと応答を相互変換して実行します。 | `agent-hooks-bridge install agy` |
| **Grok Build**（ネイティブ / Cursor プリセット） | Claude Code の `settings.json` のコマンドフックを `exec --` でラップ。入力のツール名・引数キー・イベント名を Claude Code 形式に揃え、出力の `updatedInput` を逆変換します。Claude Code 本体が実行するときはそのまま透過します。 | `agent-hooks-bridge install grok` |
| **OpenCode（2.x）** | ゼロ依存のローカルプラグイン `agent-hooks-bridge.js` を `plugins/` に配置。イベントのたびに `run opencode` 経由で Claude Code の設定ファイルを読み込み、ペイロードと応答を相互変換して実行します。 | `agent-hooks-bridge install opencode` |

`agy`・`grok`・`opencode` を同時に入れても競合しません。`run agy` と `run opencode` は `settings.json` を読むときに `exec --` のラッパーを自動で外すため、二重ラップは起きません。

## 入れ方

### `uv` がある場合

```bash
# Antigravity CLI（agy）— グローバル（$GEMINI_HOME/config/hooks.json、既定は ~/.gemini）
uvx --from git+https://github.com/spa77k/agent-hooks-bridge agent-hooks-bridge install agy

# Antigravity CLI（agy）— 現在のプロジェクトだけ（./.agents/hooks.json）
uvx --from git+https://github.com/spa77k/agent-hooks-bridge agent-hooks-bridge install agy --project

# Grok Build — ~/.claude/settings.json（あれば settings.local.json も）のフックをラップ
uvx --from git+https://github.com/spa77k/agent-hooks-bridge agent-hooks-bridge install grok

# Grok Build — 現在のプロジェクトだけ（./.claude/settings.json・settings.local.json）
uvx --from git+https://github.com/spa77k/agent-hooks-bridge agent-hooks-bridge install grok --project

# OpenCode — グローバル（~/.config/opencode/plugins/agent-hooks-bridge.js）
uvx --from git+https://github.com/spa77k/agent-hooks-bridge agent-hooks-bridge install opencode

# OpenCode — 現在のプロジェクトだけ（./.opencode/plugins/agent-hooks-bridge.js）
uvx --from git+https://github.com/spa77k/agent-hooks-bridge agent-hooks-bridge install opencode --project

# Claude Code フック一覧と各エージェントでの状態を確認
uvx --from git+https://github.com/spa77k/agent-hooks-bridge agent-hooks-bridge list

# 解除（プロジェクト単位なら --project を付ける）
uvx --from git+https://github.com/spa77k/agent-hooks-bridge agent-hooks-bridge uninstall agy
uvx --from git+https://github.com/spa77k/agent-hooks-bridge agent-hooks-bridge uninstall grok
uvx --from git+https://github.com/spa77k/agent-hooks-bridge agent-hooks-bridge uninstall opencode
```

### `uv` がない場合

```bash
git clone https://github.com/spa77k/agent-hooks-bridge.git
cd agent-hooks-bridge
python3 agent_hooks_bridge.py install agy
python3 agent_hooks_bridge.py install grok
python3 agent_hooks_bridge.py install opencode
```

`--project`・`--pin-python`・`list`・`uninstall` も `python3 agent_hooks_bridge.py` で同じように使えます。

### `install` が行うこと

1. `agent_hooks_bridge.py` を `~/.local/share/agent-hooks-bridge/`（`XDG_DATA_HOME` があれば `$XDG_DATA_HOME/agent-hooks-bridge/`）へコピーします。
2. 既存の設定ファイルを書き換える前に、`.bak` バックアップを作ります。
3. `agy`: `hooks.json` に `agent-hooks-bridge` グループだけを書き足し、他のグループはそのまま残します。
4. `grok`: Claude Code の設定ファイル内にある `type: "command"`（かつ `args` 配列がない）フックを `python3 <bridge> exec -- '<元のコマンド>'` に書き換えます。何度実行しても二重ラップせず、`uninstall grok` で元のコマンドに完全に戻せます。
5. `opencode`: 外部パッケージ依存のないローカルプラグイン `agent-hooks-bridge.js` を `~/.config/opencode/plugins/`（`XDG_CONFIG_HOME` があれば `$XDG_CONFIG_HOME/opencode/plugins/`、`--project` 時は `./.opencode/plugins/`）へ書き出します。OpenCode の自動検出で読み込まれるため `opencode.json` の編集は不要です。
6. `python3` ではなく実行中の Python を絶対パスで固定したいときは `--pin-python` を付けます。

## 変換の対応表

### Antigravity CLI（`agy`）

#### ツール名と引数

| `agy` のツール | Claude Code のツール | 引数の変換（`agy` → Claude Code） |
|---|---|---|
| `run_command` | `Bash` | `CommandLine` → `command`、`Cwd` → `cwd`、`toolSummary` → `description` |
| `write_file` | `Write` | `Path` → `file_path`、`Content` → `content` |
| `edit_file` | `Edit` | `Path` → `file_path`、`Target` → `old_string`、`Replacement` → `new_string`、`Edits` → `edits`（`[{old_string, new_string}]`） |
| `read_file` | `Read` | `Path` → `file_path` |
| `search_web` | `WebSearch` | そのまま渡す |
| `read_url_content` | `WebFetch` | `Url` → `url` |
| `invoke_subagent` | `Task` | `Prompt` → `prompt`、`TypeName` → `subagent_type`、`Role` → `description` |
| `call_mcp_tool` | `mcp__<ServerName>__<ToolName>` | `Arguments` オブジェクトを `tool_input` に渡す。T3 Code の遅延ロード用ラッパー（`ServerName: "t3-code"`・`ToolName: "tool_call"`）は `mcp__t3-code__<Arguments.name>` とし、`Arguments.arguments` を `tool_input` に渡す |

#### イベントと出力

| `agy` のイベント | Claude Code のイベント | 挙動 |
|---|---|---|
| `PreToolUse` | `PreToolUse` | `permissions.deny` に当たる呼び出しはフックを動かす前に `deny`。変換後のツール名と引数で `matcher`・`if` を判定。終了コード `2`・`decision: "block"`・`permissionDecision: "deny"` は `deny`、`permissionDecision: "ask"` / `"allow"` は `ask` / `allow` に変換し、`updatedInput` は `overwrite` へ逆変換 |
| `PostToolUse` | `PostToolUse` / `PostToolUseFailure` | `error` があるか `result` が `Command exited with code [1-9]` で始まるときは `PostToolUseFailure` を実行。ブロック理由や `additionalContext` は `overwriteResult` または次の `PreInvocation` へ渡す |
| `PreInvocation` | `UserPromptSubmit` | ルート会話の初回（`invocationNum == 0`）に実行し、ブロック時は `errorMessage.userMessage` を付けて終了。2 回目以降も退避済みの `additionalContext` を注入 |
| `SessionStart` | `SessionStart` | `source: "startup"` で実行し、`injectSteps` で文脈を注入 |
| `Stop` | `Stop` / `SubagentStop` | `conversationId != rootConversationId` なら `SubagentStop`。会話ログを Claude Code 形式 JSONL に変換し、最終応答の書き出しを最大 3 秒待って `last_assistant_message` を補完。`continuationActive` または `executionNum > 0` から `stop_hook_active` を設定 |

### Grok Build / Cursor プリセット（`exec`）

#### ツール名と引数

| エージェントのツール | Claude Code のツール | 引数の補完（元のキーを残しつつ追加） |
|---|---|---|
| `run_terminal_command`, `Shell` | `Bash` | — |
| `read_file`, `hashline_read`, `Read` | `Read` | `path` → `file_path` |
| `write`, `Write` | `Write` | `path` → `file_path`、`contents` → `content` |
| `search_replace`, `hashline_edit`, `StrReplace` | `Edit` | `path` → `file_path`、`old_str` → `old_string`、`new_str` → `new_string` |
| `EditNotebook` | `NotebookEdit` | `target_notebook` → `notebook_path` |
| `grep` | `Grep` | — |
| `list_dir`, `List` | `Glob` | — |
| `web_search` | `WebSearch` | — |
| `web_fetch`, `Fetch` | `WebFetch` | — |
| `todo_write` | `TodoWrite` | — |
| `spawn_subagent` | `Task` | — |
| `AskQuestion` | `AskUserQuestion` | — |
| `AwaitShell` | `TaskOutput` | — |
| `<server>__<tool>` / `MCP:<tool>` | `mcp__<server>__<tool>` | 文字列 JSON の `tool_input` もオブジェクトへ展開 |

#### Grok / Cursor での補足機能

- **Claude Code 本体は完全パススルー**: `GROK_HOOK_EVENT` や `cursor_version` がなく、すでに Claude Code のイベント名・ツール名で届いた場合は、stdin のバイト列・stdout・stderr・終了コードを一切加工せずそのまま通します。
- **イベント名とフィールドの正規化**: Grok の snake_case や Cursor の camelCase（`preToolUse`・`postToolUse`・`beforeSubmitPrompt`・`subagentStop` など）を Claude Code の PascalCase に揃え、`session_id`・`cwd`・`tool_response`・`stop_hook_active`・`last_assistant_message`・`agent_type` を補完します。
- **`updatedInput` の逆変換**: フックが `hookSpecificOutput.updatedInput` に `file_path`・`content`・`notebook_path` などを返した場合、元のツールが期待するキー名（`path`・`contents`・`target_notebook` など）へ戻してから stdout に出力します。
- **セッション終了時の `Stop` 誤発火ガード**: Grok がセッション終了時に投げる observe-only の `Stop`（`reason != "end_turn"`）は自動でスキップします。

### OpenCode（`opencode`）

#### ツール名と引数

| OpenCode のツール | Claude Code のツール | 引数の変換（OpenCode → Claude Code） |
|---|---|---|
| `shell`, `bash` | `Bash` | `workdir` → `cwd` |
| `read` | `Read` | `path` / `filePath` → `file_path` |
| `write` | `Write` | `path` / `filePath` → `file_path` |
| `edit` | `Edit` | `path` / `filePath` → `file_path`、`oldString` → `old_string`、`newString` → `new_string`、`replaceAll` → `replace_all` |
| `glob` | `Glob` | そのまま渡す |
| `grep` | `Grep` | `include` → `glob` |
| `webfetch` | `WebFetch` | そのまま渡す |
| `websearch` | `WebSearch` | そのまま渡す |
| `subagent`, `task` | `Task` | `agent` → `subagent_type` |
| `question` | `AskUserQuestion` | そのまま渡す |
| `skill` | `Skill` | `id` → `skill` |
| `todowrite` | `TodoWrite` | そのまま渡す |
| MCP ツール（`<server>_<tool>`） | `mcp__<server>__<tool>` | ツール定義の `namespace` と `name` から構築（`opencode`・`automation`・`browser` 等の組み込み名前空間は除外） |

#### イベントと出力

| OpenCode のフック / イベント | Claude Code のイベント | 挙動 |
|---|---|---|
| `tool.hook("execute.before")` + `permission.hook("evaluate")` | `PreToolUse` | `permissions.deny` に当たる呼び出しはフックを動かす前にブロック。変換後のツール名と引数で `matcher`・`if` を判定。終了コード `2`・`decision: "block"`・`permissionDecision: "deny"` は例外送出でブロック。`permissionDecision: "ask"` / `"allow"` は直後の `permission.evaluate` へ反映し、`updatedInput` は元のキー名へ逆変換して `event.input` にマージ |
| `tool.hook("execute.after")` | `PostToolUse` / `PostToolUseFailure` | `status === "error"` または `shell` の非 0 終了時は `PostToolUseFailure` を実行。ブロック理由や `additionalContext` は `result.content` へ追記（エラー時は次の `session.context` へ注入） |
| `session.hook("prompt")` + `session.hook("context")` | `UserPromptSubmit` | ブロック時は例外送出でプロンプト受理を中止。平文 stdout・`additionalContext` は次の `session.context` の `system` に注入 |
| `session.hook("context")`（セッション初回） | `SessionStart` | `source: "startup"` で 1 回実行し、返った文脈をそのセッションの `system` に注入 |
| `session.hook("experimental.idle")` | `Stop` / `SubagentStop` | 親セッションがあれば `SubagentStop`。会話履歴を Claude Code 形式 JSONL に変換して `transcript_path` と `last_assistant_message` を渡し、ブロック時は `ctx.session.synthetic` で継続して次の idle で `stop_hook_active: true` を設定 |
| `session.hook("compaction")` | `PreCompact` | 圧縮直前に実行し、返った文脈を `system` に注入 |
| `event.subscribe`（`session.compaction.ended` / `session.execution.failed` / `session.deleted`） | `PostCompact` / `StopFailure` / `SessionEnd` | それぞれ対応する Claude Code フックを実行 |

## 環境変数

ブリッジ経由で呼ばれたフックには次の環境変数が渡されます。

- `AGENT_HOOKS_BRIDGE`: `agy`・`grok`・`cursor`・`opencode` のいずれか（Claude Code 本体からの直接実行時は未設定）。
- `CLAUDE_PROJECT_DIR`: プロジェクトのルートディレクトリ（または `cwd`）。

## 制限

- **`agy`**: `type: "command"` 以外のフック（`prompt`・`agent`・`http`）と `asyncRewake: true` のフックはスキップされます。`agy` に対応するイベントがないもの（`Notification`・`PreCompact`・`SessionEnd` など）は動きません。
- **Grok Build**: Claude Code の `if` ルール付きハンドラは Grok 側でスキップされ、`asyncRewake` は読み込み警告を出してフォアグラウンド実行になります。また Cursor デーモン経路では Web 取得でフックが呼ばれません。`settings.json` に新しいフックを足したときは `agent-hooks-bridge install grok` を再実行してください。
- **OpenCode**: OpenCode 2.x のプラグイン API 向けです。`type: "command"` 以外のフック（`prompt`・`agent`・`http`）と `asyncRewake: true` のフックはスキップされます。また `Notification` や `SubagentStart` は対応するフックがないため動きません。
- 各エージェントの現行フック仕様・ペイロード形式に依存します。

## 実機確認とテスト

- `agy` 1.5.30（macOS）: `PreToolUse` の `deny`、`PostToolUse` の `additionalContext`、`UserPromptSubmit` の文脈注入、`Stop` の `continue` と `stop_hook_active` を確認済み。
- `grok` 2.0.21（macOS）: 書き換えていない Claude Code フック（`tool_name == "Bash"` 判定）で `grok -p --trust` のコマンド実行がブロックされることを確認済み。
- `opencode` 2.5.1（macOS）: `install opencode --project` で生成したプラグインを使い、`SessionStart`・`UserPromptSubmit`（文脈注入とブロック）・`PreToolUse`（`Bash` ブロック、`updatedInput` 書き換え、`mcp__<server>__<tool>` ブロック）・`PostToolUse` / `PostToolUseFailure`・`Stop`（継続と `stop_hook_active`、`transcript_path`）を確認済み。

ユニットテストの実行:

```bash
python3 -m unittest discover -s tests
```

## ライセンス

MIT
