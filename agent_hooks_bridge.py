#!/usr/bin/env python3
"""Run your Claude Code hooks in other coding agents, unchanged.

Your hooks stay in Claude Code's settings files and keep reading Claude Code's payload.
This script converts each agent's payload to Claude Code's shape before a hook sees it.

Antigravity CLI (agy): agy calls `run agy` for every hook event. It reads the hooks from
your Claude Code settings files at that moment, runs the matching ones, and converts their
answers back to agy's shape.

Grok Build (including its Cursor preset): Grok already runs the hooks in Claude Code's
settings files, but sends its own tool names (run_terminal_command, Shell, search_replace,
StrReplace, web_fetch, <server>__<tool>, ...) and input keys (path, contents, ...).
`install grok` wraps each command hook with `exec --`, which normalizes Grok/Cursor
payloads to Claude Code's shape, maps updatedInput keys back on the way out, and passes
Claude Code's own payloads through untouched.

OpenCode (2.x): `install opencode` writes a zero-dependency local plugin to
`~/.config/opencode/plugins/agent-hooks-bridge.js` (or `./.opencode/plugins/` with
`--project`). On each lifecycle/tool hook, the plugin calls `run opencode`, which
reads your Claude Code settings files at that moment, runs the matching hooks, and
converts their answers back to OpenCode's shape.

    agent-hooks-bridge install agy|grok|opencode [--project] [--pin-python]
    agent-hooks-bridge uninstall agy|grok|opencode [--project]
    agent-hooks-bridge list
    agent-hooks-bridge run agy|opencode
    agent-hooks-bridge exec -- <command>

Python 3.8+ standard library only.
"""
import argparse
import concurrent.futures
import fnmatch
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

__version__ = "0.1.0"

SCRIPT_NAME = "agent_hooks_bridge.py"
CLI_NAME = "agent-hooks-bridge"
GROUP = "agent-hooks-bridge"
DEFAULT_TIMEOUT = 600  # Claude Code's default for command hooks, in seconds
AGY_TIMEOUT = 600  # timeout of the agy entries this script registers, in seconds
STOP_WAIT = 3.0  # how long agy Stop waits for the final answer to reach the transcript
STATE_DIR = os.path.join(tempfile.gettempdir(), "agent-hooks-bridge-%d" % os.getuid())
INSTALL_DIR = os.path.join(
    os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "agent-hooks-bridge")

# agy tool -> (Claude Code tool, {agy arg: Claude Code field})
AGY_TOOLS = {
    "run_command": ("Bash", {"CommandLine": "command", "Cwd": "cwd", "toolSummary": "description"}),
    "write_file": ("Write", {"Path": "file_path", "Content": "content"}),
    "edit_file": ("Edit", {"Path": "file_path", "Target": "old_string", "Replacement": "new_string"}),
    "read_file": ("Read", {"Path": "file_path"}),
    "search_web": ("WebSearch", {}),
    "read_url_content": ("WebFetch", {"Url": "url"}),
    "invoke_subagent": ("Task", {"Prompt": "prompt", "TypeName": "subagent_type", "Role": "description"}),
}

# Grok Build / Cursor preset tool -> (Claude Code tool, {agent field: Claude Code field})
GROK_TOOLS = {
    # Grok native
    "run_terminal_command": ("Bash", {}),
    "read_file": ("Read", {"path": "file_path"}),
    "hashline_read": ("Read", {"path": "file_path"}),
    "write": ("Write", {"path": "file_path", "contents": "content"}),
    "search_replace": ("Edit", {"path": "file_path", "old_str": "old_string", "new_str": "new_string"}),
    "hashline_edit": ("Edit", {"path": "file_path"}),
    "grep": ("Grep", {}),
    "list_dir": ("Glob", {}),
    "web_search": ("WebSearch", {}),
    "web_fetch": ("WebFetch", {}),
    "todo_write": ("TodoWrite", {}),
    "spawn_subagent": ("Task", {}),
    # Cursor preset / Cursor CLI
    "Shell": ("Bash", {}),
    "StrReplace": ("Edit", {"path": "file_path"}),
    "EditNotebook": ("NotebookEdit", {"target_notebook": "notebook_path"}),
    "AskQuestion": ("AskUserQuestion", {}),
    "AwaitShell": ("TaskOutput", {}),
    "List": ("Glob", {}),
    "Fetch": ("WebFetch", {}),
    # Same tool name as Claude Code, but Cursor preset uses path / contents keys
    "Write": ("Write", {"path": "file_path", "contents": "content"}),
    "Read": ("Read", {"path": "file_path"}),
}

# Grok snake_case and Cursor camelCase event names -> Claude Code PascalCase
EVENT_NAMES = {
    "pre_tool_use": "PreToolUse",
    "preToolUse": "PreToolUse",
    "beforeShellExecution": "PreToolUse",
    "beforeMCPExecution": "PreToolUse",
    "beforeReadFile": "PreToolUse",
    "post_tool_use": "PostToolUse",
    "postToolUse": "PostToolUse",
    "afterShellExecution": "PostToolUse",
    "afterMCPExecution": "PostToolUse",
    "afterFileEdit": "PostToolUse",
    "post_tool_use_failure": "PostToolUseFailure",
    "postToolUseFailure": "PostToolUseFailure",
    "user_prompt_submit": "UserPromptSubmit",
    "beforeSubmitPrompt": "UserPromptSubmit",
    "session_start": "SessionStart",
    "sessionStart": "SessionStart",
    "session_end": "SessionEnd",
    "sessionEnd": "SessionEnd",
    "stop": "Stop",
    "afterAgentResponse": "Stop",
    "stop_failure": "StopFailure",
    "subagent_start": "SubagentStart",
    "subagentStart": "SubagentStart",
    "subagent_stop": "SubagentStop",
    "subagentStop": "SubagentStop",
    "pre_compact": "PreCompact",
    "preCompact": "PreCompact",
    "post_compact": "PostCompact",
    "notification": "Notification",
    "permission_denied": "PermissionDenied",
}

# OpenCode tool -> (Claude Code tool, {opencode arg: Claude Code field})
# When multiple keys map to the same Claude field, the first key is the V2 canonical name.
OPENCODE_TOOLS = {
    "shell": ("Bash", {"workdir": "cwd"}),
    "bash": ("Bash", {"workdir": "cwd"}),
    "read": ("Read", {"path": "file_path", "filePath": "file_path"}),
    "write": ("Write", {"path": "file_path", "filePath": "file_path"}),
    "edit": ("Edit", {
        "path": "file_path",
        "filePath": "file_path",
        "oldString": "old_string",
        "newString": "new_string",
        "replaceAll": "replace_all",
    }),
    "glob": ("Glob", {}),
    "grep": ("Grep", {"include": "glob"}),
    "webfetch": ("WebFetch", {}),
    "websearch": ("WebSearch", {}),
    "subagent": ("Task", {"agent": "subagent_type"}),
    "task": ("Task", {}),
    "question": ("AskUserQuestion", {}),
    "skill": ("Skill", {"id": "skill"}),
    "todowrite": ("TodoWrite", {}),
}

OPENCODE_BUILTIN_NAMESPACES = {"opencode", "automation", "browser"}
OPENCODE_PLUGIN_NAME = "agent-hooks-bridge.js"

AGY_SUPPORTED_EVENTS = {
    "PreToolUse", "PostToolUse", "PostToolUseFailure", "UserPromptSubmit",
    "Stop", "SubagentStop", "SessionStart",
}

GROK_SUPPORTED_EVENTS = {
    "PreToolUse", "PostToolUse", "PostToolUseFailure", "PermissionDenied",
    "UserPromptSubmit", "SessionStart", "SessionEnd",
    "Stop", "StopFailure", "SubagentStart", "SubagentStop",
    "PreCompact", "PostCompact", "Notification",
}

OPENCODE_SUPPORTED_EVENTS = {
    "PreToolUse", "PostToolUse", "PostToolUseFailure",
    "UserPromptSubmit", "SessionStart", "SessionEnd",
    "Stop", "StopFailure", "SubagentStop",
    "PreCompact", "PostCompact",
}


def log(msg):
    print(CLI_NAME + ": " + msg, file=sys.stderr)


# ---------------------------------------------------------------- wrapper helpers

def wrap_command(python_bin, script_path, original_command):
    return "%s %s exec -- %s" % (
        shlex.quote(python_bin), shlex.quote(script_path), shlex.quote(original_command))


def unwrap_command(command):
    """If `command` is wrapped by this bridge's `exec --`, return the original command; else None."""
    if not isinstance(command, str) or "exec" not in command:
        return None
    try:
        tokens = shlex.split(command)
    except ValueError:
        return None
    if len(tokens) == 5 and os.path.basename(tokens[1]) == SCRIPT_NAME and tokens[2:4] == ["exec", "--"]:
        return tokens[4]
    if len(tokens) == 4 and os.path.basename(tokens[0]) == CLI_NAME and tokens[1:3] == ["exec", "--"]:
        return tokens[3]
    return None


