# agent-hooks-bridge

**English** | [日本語](README.ja.md)

Run your Claude Code hooks in other coding agents, unchanged.

Claude Code hooks live in `~/.claude/settings.json` (and `.claude/settings*.json`) and expect Claude Code's event names, tool names (`Bash`, `Write`, `Edit`, `WebFetch`, `mcp__<server>__<tool>`, ...), and input keys (`command`, `file_path`, `content`, ...). Other coding agents break those assumptions in different ways:

- **Antigravity CLI (`agy`)** does not load hooks from `~/.claude/settings.json` ([official migration guide](https://antigravity.google/docs/migration/claude-code/)). Its own `hooks.json` uses camelCase payloads (`toolCall.name`, `toolCall.args`), ignores exit code `2`, and expects decisions on stdout JSON (`{"decision": "deny"}`).
- **Grok Build** (including its Cursor preset) does load `~/.claude/settings.json`, but passes its own tool names (`run_terminal_command`, `Shell`, `write`, `search_replace`, `StrReplace`, `web_fetch`, `<server>__<tool>`, ...) and input keys (`path`, `contents`, `target_notebook`, ...), so hooks checking `tool_name == "Bash"` or `tool_input["file_path"]` silently pass through.
- **OpenCode (2.x)** does not load hooks from `~/.claude/settings.json`; it uses its own JavaScript/TypeScript plugin API (`ctx.tool.hook`, `ctx.session.hook`, `ctx.permission.hook`), lowercase tool names (`shell`, `read`, `write`, `edit`, `webfetch`, `subagent`, ...), and throws errors to block execution.

`agent-hooks-bridge` bridges those differences in a single zero-dependency Python file (Python 3.8+ standard library only) so you keep writing and maintaining one set of Claude Code hooks.

## Supported agents

| Agent | How the bridge integrates | Install command |
|---|---|---|
| **Antigravity CLI (`agy`)** | Registers `run agy` in `hooks.json`. Reads Claude Code settings on the fly, translates payloads, runs matching hooks, and translates answers back to `agy`. | `agent-hooks-bridge install agy` |
| **Grok Build** (native & Cursor preset) | Wraps command hooks in Claude Code's `settings.json` with `exec --`, normalizing tool names, input keys, and event names on stdin, mapping `updatedInput` keys back on stdout, and passing Claude Code's own payloads through untouched. | `agent-hooks-bridge install grok` |
| **OpenCode (2.x)** | Installs a zero-dependency local plugin (`agent-hooks-bridge.js`) in `plugins/`. On each hook event it calls `run opencode`, which reads Claude Code settings on the fly, translates payloads, runs matching hooks, and translates answers back to OpenCode. | `agent-hooks-bridge install opencode` |

Installing for `agy`, `grok`, and `opencode` at the same time is supported: `run agy` and `run opencode` automatically unwrap `exec --` wrappers when reading Claude Code's settings, so hooks never double-wrap.

## Install

### With `uv`

```bash
# Antigravity CLI (agy) — global ($GEMINI_HOME/config/hooks.json, default ~/.gemini)
uvx --from git+https://github.com/spa77k/agent-hooks-bridge agent-hooks-bridge install agy

# Antigravity CLI (agy) — current project only (./.agents/hooks.json)
uvx --from git+https://github.com/spa77k/agent-hooks-bridge agent-hooks-bridge install agy --project

# Grok Build — wrap hooks in ~/.claude/settings.json (and settings.local.json if present)
uvx --from git+https://github.com/spa77k/agent-hooks-bridge agent-hooks-bridge install grok

# Grok Build — current project only (./.claude/settings.json and settings.local.json)
uvx --from git+https://github.com/spa77k/agent-hooks-bridge agent-hooks-bridge install grok --project

# OpenCode — global (~/.config/opencode/plugins/agent-hooks-bridge.js)
uvx --from git+https://github.com/spa77k/agent-hooks-bridge agent-hooks-bridge install opencode

# OpenCode — current project only (./.opencode/plugins/agent-hooks-bridge.js)
uvx --from git+https://github.com/spa77k/agent-hooks-bridge agent-hooks-bridge install opencode --project

# Inspect Claude Code hooks and their status across agents
uvx --from git+https://github.com/spa77k/agent-hooks-bridge agent-hooks-bridge list

# Uninstall (add --project for project-scoped installs)
uvx --from git+https://github.com/spa77k/agent-hooks-bridge agent-hooks-bridge uninstall agy
uvx --from git+https://github.com/spa77k/agent-hooks-bridge agent-hooks-bridge uninstall grok
uvx --from git+https://github.com/spa77k/agent-hooks-bridge agent-hooks-bridge uninstall opencode
```

### Without `uv`

```bash
git clone https://github.com/spa77k/agent-hooks-bridge.git
cd agent-hooks-bridge
python3 agent_hooks_bridge.py install agy
python3 agent_hooks_bridge.py install grok
python3 agent_hooks_bridge.py install opencode
```

`--project`, `--pin-python`, `list`, and `uninstall` work the same way with `python3 agent_hooks_bridge.py`.

### What `install` does

1. Copies `agent_hooks_bridge.py` to `~/.local/share/agent-hooks-bridge/` (or `$XDG_DATA_HOME/agent-hooks-bridge/`).
2. Creates a `.bak` backup before editing any existing config file.
3. For `agy`: writes only the `agent-hooks-bridge` group in `hooks.json`, keeping other groups intact.
4. For `grok`: wraps each `type: "command"` hook (without an `args` array) in Claude Code's settings file as `python3 <bridge> exec -- '<original command>'`. Running `install grok` again is idempotent; `uninstall grok` restores the original commands verbatim.
5. For `opencode`: writes a zero-dependency local plugin (`agent-hooks-bridge.js`) to `~/.config/opencode/plugins/` (or `$XDG_CONFIG_HOME/opencode/plugins/`, or `./.opencode/plugins/` with `--project`). OpenCode discovers it automatically without modifying `opencode.json`.
6. Pass `--pin-python` to invoke the current Python binary by absolute path instead of `python3`.

## Mapping

### Antigravity CLI (`agy`)

#### Tools

| `agy` tool | Claude Code tool | Field mapping (`agy` → Claude Code) |
|---|---|---|
| `run_command` | `Bash` | `CommandLine` → `command`, `Cwd` → `cwd`, `toolSummary` → `description` |
| `write_file` | `Write` | `Path` → `file_path`, `Content` → `content` |
| `edit_file` | `Edit` | `Path` → `file_path`, `Target` → `old_string`, `Replacement` → `new_string`; `Edits` → `edits` (`[{old_string, new_string}]`) |
| `read_file` | `Read` | `Path` → `file_path` |
| `search_web` | `WebSearch` | Passed through unchanged |
| `read_url_content` | `WebFetch` | `Url` → `url` |
| `invoke_subagent` | `Task` | `Prompt` → `prompt`, `TypeName` → `subagent_type`, `Role` → `description` |
| `call_mcp_tool` | `mcp__<ServerName>__<ToolName>` | `Arguments` object becomes `tool_input`. T3 Code's deferred-tool wrapper (`ServerName: "t3-code"`, `ToolName: "tool_call"`) becomes `mcp__t3-code__<Arguments.name>` with `Arguments.arguments` as `tool_input` |

#### Events & outputs

| `agy` event | Claude Code event | Behavior |
|---|---|---|
| `PreToolUse` | `PreToolUse` | Denies calls matching `permissions.deny` before running hooks; matches `matcher` and `if` rules; exit `2` / `decision: "block"` / `permissionDecision: "deny"` → `deny`; `permissionDecision: "ask"` / `"allow"` → `ask` / `allow`; `updatedInput` mapped back to `overwrite` |
| `PostToolUse` | `PostToolUse` / `PostToolUseFailure` | Routes to `PostToolUseFailure` on `error` or `Command exited with code [1-9]`; blocks append to `overwriteResult` or stash for next `PreInvocation` |
| `PreInvocation` | `UserPromptSubmit` | Fires on the root conversation's first invocation (`invocationNum == 0`); a block terminates with `errorMessage.userMessage`; injects stashed `additionalContext` on every invocation |
| `SessionStart` | `SessionStart` | Runs with `source: "startup"` and injects context via `injectSteps` |
| `Stop` | `Stop` / `SubagentStop` | Routes to `SubagentStop` when `conversationId != rootConversationId`; converts `agy` transcript to Claude Code JSONL, waits up to 3s for `last_assistant_message`, and sets `stop_hook_active` from `continuationActive` or `executionNum > 0` |

### Grok Build & Cursor preset (`exec`)

#### Tools

| Agent tool | Claude Code tool | Field normalization (added alongside original keys) |
|---|---|---|
| `run_terminal_command`, `Shell` | `Bash` | — |
| `read_file`, `hashline_read`, `Read` | `Read` | `path` → `file_path` |
| `write`, `Write` | `Write` | `path` → `file_path`, `contents` → `content` |
| `search_replace`, `hashline_edit`, `StrReplace` | `Edit` | `path` → `file_path`, `old_str` → `old_string`, `new_str` → `new_string` |
| `EditNotebook` | `NotebookEdit` | `target_notebook` → `notebook_path` |
| `grep` | `Grep` | — |
| `list_dir`, `List` | `Glob` | — |
| `web_search` | `WebSearch` | — |
| `web_fetch`, `Fetch` | `WebFetch` | — |
| `todo_write` | `TodoWrite` | — |
| `spawn_subagent` | `Task` | — |
| `AskQuestion` | `AskUserQuestion` | — |
| `AwaitShell` | `TaskOutput` | — |
| `<server>__<tool>` / `MCP:<tool>` | `mcp__<server>__<tool>` | JSON-string `tool_input` parsed to object when needed |

#### Additional Grok / Cursor behavior

- **Claude Code pass-through.** When Claude Code itself invokes a wrapped hook (no `GROK_HOOK_EVENT`, no `cursor_version`, and already Claude Code event/tool names), `exec` forwards stdin bytes, stdout, stderr, and exit code verbatim without touching the payload.
- **Event & field normalization.** Normalizes Grok snake_case and Cursor camelCase event names (`preToolUse`, `postToolUse`, `beforeSubmitPrompt`, `subagentStop`, etc.) to Claude Code's PascalCase names and fills missing snake_case aliases (`session_id`, `cwd`, `tool_response`, `stop_hook_active`, `last_assistant_message`, `agent_type`).
- **`updatedInput` reverse mapping.** When a hook returns `hookSpecificOutput.updatedInput` using normalized Claude Code keys (`file_path`, `content`, `notebook_path`, ...), `exec` maps them back to the original tool's keys (`path`, `contents`, `target_notebook`, ...) before printing stdout.
- **Session-end `Stop` guard.** Grok fires an extra observe-only `Stop` event at session teardown (`reason != "end_turn"`). `exec` skips invoking the Claude Code `Stop` hook on that teardown fire.

### OpenCode (`opencode`)

#### Tools

| OpenCode tool | Claude Code tool | Field mapping (OpenCode → Claude Code) |
|---|---|---|
| `shell`, `bash` | `Bash` | `workdir` → `cwd` |
| `read` | `Read` | `path` / `filePath` → `file_path` |
| `write` | `Write` | `path` / `filePath` → `file_path` |
| `edit` | `Edit` | `path` / `filePath` → `file_path`, `oldString` → `old_string`, `newString` → `new_string`, `replaceAll` → `replace_all` |
| `glob` | `Glob` | Passed through unchanged |
| `grep` | `Grep` | `include` → `glob` |
| `webfetch` | `WebFetch` | Passed through unchanged |
| `websearch` | `WebSearch` | Passed through unchanged |
| `subagent`, `task` | `Task` | `agent` → `subagent_type` |
| `question` | `AskUserQuestion` | Passed through unchanged |
| `skill` | `Skill` | `id` → `skill` |
| `todowrite` | `TodoWrite` | Passed through unchanged |
| MCP tools (`<server>_<tool>`) | `mcp__<server>__<tool>` | Derived from tool metadata `namespace` and `name` (excluding built-in namespaces such as `opencode`, `automation`, `browser`) |

#### Events & outputs

| OpenCode hook / event | Claude Code event | Behavior |
|---|---|---|
| `tool.hook("execute.before")` + `permission.hook("evaluate")` | `PreToolUse` | Blocks calls matching `permissions.deny` before running hooks; matches `matcher` and `if` rules; exit `2` / `decision: "block"` / `permissionDecision: "deny"` throws to block; `permissionDecision: "ask"` / `"allow"` applies in the following `permission.evaluate`; `updatedInput` merges back into `event.input` with original keys |
| `tool.hook("execute.after")` | `PostToolUse` / `PostToolUseFailure` | Routes to `PostToolUseFailure` on `status === "error"` or non-zero `shell` exit code; blocks and `additionalContext` append to `result.content` (or inject into the next `session.context` on error) |
| `session.hook("prompt")` + `session.hook("context")` | `UserPromptSubmit` | Throws to reject blocked prompts; plain stdout and `additionalContext` inject into the next `session.context` `system` parts |
| `session.hook("context")` (first call per session) | `SessionStart` | Runs once with `source: "startup"` and injects returned context into the session's `system` parts |
| `session.hook("experimental.idle")` | `Stop` / `SubagentStop` | Routes to `SubagentStop` when the session has a `parentID`; converts messages to Claude Code JSONL (`transcript_path`) and sets `last_assistant_message`; blocks continue via `ctx.session.synthetic` and set `stop_hook_active: true` on the next idle |
| `session.hook("compaction")` | `PreCompact` | Runs before compaction and injects returned context into `system` |
| `event.subscribe` (`session.compaction.ended`, `session.execution.failed`, `session.deleted`) | `PostCompact`, `StopFailure`, `SessionEnd` | Fires matching Claude Code hooks on session lifecycle events |

## Environment variables

Hooks invoked through the bridge receive:

- `AGENT_HOOKS_BRIDGE` — set to `agy`, `grok`, `cursor`, or `opencode` (unset when Claude Code runs a wrapped hook directly).
- `CLAUDE_PROJECT_DIR` — set to the workspace root (or `cwd`).

## Limitations

- **`agy`:** Only `type: "command"` hooks run (`prompt`, `agent`, `http`, and `asyncRewake: true` hooks are skipped). Events with no `agy` counterpart (`Notification`, `PreCompact`, `SessionEnd`, etc.) do not run.
- **Grok Build:** Grok skips handlers that set Claude Code's `if` field, runs `asyncRewake` hooks in the foreground with a load warning, and does not invoke hooks for web fetch on its Cursor daemon preset. Newly added hooks in `settings.json` need `agent-hooks-bridge install grok` re-run to be wrapped.
- **OpenCode:** Targets OpenCode 2.x's plugin API. Only `type: "command"` hooks run (`prompt`, `agent`, `http`, and `asyncRewake: true` hooks are skipped). Events with no OpenCode hook counterpart (`Notification`, `SubagentStart`, etc.) do not run.
- Relies on each agent's current hook schema and payload format, which may change in future releases.

## Verified with

- `agy` 1.5.30 (macOS): `PreToolUse` deny, `PostToolUse` `additionalContext`, `UserPromptSubmit` context injection, `Stop` continue & `stop_hook_active`.
- `grok` 2.0.21 (macOS): live `grok -p --trust` `PreToolUse` block using an unmodified Claude Code hook checking `tool_name == "Bash"`.
- `opencode` 2.5.1 (macOS): plugin installed via `install opencode --project` verified end-to-end for `SessionStart`, `UserPromptSubmit` (context injection & block), `PreToolUse` (`Bash` deny, `updatedInput` rewrite, `mcp__<server>__<tool>` deny), `PostToolUse` / `PostToolUseFailure`, and `Stop` (continue, `stop_hook_active`, `transcript_path`).

Run the unit test suite:

```bash
python3 -m unittest discover -s tests
```

## License

MIT