def base_command(command):
    unwrapped = unwrap_command(command)
    return unwrapped if unwrapped is not None else command


# ---------------------------------------------------------------- Claude Code settings

def project_root(cwd, workspaces):
    """The workspace path that contains cwd, else the first one, else cwd."""
    cwd = cwd or os.getcwd()
    inside = [w for w in workspaces if cwd == w or cwd.startswith(w.rstrip("/") + "/")]
    return (inside or workspaces or [cwd])[0]


def claude_config_dir():
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")


def settings_files(project):
    cfg = claude_config_dir()
    files = [os.path.join(cfg, "settings.json"), os.path.join(cfg, "settings.local.json")]
    if project:
        files += [os.path.join(project, ".claude", "settings.json"),
                  os.path.join(project, ".claude", "settings.local.json")]
    seen, out = set(), []
    for p in files:
        key = os.path.realpath(p) if os.path.exists(p) else os.path.abspath(p)
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def load_hooks(project):
    """{event: [(matcher, hook)]} from every settings file, in Claude Code's order."""
    hooks = {}
    for path in settings_files(project):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as e:
            log("cannot read %s: %s" % (path, e))
            continue
        if not isinstance(data, dict):
            continue
        if data.get("disableAllHooks") is True:
            return {}
        for event, groups in (data.get("hooks") or {}).items():
            for group in groups if isinstance(groups, list) else []:
                if not isinstance(group, dict):
                    continue
                for hook in group.get("hooks") or []:
                    if isinstance(hook, dict):
                        hooks.setdefault(event, []).append((group.get("matcher") or "", hook))
    return hooks


def load_deny_rules(project):
    """permissions.deny of every settings file (read even when disableAllHooks is set)."""
    rules = []
    for path in settings_files(project):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as e:
            log("cannot read %s: %s" % (path, e))
            continue
        perms = data.get("permissions") if isinstance(data, dict) else None
        deny = perms.get("deny") if isinstance(perms, dict) else None
        for rule in deny if isinstance(deny, list) else []:
            if isinstance(rule, str) and rule.strip() and rule not in rules:
                rules.append(rule)
    return rules


def _command_variants(command):
    """Each segment of a shell command, without leading env assignments and env/command wrappers."""
    out = []
    for seg in re.split(r"&&|\|\||;|\||\n", command):
        seg = seg.strip()
        while True:
            m = re.match(r"(?:[A-Za-z_][A-Za-z0-9_]*=(?:'[^']*'|\"[^\"]*\"|\S*)|env|command)(?:\s+|$)", seg)
            if not m or not m.group(0):
                break
            seg = seg[m.end():]
        if seg:
            out.append(seg)
    return out


def deny_hit(rules, tool, tool_input):
    """The first permissions.deny rule that matches the call, else None."""
    for rule in rules:
        if if_hits(rule, tool, tool_input):
            return rule
        if tool != "Bash" or not isinstance(tool_input.get("command"), str):
            continue
        m = re.fullmatch(r"\s*([^()\s]+)\s*(?:\((.*)\))?\s*", rule, re.S)
        if not m or m.group(2) is None or not matcher_hits(m.group(1), tool):
            continue
        for seg in _command_variants(tool_input["command"]):
            candidates = [seg]
            head, _, rest = seg.partition(" ")
            if "/" in head and "/" not in m.group(2):
                candidates.append((os.path.basename(head) + " " + rest).rstrip())
            if any(if_hits(rule, tool, dict(tool_input, command=c)) for c in candidates):
                return rule
    return None


def matcher_hits(matcher, tool):
    if matcher in ("", "*"):
        return True
    try:
        return re.fullmatch(matcher, tool) is not None
    except re.error:
        return matcher == tool


def if_hits(rule, tool, tool_input):
    """The `if` field: a permission rule such as "Bash(git push*)" or "Edit(*.md)"."""
    if not rule:
        return True
    m = re.fullmatch(r"\s*([^()\s]+)\s*(?:\((.*)\))?\s*", rule, re.S)
    if not m or not matcher_hits(m.group(1), tool):
        return False if m else True
    pattern = m.group(2)
    if pattern is None or pattern in ("", "*"):
        return True
    pattern = re.sub(r":\*$", "*", pattern)  # legacy "git push:*"
    value = tool_input.get("command") or tool_input.get("file_path") or tool_input.get("url") or ""
    return fnmatch.fnmatchcase(value, pattern)


def select(hooks, event, tool=None, tool_input=None, bridge="agy"):
    """Hooks of the event that match the tool, without duplicate commands (unwrapped)."""
    seen, out = set(), []
    for matcher, hook in hooks.get(event, []):
        if tool is not None and not (matcher_hits(matcher, tool) and if_hits(hook.get("if"), tool, tool_input or {})):
            continue
        if hook.get("type", "command") != "command":
            log("skipped a %r hook of %s: only command hooks run in %s" % (hook.get("type"), event, bridge))
            continue
        if hook.get("asyncRewake"):
            continue  # it waits in the background to wake Claude Code later; external agents cannot be woken
        raw_command = hook.get("command")
        if not raw_command:
            continue
        command = base_command(raw_command)
        if command not in seen:
            seen.add(command)
            h = dict(hook)
            h["command"] = command
            out.append(h)
    return out


# ---------------------------------------------------------------- agy payload conversion

def to_claude_tool_from_agy(call):
    name = call.get("name") or ""
    args = call.get("args") if isinstance(call.get("args"), dict) else {}
    if name in AGY_TOOLS:
        claude, fields = AGY_TOOLS[name]
        tool_input = {fields.get(k, k): v for k, v in args.items() if not (name == "edit_file" and k == "Edits")}
        if name == "edit_file" and isinstance(args.get("Edits"), list):
            tool_input["edits"] = [{"old_string": e.get("Target", ""), "new_string": e.get("Replacement", "")}
                                   for e in args["Edits"] if isinstance(e, dict)]
    elif name == "call_mcp_tool":
        server = args.get("ServerName") or args.get("Server") or ""
        tool = args.get("ToolName") or args.get("Name") or ""
        inner = args.get("Arguments")
        if t3_tool_call(args):
            claude = "mcp__%s__%s" % (server, inner["name"].strip())
            tool_input = dict(inner["arguments"]) if isinstance(inner.get("arguments"), dict) else {}
        else:
            claude = "mcp__%s__%s" % (server, tool) if server and tool else name
            tool_input = inner if isinstance(inner, dict) else dict(args)
    else:
        claude, tool_input = name, dict(args)
    return claude, tool_input


def t3_tool_call(args):
    """T3 Code's deferred MCP tools: call_mcp_tool(t3-code, tool_call, {name, arguments})."""
    server = args.get("ServerName") or args.get("Server") or ""
    tool = args.get("ToolName") or args.get("Name") or ""
    inner = args.get("Arguments")
    return (server.lower().replace("_", "-") in ("t3-code", "t3code", "t3-code-direct") and tool == "tool_call"
            and isinstance(inner, dict) and isinstance(inner.get("name"), str) and bool(inner["name"].strip()))


def to_agy_args(agy_name, updated, args=None):
    """Claude Code's updatedInput -> agy's overwrite (inverse of to_claude_tool_from_agy)."""
    if agy_name == "call_mcp_tool":
        args = args if isinstance(args, dict) else {}
        if t3_tool_call(args):
            return {"Arguments": dict(args["Arguments"], arguments=updated)}
        return {"Arguments": updated}
    fields = {v: k for k, v in AGY_TOOLS.get(agy_name, ("", {}))[1].items()}
    out = {fields.get(k, k): v for k, v in updated.items() if not (agy_name == "edit_file" and k == "edits")}
    if agy_name == "edit_file" and isinstance(updated.get("edits"), list):
        out["Edits"] = [{"Target": e.get("old_string", ""), "Replacement": e.get("new_string", "")}
                        for e in updated["edits"] if isinstance(e, dict)]
    return out


def text_of(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(text_of(v) for v in value)
    if isinstance(value, dict):
        return text_of(value.get("text") or value.get("content") or "")
    return ""


def read_rows(path):
    rows = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        pass
    return rows


def ended_in_text(rows):
    last = next((r for r in reversed(rows) if r.get("type") in ("PLANNER_RESPONSE", "USER_INPUT")), None)
    return bool(last) and last.get("type") == "PLANNER_RESPONSE" and not last.get("tool_calls")


def convert_transcript(rows, session):
    """agy's transcript_full.jsonl -> a Claude Code style transcript file. Returns its path."""
    out = []
    for i, row in enumerate(rows):
        kind = row.get("type")
        if kind == "USER_INPUT":
            text = text_of(row.get("content"))
            m = re.search(r"<USER_REQUEST>\n?(.*?)\n?</USER_REQUEST>", text, re.S)
            out.append({"type": "user", "sessionId": session,
                        "message": {"role": "user", "content": m.group(1) if m else text}})
        elif kind == "PLANNER_RESPONSE":
            blocks = []
            if row.get("content"):
                blocks.append({"type": "text", "text": text_of(row.get("content"))})
            for j, call in enumerate(row.get("tool_calls") or []):
                name, tool_input = to_claude_tool_from_agy(call if isinstance(call, dict) else {})
                blocks.append({"type": "tool_use", "id": "agy_%d_%d" % (i, j), "name": name, "input": tool_input})
            out.append({"type": "assistant", "sessionId": session, "message": {"role": "assistant", "content": blocks}})
        elif kind == "GENERIC" and row.get("content") is not None:
            out.append({"type": "user", "sessionId": session, "message": {"role": "user", "content": [
                {"type": "tool_result", "content": text_of(row.get("content")), "is_error": bool(row.get("error"))}]}})
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    path = os.path.join(STATE_DIR, re.sub(r"[^A-Za-z0-9_-]", "_", session) + ".jsonl")
    tmp = path + ".%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as f:
        for entry in out:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    os.replace(tmp, path)
    return path


def last_answer(rows):
    """Text of the last answer after the last user input (not a note written before a tool call)."""
    last = None
    for row in rows:
        if row.get("type") == "USER_INPUT":
            last = None
        elif row.get("type") == "PLANNER_RESPONSE":
            text = text_of(row.get("content"))
            last = None if row.get("tool_calls") else (text if text.strip() else last)
    return last


# ---------------------------------------------------------------- running hooks (agy)

class Result:
    def __init__(self, command, code, out, err):
        self.command, self.code, self.out, self.err = command, code, out, err
        try:
            parsed = json.loads(out) if out.strip() else None
        except ValueError:
            parsed = None
        self.json = parsed if isinstance(parsed, dict) else None
        hso = (self.json or {}).get("hookSpecificOutput")
        self.hso = hso if isinstance(hso, dict) else {}

    def blocked(self):
        """The reason when the hook blocks (exit 2 or {"decision": "block"}), else None."""
        if self.code == 2:
            return self.err.strip() or "blocked by hook: " + self.command
        if self.code == 0 and self.json and self.json.get("decision") == "block":
            return str(self.json.get("reason") or "blocked by hook: " + self.command)
        return None

    def context(self, plain_stdout=False):
        """additionalContext, or plain stdout for events where Claude Code shows it to the model."""
        if self.code != 0:
            return ""
        if self.hso.get("additionalContext"):
            return str(self.hso["additionalContext"])
        if plain_stdout and self.json is None:
            return self.out.strip()
        return ""

    def stop_all(self):
        if self.code == 0 and self.json and self.json.get("continue") is False:
            return str(self.json.get("stopReason") or "stopped by hook: " + self.command)
        return None


def run_one(hook, payload, env):
    command = hook["command"]
    timeout = hook.get("timeout") or DEFAULT_TIMEOUT
    if hook.get("async"):
        p = subprocess.Popen(command, shell=True, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, env=env, start_new_session=True)
        try:
            p.stdin.write(payload.encode())
            p.stdin.close()
        except OSError:
            pass
        return Result(command, 0, "", "")
    try:
        r = subprocess.run(command, shell=True, input=payload, capture_output=True, text=True,
                           timeout=timeout, env=env, errors="replace")
    except subprocess.TimeoutExpired:
        log("timed out after %ss: %s" % (timeout, command))
        return Result(command, 1, "", "")
    if r.returncode not in (0, 2) and r.stderr.strip():
        log("%s exited %d: %s" % (command, r.returncode, r.stderr.strip()))
    return Result(command, r.returncode, r.stdout, r.stderr)


def run_all(hooks, payload, project, bridge="agy"):
    if not hooks:
        return []
    env = dict(os.environ, CLAUDE_PROJECT_DIR=project, AGENT_HOOKS_BRIDGE=bridge)
    text = json.dumps(payload, ensure_ascii=False)
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(hooks))) as pool:
        return list(pool.map(lambda h: run_one(h, text, env), hooks))


# ---------------------------------------------------------------- context carried to the next model call (agy)

def stash_path(conversation):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", conversation or ""):
        return None
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    if os.path.islink(STATE_DIR) or os.stat(STATE_DIR).st_uid != os.getuid():
        return None
    return os.path.join(STATE_DIR, conversation + ".context")


def stash(conversation, texts):
    path = stash_path(conversation)
    if path and texts:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(texts) + "\n")


def take_stash(conversation):
    path = stash_path(conversation)
    if not path:
        return ""
    claim = "%s.%d" % (path, os.getpid())
    try:
        os.rename(path, claim)
    except OSError:
        return ""
    with open(claim, encoding="utf-8") as f:
        text = f.read().strip()
    os.remove(claim)
    return text


def inject(texts):
    text = "\n\n".join(t for t in texts if t and t.strip())
    return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]} if text else {}


# ---------------------------------------------------------------- agy event handler

def handle_agy(data):
    event = data.get("hookEventName")
    conversation = data.get("conversationId") or ""
    root = data.get("rootConversationId") or conversation
    workspaces = [w for w in data.get("workspacePaths") or [] if isinstance(w, str) and w]
    project = project_root(data.get("cwd"), workspaces)
    hooks = load_hooks(project)
    agy_transcript = data.get("transcriptPath") or ""
    base = {"session_id": root, "transcript_path": "", "cwd": data.get("cwd") or project,
            "permission_mode": "default", "agy_transcript_path": agy_transcript}
    if conversation != root:
        base["agent_id"] = conversation

    def payload(name, rows=None, **extra):
        if rows is None:
            rows = read_rows(agy_transcript)
        p = dict(base, hook_event_name=name, **extra)
        if agy_transcript:
            try:
                p["transcript_path"] = convert_transcript(rows, conversation or "agy")
            except OSError as e:
                log("cannot write the converted transcript: %s" % e)
        return p

    if event == "PreToolUse":
        call = data.get("toolCall") or {}
        tool, tool_input = to_claude_tool_from_agy(call)
        rule = deny_hit(load_deny_rules(project), tool, tool_input)
        if rule:
            return {"decision": "deny", "reason": "blocked by permissions.deny: " + rule}
        selected = select(hooks, "PreToolUse", tool, tool_input)
        results = run_all(selected, payload("PreToolUse", tool_name=tool, tool_input=tool_input,
                                            tool_use_id=call.get("id") or "") if selected else None, project)
        reasons = [r.blocked() or r.stop_all() for r in results]
        reasons += [str(r.hso.get("permissionDecisionReason") or "denied by hook: " + r.command)
                    for r in results if r.code == 0 and r.hso.get("permissionDecision") == "deny"]
        reasons = [x for x in reasons if x]
        stash(conversation, [r.context() for r in results if r.context()])
        if reasons:
            return {"decision": "deny", "reason": "\n".join(reasons)}
        decisions = [r.hso.get("permissionDecision") for r in results if r.code == 0]
        out = {"decision": "ask" if "ask" in decisions else "allow"}
        updated = {}
        for r in results:
            if r.code == 0 and isinstance(r.hso.get("updatedInput"), dict):
                updated.update(r.hso["updatedInput"])
        if updated:
            out["overwrite"] = to_agy_args(call.get("name"), updated, call.get("args"))
        return out

    if event == "PostToolUse":
        call = data.get("toolCall") or {}
        tool, tool_input = to_claude_tool_from_agy(call)
        error = data.get("error") or ""
        result = data.get("result")
        failed = bool(error) or bool(re.match(r"Command exited with code [1-9]", text_of(result)))
        name = "PostToolUseFailure" if failed else "PostToolUse"
        selected = select(hooks, name, tool, tool_input)
        if not selected:
            return {}
        extra = {"tool_name": tool, "tool_input": tool_input, "tool_use_id": call.get("id") or ""}
        if failed:
            extra["error"] = error or text_of(result)
        else:
            extra["tool_response"] = result if result is not None else {}
        results = run_all(selected, payload(name, **extra), project)
        blocks = [x for x in (r.blocked() or r.stop_all() for r in results) if x]
        stash(conversation, [r.context() for r in results if r.context()])
        if blocks and isinstance(result, str):
            return {"overwriteResult": result + "\n\n" + "\n".join(blocks)}
        stash(conversation, blocks)
        return {}

    if event == "SessionStart":
        selected = select(hooks, "SessionStart", "startup")
        results = run_all(selected, payload("SessionStart", source="startup") if selected else None, project)
        return inject([r.context(plain_stdout=True) for r in results])

    if event == "PreInvocation":
        texts = [take_stash(conversation)]
        if data.get("invocationNum") == 0 and conversation == root:
            selected = select(hooks, "UserPromptSubmit")
            prompt = data.get("lastUserInput") or ""
            results = run_all(selected, payload("UserPromptSubmit", prompt=prompt) if selected else None, project)
            blocks = [x for x in (r.blocked() or r.stop_all() for r in results) if x]
            if blocks:
                return {"terminationBehavior": "terminate",
                        "injectSteps": [{"errorMessage": {"userMessage": "\n".join(blocks)}}]}
            texts += [r.context(plain_stdout=True) for r in results]
        return inject(texts)

    if event == "Stop":
        if data.get("terminationReason") == "ERROR":
            return {}  # Claude Code runs StopFailure, not Stop, when the turn ends in an API error
        name = "SubagentStop" if conversation != root else "Stop"
        selected = select(hooks, name)
        if not selected:
            return {}
        deadline = time.time() + STOP_WAIT
        rows = read_rows(agy_transcript)
        while agy_transcript and not ended_in_text(rows) and time.time() < deadline:
            time.sleep(0.1)
            rows = read_rows(agy_transcript)
        # agy keeps continuationActive false after a "continue" and counts executionNum instead
        active = data.get("continuationActive") is True or (data.get("executionNum") or 0) > 0
        extra = {"stop_hook_active": active}
        answer = last_answer(rows)
        if answer is not None:
            extra["last_assistant_message"] = answer
        results = run_all(selected, payload(name, rows, **extra), project)
        if any(r.stop_all() for r in results):
            return {}
        blocks = [x for x in (r.blocked() for r in results) if x]
        return {"decision": "continue", "reason": "\n".join(blocks)} if blocks else {}

    return {}


def agy_fallback(event):
    """What to answer when this script fails: never block, never break agy's strict JSON."""
    return {"decision": "allow"} if event == "PreToolUse" else {}


# ---------------------------------------------------------------- OpenCode payload conversion & handler

def to_claude_tool_from_opencode(tool_name, args, tool_info=None):
    name = tool_name or ""
    args = args if isinstance(args, dict) else {}
    if name in OPENCODE_TOOLS:
        claude, fields = OPENCODE_TOOLS[name]
        tool_input = {fields.get(k, k): v for k, v in args.items()}
        return claude, tool_input
    if isinstance(tool_info, dict):
        ns = tool_info.get("namespace") or ""
        inner = tool_info.get("name") or ""
        if ns and inner and ns not in OPENCODE_BUILTIN_NAMESPACES and not ns.startswith("opencode."):
            return "mcp__%s__%s" % (ns, inner), dict(args)
    return name, dict(args)


def to_opencode_args(tool_name, raw_input, updated):
    """Merge Claude Code's updatedInput back into OpenCode's original input object."""
    base = dict(raw_input) if isinstance(raw_input, dict) else {}
    fields = OPENCODE_TOOLS.get(tool_name or "", ("", {}))[1]
    reverse = {}
    for src, dst in fields.items():
        if src in base:
            reverse[dst] = src
        elif dst not in reverse:
            reverse[dst] = src
    for k, v in updated.items():
        base[reverse.get(k, k)] = v
    return base


def _opencode_result_text(result):
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        if "content" in result and result["content"] is not None:
            text = text_of(result["content"])
            if text:
                return text
        output = result.get("output")
        if isinstance(output, dict) and isinstance(output.get("output"), str):
            return output["output"]
        if isinstance(output, str):
            return output
    return ""


def _opencode_exit_code(result):
    if not isinstance(result, dict):
        return None
    output = result.get("output")
    if isinstance(output, dict) and isinstance(output.get("exitCode"), int):
        return output["exitCode"]
    metadata = result.get("metadata")
    if isinstance(metadata, dict) and isinstance(metadata.get("exit"), int):
        return metadata["exit"]
    return None


def convert_opencode_transcript(messages, session, root_session):
    """OpenCode session messages -> a Claude Code style transcript file. Returns its path."""
    out = []
    for i, msg in enumerate(messages or []):
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type")
        if kind in ("user", "synthetic"):
            out.append({
                "type": "user",
                "sessionId": root_session,
                "message": {"role": "user", "content": text_of(msg.get("text"))},
            })
        elif kind == "assistant":
            blocks = []
            tool_results = []
            for j, part in enumerate(msg.get("content") or []):
                if not isinstance(part, dict):
                    continue
                ptype = part.get("type")
                if ptype == "text" and part.get("text"):
                    blocks.append({"type": "text", "text": text_of(part.get("text"))})
                elif ptype == "tool":
                    state = part.get("state") if isinstance(part.get("state"), dict) else {}
                    raw_in = state.get("input") if isinstance(state.get("input"), dict) else {}
                    tname, tinput = to_claude_tool_from_opencode(part.get("name"), raw_in)
                    call_id = part.get("id") or ("oc_%d_%d" % (i, j))
                    blocks.append({"type": "tool_use", "id": call_id, "name": tname, "input": tinput})
                    status = state.get("status")
                    if status == "completed":
                        tool_results.append({
                            "type": "tool_result",
                            "tool_use_id": call_id,
                            "content": text_of(state.get("content")),
                            "is_error": False,
                        })
                    elif status == "error":
                        err_obj = state.get("error")
                        err_text = err_obj.get("message") if isinstance(err_obj, dict) else text_of(err_obj)
                        tool_results.append({
                            "type": "tool_result",
                            "tool_use_id": call_id,
                            "content": err_text or "",
                            "is_error": True,
                        })
            if blocks:
                out.append({
                    "type": "assistant",
                    "sessionId": root_session,
                    "message": {"role": "assistant", "content": blocks},
                })
            if tool_results:
                out.append({
                    "type": "user",
                    "sessionId": root_session,
                    "message": {"role": "user", "content": tool_results},
                })
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    path = os.path.join(STATE_DIR, "opencode_" + re.sub(r"[^A-Za-z0-9_-]", "_", session or "session") + ".jsonl")
    tmp = path + ".%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as f:
        for entry in out:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    os.replace(tmp, path)
    return path


def opencode_last_answer(messages):
    """Text of the last assistant answer after the last user/synthetic message."""
    last = None
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type")
        if kind in ("user", "synthetic"):
            last = None
        elif kind == "assistant":
            parts = msg.get("content") if isinstance(msg.get("content"), list) else []
            has_tool = any(isinstance(p, dict) and p.get("type") == "tool" for p in parts)
            texts = [text_of(p.get("text")) for p in parts if isinstance(p, dict) and p.get("type") == "text"]
            joined = "\n".join(t for t in texts if t)
            if joined.strip():
                last = joined
            elif has_tool:
                last = None
    return last


def handle_opencode(data):
    event = data.get("hookEventName")
    session = data.get("sessionID") or ""
    parent = data.get("parentSessionID") or ""
    root = data.get("rootSessionID") or parent or session
    cwd = data.get("cwd") or os.getcwd()
    project_hint = data.get("projectDir") or ""
    project = project_root(cwd, [project_hint] if project_hint else [])
    hooks = load_hooks(project)
    base = {
        "session_id": root,
        "transcript_path": "",
        "cwd": cwd,
        "permission_mode": "default",
    }
    if parent and session != root:
        base["agent_id"] = session
    if data.get("agent"):
        base["agent_type"] = data["agent"]

    def payload(name, **extra):
        return dict(base, hook_event_name=name, **extra)

    if event == "PreToolUse":
        raw_tool = data.get("tool") or ""
        raw_input = data.get("input") if isinstance(data.get("input"), dict) else {}
        tool, tool_input = to_claude_tool_from_opencode(raw_tool, raw_input, data.get("toolInfo"))
        rule = deny_hit(load_deny_rules(project), tool, tool_input)
        if rule:
            return {"decision": "deny", "reason": "blocked by permissions.deny: " + rule}
        selected = select(hooks, "PreToolUse", tool, tool_input, bridge="opencode")
        if not selected:
            return {}
        results = run_all(
            selected,
            payload("PreToolUse", tool_name=tool, tool_input=tool_input, tool_use_id=data.get("callID") or ""),
            project,
            bridge="opencode",
        )
        reasons = [r.blocked() or r.stop_all() for r in results]
        reasons += [
            str(r.hso.get("permissionDecisionReason") or "denied by hook: " + r.command)
            for r in results if r.code == 0 and r.hso.get("permissionDecision") == "deny"
        ]
        reasons = [x for x in reasons if x]
        contexts = [r.context() for r in results if r.context()]
        out = {}
        if contexts:
            out["additionalContext"] = "\n\n".join(contexts)
        if reasons:
            out["decision"] = "deny"
            out["reason"] = "\n".join(reasons)
            return out
        decisions = [(r.hso.get("permissionDecision"), r.hso.get("permissionDecisionReason"))
                     for r in results if r.code == 0 and r.hso.get("permissionDecision") in ("ask", "allow")]
        if any(d == "ask" for d, _ in decisions):
            out["permissionDecision"] = "ask"
            msg = next((str(m) for d, m in decisions if d == "ask" and m), "")
            if msg:
                out["permissionDecisionReason"] = msg
        elif any(d == "allow" for d, _ in decisions):
            out["permissionDecision"] = "allow"
        updated = {}
        for r in results:
            if r.code == 0 and isinstance(r.hso.get("updatedInput"), dict):
                updated.update(r.hso["updatedInput"])
        if updated:
            out["updatedInput"] = to_opencode_args(raw_tool, raw_input, updated)
        return out

    if event == "PostToolUse":
        raw_tool = data.get("tool") or ""
        raw_input = data.get("input") if isinstance(data.get("input"), dict) else {}
        tool, tool_input = to_claude_tool_from_opencode(raw_tool, raw_input, data.get("toolInfo"))
        status = data.get("status") or "completed"
        result = data.get("result")
        error = data.get("error") or ""
        exit_code = _opencode_exit_code(result) if raw_tool in ("shell", "bash") else None
        failed = status == "error" or (isinstance(exit_code, int) and exit_code != 0)
        name = "PostToolUseFailure" if failed else "PostToolUse"
        selected = select(hooks, name, tool, tool_input, bridge="opencode")
        if not selected:
            return {}
        extra = {"tool_name": tool, "tool_input": tool_input, "tool_use_id": data.get("callID") or ""}
        if failed:
            extra["error"] = error or _opencode_result_text(result) or ("Command exited with code %s" % exit_code)
        else:
            extra["tool_response"] = result if result is not None else {}
        results = run_all(selected, payload(name, **extra), project, bridge="opencode")
        blocks = [x for x in (r.blocked() or r.stop_all() for r in results) if x]
        contexts = [r.context() for r in results if r.context()]
        combined = "\n\n".join(blocks + contexts)
        if not combined:
            return {}
        if status == "completed":
            return {"appendText": combined}
        return {"additionalContext": combined}

    if event == "UserPromptSubmit":
        selected = select(hooks, "UserPromptSubmit", bridge="opencode")
        if not selected:
            return {}
        prompt = data.get("prompt") or ""
        results = run_all(selected, payload("UserPromptSubmit", prompt=prompt), project, bridge="opencode")
        blocks = [x for x in (r.blocked() or r.stop_all() for r in results) if x]
        if blocks:
            return {"blocked": True, "reason": "\n".join(blocks)}
        contexts = [r.context(plain_stdout=True) for r in results if r.context(plain_stdout=True)]
        return {"additionalContext": "\n\n".join(contexts)} if contexts else {}

    if event == "SessionStart":
        source = data.get("source") or "startup"
        selected = select(hooks, "SessionStart", source, bridge="opencode")
        if not selected:
            return {}
        results = run_all(selected, payload("SessionStart", source=source), project, bridge="opencode")
        contexts = [r.context(plain_stdout=True) for r in results if r.context(plain_stdout=True)]
        return {"additionalContext": "\n\n".join(contexts)} if contexts else {}

    if event == "Stop":
        name = "SubagentStop" if parent else "Stop"
        selected = select(hooks, name, bridge="opencode")
        if not selected:
            return {}
        messages = data.get("messages") if isinstance(data.get("messages"), list) else []
        extra = {"stop_hook_active": bool(data.get("stopHookActive"))}
        if messages:
            try:
                extra["transcript_path"] = convert_opencode_transcript(messages, session, root)
            except OSError as e:
                log("cannot write the converted transcript: %s" % e)
            answer = opencode_last_answer(messages)
            if answer is not None:
                extra["last_assistant_message"] = answer
        results = run_all(selected, payload(name, **extra), project, bridge="opencode")
        if any(r.stop_all() for r in results):
            return {}
        blocks = [x for x in (r.blocked() for r in results) if x]
        return {"decision": "continue", "reason": "\n".join(blocks)} if blocks else {}

    if event == "PreCompact":
        trigger = data.get("trigger") or "auto"
        selected = select(hooks, "PreCompact", trigger, bridge="opencode")
        if not selected:
            return {}
        results = run_all(selected, payload("PreCompact", trigger=trigger), project, bridge="opencode")
        contexts = [r.context(plain_stdout=True) for r in results if r.context(plain_stdout=True)]
        return {"additionalContext": "\n\n".join(contexts)} if contexts else {}

    if event == "PostCompact":
        trigger = data.get("trigger") or "auto"
        selected = select(hooks, "PostCompact", trigger, bridge="opencode")
        if selected:
            run_all(selected, payload("PostCompact", trigger=trigger), project, bridge="opencode")
        return {}

    if event == "StopFailure":
        selected = select(hooks, "StopFailure", bridge="opencode")
        if selected:
            extra = {}
            if data.get("error") is not None:
                extra["error"] = data["error"]
            run_all(selected, payload("StopFailure", **extra), project, bridge="opencode")
        return {}

    if event == "SessionEnd":
        selected = select(hooks, "SessionEnd", bridge="opencode")
        if selected:
            run_all(selected, payload("SessionEnd", reason=data.get("reason") or "other"), project, bridge="opencode")
        return {}

    return {}


def cmd_run(args):
    if args.agent not in ("agy", "opencode"):
        log("unsupported agent for `run`: %s" % args.agent)
        sys.exit(2)
    raw = sys.stdin.read()
    try:
        data = json.loads(raw)
    except ValueError:
        log("%s sent input that is not JSON" % args.agent)
        print("{}")
        return
    event = data.get("hookEventName") if isinstance(data, dict) else None
    try:
        out = handle_agy(data) if args.agent == "agy" else handle_opencode(data)
    except Exception as e:  # a bug here must not stop the agent
        log("internal error in %s (%s): %r" % (event, args.agent, e))
        out = agy_fallback(event) if args.agent == "agy" else {}
    print(json.dumps(out, ensure_ascii=False))


# ---------------------------------------------------------------- Grok Build / Cursor wrapper (`exec`)

def normalize_exec_payload(data, env):
    """Normalize a Grok Build or Cursor payload to Claude Code's shape.

    Returns (normalized_dict_or_None, bridge_name_or_None, reverse_key_map, skip_hook).
    When normalized_dict is None and skip_hook is False, the payload is already Claude Code's
    and should be passed through untouched.
    """
    if not isinstance(data, dict):
        return None, None, {}, False

    is_grok = bool(env.get("GROK_HOOK_EVENT"))
    is_cursor = bool(env.get("CURSOR_VERSION")) or "cursor_version" in data

    raw_event = data.get("hook_event_name") or data.get("hookEventName") or ""
    mapped_event = EVENT_NAMES.get(raw_event, raw_event)
    event_changed = mapped_event != raw_event

    raw_tool = data.get("tool_name")
    if raw_tool is None:
        raw_tool = data.get("toolName") or ""

    raw_input = data.get("tool_input")
    if raw_input is None:
        raw_input = data.get("toolInput")
    parsed_input = raw_input
    if isinstance(raw_input, str):
        try:
            maybe = json.loads(raw_input)
            if isinstance(maybe, dict):
                parsed_input = maybe
        except ValueError:
            pass

    field_map = {}
    mapped_tool = raw_tool
    if raw_tool in GROK_TOOLS:
        mapped_tool, field_map = GROK_TOOLS[raw_tool]
    elif raw_tool.startswith("MCP:"):
        mcp_tool = raw_tool[4:]
        server = data.get("mcp_server_name") or ""
        mapped_tool = ("mcp__%s__%s" % (server, mcp_tool)) if server else ("mcp__" + mcp_tool)
    elif "__" in raw_tool and not raw_tool.startswith("mcp__"):
        mapped_tool = "mcp__" + raw_tool

    tool_changed = mapped_tool != raw_tool
    input_needs_map = isinstance(parsed_input, dict) and any(
        src in parsed_input and dst not in parsed_input for src, dst in field_map.items()
    )
    camel_only_keys = any(
        camel in data and snake not in data
        for camel, snake in (
            ("toolName", "tool_name"),
            ("toolInput", "tool_input"),
            ("toolResult", "tool_response"),
            ("sessionId", "session_id"),
            ("hookEventName", "hook_event_name"),
        )
    )

    if not (is_grok or is_cursor or event_changed or tool_changed or input_needs_map or camel_only_keys):
        return None, None, {}, False

    # Grok fires an extra observe-only Stop at session teardown (reason != "end_turn").
    if is_grok and mapped_event == "Stop":
        reason = data.get("reason")
        if reason and reason != "end_turn":
            return None, "grok", {}, True

    out = dict(data)
    if mapped_event:
        out["hook_event_name"] = mapped_event
    if "session_id" not in out:
        sid = out.get("sessionId") or out.get("conversation_id")
        if sid is not None:
            out["session_id"] = sid
    if "cwd" not in out:
        roots = out.get("workspace_roots")
        if isinstance(roots, list) and roots:
            out["cwd"] = roots[0]
    for src, dst in (
        ("toolUseId", "tool_use_id"),
        ("transcriptPath", "transcript_path"),
        ("permissionMode", "permission_mode"),
        ("stopHookActive", "stop_hook_active"),
        ("lastAssistantMessage", "last_assistant_message"),
        ("toolResult", "tool_response"),
        ("tool_output", "tool_response"),
        ("subagentType", "agent_type"),
        ("subagent_type", "agent_type"),
    ):
        if dst not in out and src in out:
            out[dst] = out[src]
    if "stop_hook_active" not in out and isinstance(out.get("loop_count"), int):
        out["stop_hook_active"] = out["loop_count"] > 0
    if "last_assistant_message" not in out:
        if raw_event == "afterAgentResponse" and "text" in out:
            out["last_assistant_message"] = out["text"]
        elif raw_event == "subagentStop" and "summary" in out:
            out["last_assistant_message"] = out["summary"]

    if mapped_tool:
        out["tool_name"] = mapped_tool

    reverse_map = {}
    if isinstance(parsed_input, dict):
        ti = dict(parsed_input)
        for src, dst in field_map.items():
            if src in ti and dst not in ti:
                ti[dst] = ti[src]
                reverse_map[dst] = src
        out["tool_input"] = ti
    elif parsed_input is not None and "tool_input" not in out:
        out["tool_input"] = parsed_input

    bridge = "cursor" if is_cursor else "grok"
    return out, bridge, reverse_map, False


def rewrite_updated_input(stdout_bytes, reverse_map):
    """Map Claude Code keys in hookSpecificOutput.updatedInput back to the agent's original keys."""
    if not reverse_map or not stdout_bytes or not stdout_bytes.strip():
        return stdout_bytes
    try:
        parsed = json.loads(stdout_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return stdout_bytes
    if not isinstance(parsed, dict):
        return stdout_bytes
    hso = parsed.get("hookSpecificOutput")
    if not isinstance(hso, dict) or not isinstance(hso.get("updatedInput"), dict):
        return stdout_bytes
    updated = hso["updatedInput"]
    changed = False
    new_updated = {}
    for k, v in updated.items():
        if k not in reverse_map:
            new_updated[k] = v
    for dst, src in reverse_map.items():
        if dst in updated:
            new_updated[src] = updated[dst]
            changed = True
    if not changed:
        return stdout_bytes
    hso["updatedInput"] = new_updated
    return (json.dumps(parsed, ensure_ascii=False) + "\n").encode("utf-8")


def cmd_exec(args):
    cmd_parts = list(args.command)
    if cmd_parts and cmd_parts[0] == "--":
        cmd_parts = cmd_parts[1:]
    if not cmd_parts:
        log("exec requires a command after --")
        sys.exit(2)
    command = cmd_parts[0] if len(cmd_parts) == 1 else " ".join(shlex.quote(c) for c in cmd_parts)

    raw_bytes = sys.stdin.buffer.read()
    forward_bytes = raw_bytes
    env = dict(os.environ)
    reverse_map = {}

    if raw_bytes.strip():
        try:
            data = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            data = None
        if isinstance(data, dict):
            normalized, bridge, reverse_map, skip = normalize_exec_payload(data, env)
            if skip:
                sys.exit(0)
            if normalized is not None:
                forward_bytes = (json.dumps(normalized, ensure_ascii=False) + "\n").encode("utf-8")
                if bridge:
                    env["AGENT_HOOKS_BRIDGE"] = bridge
                if "CLAUDE_PROJECT_DIR" not in env:
                    proj = normalized.get("workspaceRoot") or normalized.get("cwd")
                    if proj:
                        env["CLAUDE_PROJECT_DIR"] = str(proj)

    try:
        r = subprocess.run(command, shell=True, input=forward_bytes, capture_output=True, env=env)
    except OSError as e:
        log("failed to run hook %r: %s" % (command, e))
        sys.exit(0)

    out_bytes = rewrite_updated_input(r.stdout, reverse_map) if r.returncode == 0 else r.stdout
    if out_bytes:
        sys.stdout.buffer.write(out_bytes)
        sys.stdout.buffer.flush()
    if r.stderr:
        sys.stderr.buffer.write(r.stderr)
        sys.stderr.buffer.flush()
    sys.exit(r.returncode)


# ---------------------------------------------------------------- install / uninstall / list

def install_script():
    os.makedirs(INSTALL_DIR, exist_ok=True)
    target = os.path.join(INSTALL_DIR, SCRIPT_NAME)
    if os.path.realpath(__file__) != os.path.realpath(target):
        shutil.copyfile(__file__, target)
    return target


def agy_hooks_file(project):
    if project:
        return os.path.join(project, ".agents", "hooks.json")
    home = os.environ.get("GEMINI_HOME") or os.path.expanduser("~/.gemini")
    return os.path.join(home, "config", "hooks.json")


def agy_entries(command):
    hook = {"type": "command", "command": command, "timeout": AGY_TIMEOUT}
    return {
        "PreToolUse": [{"matcher": "*", "hooks": [hook]}],
        "PostToolUse": [{"matcher": "*", "hooks": [hook]}],
        "PreInvocation": [hook],
        "Stop": [hook],
        "SessionStart": [hook],
    }


def opencode_config_dir():
    return os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "opencode")


def opencode_plugin_file(project):
    if project:
        return os.path.join(project, ".opencode", "plugins", OPENCODE_PLUGIN_NAME)
    return os.path.join(opencode_config_dir(), "plugins", OPENCODE_PLUGIN_NAME)


def opencode_plugin_source(python_bin, script_path):
    """Generate a zero-dependency OpenCode 2.x local plugin that delegates to `run opencode`."""
    return (
        "// Generated by agent-hooks-bridge. Do not edit by hand; re-run `agent-hooks-bridge install opencode`.\n"
        'import { spawn } from "node:child_process";\n\n'
        "const PYTHON_BIN = " + json.dumps(python_bin) + ";\n"
        "const BRIDGE_SCRIPT = " + json.dumps(script_path) + ";\n\n"
        "function callBridge(payload) {\n"
        "  return new Promise((resolve) => {\n"
        "    let settled = false;\n"
        "    const finish = (value) => {\n"
        "      if (!settled) {\n"
        "        settled = true;\n"
        "        resolve(value);\n"
        "      }\n"
        "    };\n"
        "    let child;\n"
        "    try {\n"
        '      child = spawn(PYTHON_BIN, [BRIDGE_SCRIPT, "run", "opencode"], { stdio: ["pipe", "pipe", "pipe"] });\n'
        "    } catch {\n"
        "      finish({});\n"
        "      return;\n"
        "    }\n"
        '    let stdout = "";\n'
        '    child.stdout.setEncoding("utf8");\n'
        '    child.stdout.on("data", (chunk) => { stdout += chunk; });\n'
        '    child.on("error", () => finish({}));\n'
        '    child.on("close", (code) => {\n'
        "      if (code !== 0 || !stdout.trim()) {\n"
        "        finish({});\n"
        "        return;\n"
        "      }\n"
        "      try {\n"
        "        const parsed = JSON.parse(stdout);\n"
        '        finish(parsed && typeof parsed === "object" ? parsed : {});\n'
        "      } catch {\n"
        "        finish({});\n"
        "      }\n"
        "    });\n"
        '    child.stdin.on("error", () => {});\n'
        "    try {\n"
        "      child.stdin.end(JSON.stringify(payload));\n"
        "    } catch {\n"
        "      finish({});\n"
        "    }\n"
        "  });\n"
        "}\n\n"
        "export default {\n"
        '  id: "agent-hooks-bridge",\n'
        "  async setup(ctx) {\n"
        "    const startedSessions = new Set();\n"
        "    const sessionStartContexts = new Map();\n"
        "    const pendingContexts = new Map();\n"
        "    const pendingPermissions = new Map();\n"
        "    const stopHookActive = new Set();\n"
        "    const ac = new AbortController();\n\n"
        "    const pushContext = (sessionID, text) => {\n"
        "      if (!sessionID || !text) return;\n"
        "      const list = pendingContexts.get(sessionID) || [];\n"
        "      list.push(text);\n"
        "      pendingContexts.set(sessionID, list);\n"
        "    };\n\n"
        "    const takeContext = (sessionID) => {\n"
        "      const list = pendingContexts.get(sessionID);\n"
        "      if (!list || list.length === 0) return \"\";\n"
        "      pendingContexts.delete(sessionID);\n"
        '      return list.filter(Boolean).join("\\n\\n");\n'
        "    };\n\n"
        "    const getSessionMeta = async (sessionID, fallbackDir, fallbackAgent) => {\n"
        "      const locDir = (ctx.location && ctx.location.directory) || process.cwd();\n"
        "      const projDir = (ctx.location && ctx.location.project && ctx.location.project.directory) || locDir;\n"
        '      let cwd = fallbackDir || locDir;\n'
        '      let parentSessionID = "";\n'
        "      let rootSessionID = sessionID || \"\";\n"
        '      let agent = fallbackAgent || "";\n'
        "      if (sessionID) {\n"
        "        try {\n"
        "          const info = await ctx.session.get({ sessionID });\n"
        "          if (info) {\n"
        "            if (info.location && info.location.directory) cwd = info.location.directory;\n"
        "            if (info.parentID) parentSessionID = info.parentID;\n"
        "            if (info.agent && !agent) agent = info.agent;\n"
        "            let cur = info.parentID;\n"
        "            for (let depth = 0; cur && depth < 4; depth++) {\n"
        "              rootSessionID = cur;\n"
        "              try {\n"
        "                const p = await ctx.session.get({ sessionID: cur });\n"
        "                cur = p && p.parentID ? p.parentID : \"\";\n"
        "              } catch {\n"
        "                break;\n"
        "              }\n"
        "            }\n"
        "          }\n"
        "        } catch {}\n"
        "      }\n"
        "      return { sessionID: sessionID || \"\", parentSessionID, rootSessionID, cwd, projectDir: projDir, agent };\n"
        "    };\n\n"
        "    const toolInfoOf = (ev) =>\n"
        "      ev.info\n"
        '        ? { name: ev.info.name || "", namespace: (ev.info.options && ev.info.options.namespace) || "" }\n'
        "        : null;\n\n"
        '    await ctx.session.hook("prompt", async (ev) => {\n'
        "      stopHookActive.delete(ev.sessionID);\n"
        "      const meta = await getSessionMeta(ev.sessionID);\n"
        "      const resp = await callBridge({\n"
        '        hookEventName: "UserPromptSubmit",\n'
        "        ...meta,\n"
        '        prompt: (ev.prompt && ev.prompt.text) || "",\n'
        "      });\n"
        "      if (resp.blocked) {\n"
        '        throw new Error(resp.reason || "blocked by hook");\n'
        "      }\n"
        "      if (resp.additionalContext) {\n"
        "        pushContext(ev.sessionID, resp.additionalContext);\n"
        "      }\n"
        "    });\n\n"
        '    await ctx.session.hook("context", async (ev) => {\n'
        "      if (ev.sessionID && !startedSessions.has(ev.sessionID)) {\n"
        "        startedSessions.add(ev.sessionID);\n"
        "        const meta = await getSessionMeta(ev.sessionID, null, ev.agent);\n"
        "        const resp = await callBridge({\n"
        '          hookEventName: "SessionStart",\n'
        "          ...meta,\n"
        '          source: "startup",\n'
        "        });\n"
        "        if (resp.additionalContext) {\n"
        "          sessionStartContexts.set(ev.sessionID, resp.additionalContext);\n"
        "        }\n"
        "      }\n"
        "      const startCtx = sessionStartContexts.get(ev.sessionID);\n"
        "      if (startCtx) {\n"
        '        ev.system.push({ type: "text", text: startCtx });\n'
        "      }\n"
        "      const queued = takeContext(ev.sessionID);\n"
        "      if (queued) {\n"
        '        ev.system.push({ type: "text", text: queued });\n'
        "      }\n"
        "    });\n\n"
        '    await ctx.tool.hook("execute.before", async (ev) => {\n'
        "      const meta = await getSessionMeta(ev.sessionID, null, ev.agent);\n"
        "      const resp = await callBridge({\n"
        '        hookEventName: "PreToolUse",\n'
        "        ...meta,\n"
        "        tool: ev.tool,\n"
        "        toolInfo: toolInfoOf(ev),\n"
        "        callID: ev.id,\n"
        "        codemode: Boolean(ev.codemode),\n"
        "        input: ev.input,\n"
        "      });\n"
        "      if (resp.additionalContext) {\n"
        "        pushContext(ev.sessionID, resp.additionalContext);\n"
        "      }\n"
        '      if (resp.decision === "deny") {\n'
        '        throw new Error(resp.reason || "blocked by hook");\n'
        "      }\n"
        '      if (resp.updatedInput && typeof resp.updatedInput === "object") {\n'
        "        ev.input = resp.updatedInput;\n"
        "      }\n"
        '      if (resp.permissionDecision === "ask" || resp.permissionDecision === "allow") {\n'
        "        pendingPermissions.set(ev.id, {\n"
        "          effect: resp.permissionDecision,\n"
        "          message: resp.permissionDecisionReason || undefined,\n"
        "        });\n"
        "      }\n"
        "    });\n\n"
        '    await ctx.permission.hook("evaluate", (ev) => {\n'
        '      if (ev.source && ev.source.type === "tool" && pendingPermissions.has(ev.source.id)) {\n'
        "        const p = pendingPermissions.get(ev.source.id);\n"
        "        pendingPermissions.delete(ev.source.id);\n"
        "        ev.effect = p.effect;\n"
        "        if (p.message) ev.message = p.message;\n"
        "      }\n"
        "    });\n\n"
        '    await ctx.tool.hook("execute.after", async (ev) => {\n'
        "      pendingPermissions.delete(ev.id);\n"
        "      const meta = await getSessionMeta(ev.sessionID, null, ev.agent);\n"
        "      const payload = {\n"
        '        hookEventName: "PostToolUse",\n'
        "        ...meta,\n"
        "        tool: ev.tool,\n"
        "        toolInfo: toolInfoOf(ev),\n"
        "        callID: ev.id,\n"
        "        codemode: Boolean(ev.codemode),\n"
        "        input: ev.input,\n"
        "        status: ev.status,\n"
        "      };\n"
        '      if (ev.status === "completed") {\n'
        "        payload.result = ev.result;\n"
        "      } else {\n"
        '        payload.error = ev.error ? (typeof ev.error === "string" ? ev.error : (ev.error.message || String(ev.error))) : "tool execution failed";\n'
        "      }\n"
        "      const resp = await callBridge(payload);\n"
        '      if (ev.status === "completed" && resp.appendText) {\n'
        "        const cur = ev.result && ev.result.content;\n"
        "        let nextContent;\n"
        "        if (Array.isArray(cur)) {\n"
        '          nextContent = [...cur, { type: "text", text: resp.appendText }];\n'
        '        } else if (typeof cur === "string") {\n'
        '          nextContent = cur ? cur + "\\n\\n" + resp.appendText : resp.appendText;\n'
        "        } else {\n"
        '          nextContent = [{ type: "text", text: resp.appendText }];\n'
        "        }\n"
        "        ev.result = { ...(ev.result || {}), content: nextContent };\n"
        "      }\n"
        "      if (resp.additionalContext) {\n"
        "        pushContext(ev.sessionID, resp.additionalContext);\n"
        "      }\n"
        "    });\n\n"
        '    await ctx.session.hook("compaction", async (ev) => {\n'
        "      const meta = await getSessionMeta(ev.sessionID, null, ev.agent);\n"
        "      const resp = await callBridge({\n"
        '        hookEventName: "PreCompact",\n'
        "        ...meta,\n"
        '        trigger: "auto",\n'
        "      });\n"
        "      if (resp.additionalContext) {\n"
        '        ev.system.push({ type: "text", text: resp.additionalContext });\n'
        "      }\n"
        "    });\n\n"
        "    try {\n"
        '      await ctx.session.hook("experimental.idle", async (ev) => {\n'
        "        if (Array.isArray(ev.background) && ev.background.some((b) => b && b.sessionID === ev.sessionID)) {\n"
        "          return;\n"
        "        }\n"
        "        const meta = await getSessionMeta(ev.sessionID);\n"
        "        let messages = [];\n"
        "        try {\n"
        "          messages = await ctx.session.context({ sessionID: ev.sessionID });\n"
        "        } catch {}\n"
        "        const wasActive = stopHookActive.has(ev.sessionID);\n"
        "        const resp = await callBridge({\n"
        '          hookEventName: "Stop",\n'
        "          ...meta,\n"
        "          stopHookActive: wasActive,\n"
        "          messages,\n"
        "        });\n"
        '        if (resp.decision === "continue" && resp.reason) {\n'
        "          stopHookActive.add(ev.sessionID);\n"
        "          await ctx.session.synthetic({ sessionID: ev.sessionID, text: resp.reason });\n"
        "        } else {\n"
        "          stopHookActive.delete(ev.sessionID);\n"
        "        }\n"
        "      });\n"
        "    } catch {}\n\n"
        "    void (async () => {\n"
        "      try {\n"
        "        for await (const ev of ctx.event.subscribe({\n"
        '          types: ["session.deleted", "session.execution.failed", "session.compaction.ended"],\n'
        "          signal: ac.signal,\n"
        "        })) {\n"
        '          const sid = (ev.data && ev.data.sessionID) || "";\n'
        "          const loc = (ev.location && ev.location.directory) || null;\n"
        '          if (ev.type === "session.deleted") {\n'
        "            startedSessions.delete(sid);\n"
        "            sessionStartContexts.delete(sid);\n"
        "            pendingContexts.delete(sid);\n"
        "            stopHookActive.delete(sid);\n"
        "            const meta = await getSessionMeta(sid, loc);\n"
        '            await callBridge({ hookEventName: "SessionEnd", ...meta, reason: "other" });\n'
        '          } else if (ev.type === "session.execution.failed") {\n'
        "            stopHookActive.delete(sid);\n"
        "            const meta = await getSessionMeta(sid, loc);\n"
        '            await callBridge({ hookEventName: "StopFailure", ...meta, error: ev.data && ev.data.error });\n'
        '          } else if (ev.type === "session.compaction.ended") {\n'
        "            const meta = await getSessionMeta(sid, loc);\n"
        "            await callBridge({\n"
        '              hookEventName: "PostCompact",\n'
        "              ...meta,\n"
        '              trigger: (ev.data && ev.data.reason) || "auto",\n'
        "            });\n"
        "          }\n"
        "        }\n"
        "      } catch {}\n"
        "    })();\n\n"
        "    return () => ac.abort();\n"
        "  },\n"
        "};\n"
    )


def grok_target_settings(project):
    if project:
        candidates = [
            os.path.join(project, ".claude", "settings.json"),
            os.path.join(project, ".claude", "settings.local.json"),
        ]
    else:
        cfg = claude_config_dir()
        candidates = [
            os.path.join(cfg, "settings.json"),
            os.path.join(cfg, "settings.local.json"),
        ]
    return [p for p in candidates if os.path.exists(p)]


def transform_settings_commands(path, transform_fn):
    """Apply `transform_fn(command) -> new_command` to every command hook in a Claude settings file.

    Returns (changed_count, total_command_hooks). Creates a .bak backup before modifying.
    """
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        return 0, 0
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return 0, 0
    changed = 0
    total = 0
    for groups in hooks.values():
        for group in groups if isinstance(groups, list) else []:
            if not isinstance(group, dict):
                continue
            for hook in group.get("hooks") or []:
                if not isinstance(hook, dict):
                    continue
                if hook.get("type", "command") != "command":
                    continue
                if "args" in hook:
                    continue
                cmd = hook.get("command")
                if not isinstance(cmd, str) or not cmd.strip():
                    continue
                total += 1
                new_cmd = transform_fn(cmd)
                if new_cmd != cmd:
                    hook["command"] = new_cmd
                    changed += 1
    if changed:
        shutil.copyfile(path, path + ".bak")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")
    return changed, total


def cmd_install(args):
    project = os.getcwd() if args.project else None
    target = install_script()
    python_bin = sys.executable if args.pin_python else "python3"

    if args.agent == "agy":
        path = agy_hooks_file(project)
        try:
            with open(path, encoding="utf-8") as f:
                config = json.load(f)
            shutil.copyfile(path, path + ".bak")
        except FileNotFoundError:
            config = {}
        run_cmd = "%s %s run agy" % (shlex.quote(python_bin), shlex.quote(target))
        config[GROUP] = agy_entries(run_cmd)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2, ensure_ascii=False)
            f.write("\n")
        print("installed (agy): %s -> %s" % (path, target))
        others = [k for k in config if k != GROUP]
        if others:
            print("other hook groups in that file still run as well: " + ", ".join(others))
        count = sum(len(v) for v in load_hooks(project or os.getcwd()).values())
        print("Claude Code hooks found now: %d (run `%s list` to see them)" % (count, CLI_NAME))
        return

    if args.agent == "grok":
        files = grok_target_settings(project)
        if not files:
            scope = "project (.claude/settings.json)" if project else claude_config_dir()
            print("no Claude Code settings files found in %s" % scope)
            return
        total_changed = 0
        total_hooks = 0
        for path in files:
            changed, total = transform_settings_commands(
                path, lambda cmd: wrap_command(python_bin, target, base_command(cmd)))
            total_changed += changed
            total_hooks += total
            if changed:
                print("wrapped %d/%d command hook(s) in %s (backup: %s.bak)" % (changed, total, path, path))
            elif total:
                print("already up to date (%d command hook(s)) in %s" % (total, path))
        if total_hooks == 0:
            print("no command hooks found to wrap")
        else:
            print("bridge script: %s" % target)
        return

    if args.agent == "opencode":
        path = opencode_plugin_file(project)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.exists(path):
            shutil.copyfile(path, path + ".bak")
        with open(path, "w", encoding="utf-8") as f:
            f.write(opencode_plugin_source(python_bin, target))
        print("installed (opencode): %s -> %s" % (path, target))
        count = sum(len(v) for v in load_hooks(project or os.getcwd()).values())
        print("Claude Code hooks found now: %d (run `%s list` to see them)" % (count, CLI_NAME))
        return


def cmd_uninstall(args):
    project = os.getcwd() if args.project else None

    if args.agent == "agy":
        path = agy_hooks_file(project)
        try:
            with open(path, encoding="utf-8") as f:
                config = json.load(f)
        except FileNotFoundError:
            print("nothing to remove: %s does not exist" % path)
            return
        if config.pop(GROUP, None) is None:
            print("nothing to remove in %s" % path)
            return
        with open(path, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2, ensure_ascii=False)
            f.write("\n")
        print("removed from %s" % path)
        return

    if args.agent == "grok":
        files = grok_target_settings(project)
        if not files:
            print("nothing to unwrap: no Claude Code settings files found")
            return
        total_changed = 0
        for path in files:
            changed, _ = transform_settings_commands(path, base_command)
            total_changed += changed
            if changed:
                print("unwrapped %d hook(s) in %s (backup: %s.bak)" % (changed, path, path))
        if total_changed == 0:
            print("nothing to unwrap")
        return

    if args.agent == "opencode":
        path = opencode_plugin_file(project)
        if not os.path.exists(path):
            print("nothing to remove: %s does not exist" % path)
            return
        os.remove(path)
        print("removed %s" % path)
        return


def cmd_list(_args):
    project = project_root(os.getcwd(), [])
    print("settings read (in order):")
    for path in settings_files(project):
        print("  %s %s" % ("✓" if os.path.exists(path) else "-", path))
    hooks = load_hooks(project)
    if not hooks:
        print("\nno Claude Code hooks found")
        return
    for event, items in hooks.items():
        notes = []
        if event not in AGY_SUPPORTED_EVENTS:
            notes.append("agy: unsupported event")
        if event not in GROK_SUPPORTED_EVENTS:
            notes.append("grok: unsupported event")
        if event not in OPENCODE_SUPPORTED_EVENTS:
            notes.append("opencode: unsupported event")
        suffix = ("   (%s)" % "; ".join(notes)) if notes else ""
        print("\n%s%s" % (event, suffix))
        for matcher, hook in items:
            agy_matched = (
                [k for k, v in AGY_TOOLS.items() if matcher_hits(matcher, v[0])]
                if matcher not in ("", "*") else ["*"]
            )
            opencode_matched = (
                [k for k, v in OPENCODE_TOOLS.items() if matcher_hits(matcher, v[0])]
                if matcher not in ("", "*") else ["*"]
            )
            kind = hook.get("type", "command")
            raw_cmd = hook.get("command") or ""
            wrapped = unwrap_command(raw_cmd) is not None
            line = base_command(raw_cmd) if kind == "command" else "(%s hook)" % kind
            tags = []
            if kind != "command":
                tags.append("agy/opencode: skipped")
            else:
                if wrapped:
                    tags.append("grok: wrapped")
                else:
                    tags.append("grok: not wrapped")
                if hook.get("asyncRewake"):
                    tags.append("agy/opencode: skipped (asyncRewake)")
                if hook.get("if"):
                    tags.append("grok: skipped (if rule)")
            tag_text = "   [%s]" % ", ".join(tags) if tags else ""
            print("  [%s -> agy: %s; opencode: %s] %s%s" % (
                matcher or "*",
                ", ".join(agy_matched) or "-",
                ", ".join(opencode_matched) or "-",
                line,
                tag_text,
            ))


def main():
    parser = argparse.ArgumentParser(prog=CLI_NAME, description=__doc__.split("\n")[0])
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("run", help="hook entry point called by an agent (agy, opencode)")
    p.add_argument("agent", choices=["agy", "opencode"], help="agent calling this bridge")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("exec", help="wrapper that normalizes Grok Build / Cursor payloads for a hook")
    p.add_argument("command", nargs=argparse.REMAINDER, help="-- <command>")
    p.set_defaults(func=cmd_exec)

    p = sub.add_parser("install", help="install the bridge for an agent")
    p.add_argument("agent", choices=["agy", "grok", "opencode"], help="target agent")
    p.add_argument("--project", action="store_true", help="install for the current project only")
    p.add_argument("--pin-python", action="store_true", help="call this Python by absolute path instead of python3")
    p.set_defaults(func=cmd_install)

    p = sub.add_parser("uninstall", help="remove the bridge for an agent")
    p.add_argument("agent", choices=["agy", "grok", "opencode"], help="target agent")
    p.add_argument("--project", action="store_true", help="uninstall for the current project only")
    p.set_defaults(func=cmd_uninstall)

    sub.add_parser("list", help="show Claude Code hooks and their status across agents").set_defaults(func=cmd_list)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
