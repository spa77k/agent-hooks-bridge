"""End-to-end tests for OpenCode 2.x bridge: `run opencode`, install/uninstall/list, and cross-agent interop."""
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agent_hooks_bridge.py")


class OpenCodeBridgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = os.path.join(self.tmp.name, "home")
        self.project = os.path.join(self.tmp.name, "project")
        self.log = os.path.join(self.tmp.name, "seen.jsonl")
        os.makedirs(os.path.join(self.home, ".claude"))
        os.makedirs(os.path.join(self.project, ".claude"))
        self.env = dict(
            os.environ,
            HOME=self.home,
            TMPDIR=self.tmp.name,
            XDG_DATA_HOME=os.path.join(self.home, ".local", "share"),
            XDG_CONFIG_HOME=os.path.join(self.home, ".config"),
        )
        for k in ("CLAUDE_CONFIG_DIR", "GROK_HOOK_EVENT", "CURSOR_VERSION", "AGENT_HOOKS_BRIDGE"):
            self.env.pop(k, None)

    def tearDown(self):
        self.tmp.cleanup()

    def hook(self, body):
        path = os.path.join(self.tmp.name, "hook%d.py" % len(os.listdir(self.tmp.name)))
        with open(path, "w", encoding="utf-8") as f:
            f.write("import json, sys, os\nd = json.load(sys.stdin)\n")
            f.write(
                "open(%r, 'a', encoding='utf-8').write(json.dumps({"
                "'data': d, 'bridge': os.environ.get('AGENT_HOOKS_BRIDGE'), "
                "'proj': os.environ.get('CLAUDE_PROJECT_DIR')}) + '\\n')\n" % self.log
            )
            f.write(textwrap.dedent(body))
        return "%s %s" % (shlex.quote(sys.executable), shlex.quote(path))

    def settings(self, hooks, where="home", extra=None):
        path = os.path.join(
            self.home if where == "home" else self.project,
            ".claude",
            "settings.json" if where != "local" else "settings.local.json",
        )
        with open(path, "w", encoding="utf-8") as f:
            json.dump(dict({"hooks": hooks}, **(extra or {})), f)

    def run_opencode(self, payload):
        base = {
            "sessionID": "ses_1",
            "parentSessionID": "",
            "rootSessionID": "ses_1",
            "cwd": self.project,
            "projectDir": self.project,
            "agent": "build",
        }
        r = subprocess.run(
            [sys.executable, SCRIPT, "run", "opencode"],
            input=json.dumps(dict(base, **payload), ensure_ascii=False),
            capture_output=True,
            text=True,
            env=self.env,
            timeout=30,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def run_cli(self, *args, cwd=None):
        return subprocess.run(
            [sys.executable, SCRIPT, *args],
            capture_output=True,
            text=True,
            env=self.env,
            cwd=cwd or self.project,
            timeout=30,
        )

    def seen(self):
        try:
            with open(self.log, encoding="utf-8") as f:
                return [json.loads(line) for line in f]
        except FileNotFoundError:
            return []

    def pre(self, tool, tool_input, tool_info=None):
        payload = {"hookEventName": "PreToolUse", "tool": tool, "callID": "call_1", "input": tool_input}
        if tool_info is not None:
            payload["toolInfo"] = tool_info
        return self.run_opencode(payload)

    # ---- PreToolUse

    def test_exit_2_denies_with_stderr_and_env(self):
        self.settings({
            "PreToolUse": [{
                "matcher": "Bash",
                "hooks": [{"type": "command", "command": self.hook(
                    "if 'rm -rf' in d['tool_input']['command']:\n"
                    "    print('no rm', file=sys.stderr); sys.exit(2)\n"
                )}],
            }]
        })
        self.assertEqual(self.pre("shell", {"command": "rm -rf /"}), {"decision": "deny", "reason": "no rm"})
        self.assertEqual(self.pre("shell", {"command": "ls"}), {})
        first = self.seen()[0]
        self.assertEqual(first["bridge"], "opencode")
        self.assertEqual(first["proj"], self.project)
        self.assertEqual(
            (first["data"]["tool_name"], first["data"]["tool_input"]["command"], first["data"]["hook_event_name"]),
            ("Bash", "rm -rf /", "PreToolUse"),
        )
        self.assertEqual(first["data"]["session_id"], "ses_1")

    def test_tool_and_mcp_mapping(self):
        cmd = self.hook("pass\n")
        self.settings({"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": cmd}]}]})
        cases = [
            ("shell", {"command": "ls", "workdir": "/tmp"}, None, "Bash", {"command": "ls", "cwd": "/tmp"}),
            ("read", {"path": "/a.py", "limit": 10}, None, "Read", {"file_path": "/a.py", "limit": 10}),
            ("read", {"filePath": "/v1.py"}, None, "Read", {"file_path": "/v1.py"}),
            ("write", {"path": "/b.md", "content": "hi"}, None, "Write", {"file_path": "/b.md", "content": "hi"}),
            (
                "edit",
                {"path": "/c.md", "oldString": "a", "newString": "b", "replaceAll": True},
                None,
                "Edit",
                {"file_path": "/c.md", "old_string": "a", "new_string": "b", "replace_all": True},
            ),
            ("glob", {"pattern": "*.py", "path": "src"}, None, "Glob", {"pattern": "*.py", "path": "src"}),
            ("grep", {"pattern": "foo", "include": "*.ts"}, None, "Grep", {"pattern": "foo", "glob": "*.ts"}),
            ("webfetch", {"url": "https://example.com"}, None, "WebFetch", {"url": "https://example.com"}),
            ("websearch", {"query": "opencode"}, None, "WebSearch", {"query": "opencode"}),
            ("subagent", {"agent": "explore", "prompt": "map"}, None, "Task", {"subagent_type": "explore", "prompt": "map"}),
            ("question", {"questions": []}, None, "AskUserQuestion", {"questions": []}),
            ("skill", {"id": "root-fix"}, None, "Skill", {"skill": "root-fix"}),
            ("todowrite", {"todos": []}, None, "TodoWrite", {"todos": []}),
            (
                "my-srv_ping_tool",
                {"msg": "hi"},
                {"namespace": "my-srv", "name": "ping_tool"},
                "mcp__my-srv__ping_tool",
                {"msg": "hi"},
            ),
            (
                "opencode_session_rename",
                {"title": "t"},
                {"namespace": "opencode.session", "name": "rename"},
                "opencode_session_rename",
                {"title": "t"},
            ),
            (
                "automation_create",
                {"name": "a"},
                {"namespace": "automation", "name": "create"},
                "automation_create",
                {"name": "a"},
            ),
        ]
        for raw_tool, raw_in, info, _, _ in cases:
            self.assertEqual(self.pre(raw_tool, raw_in, info), {})
        got = [(s["data"]["tool_name"], s["data"]["tool_input"]) for s in self.seen()]
        self.assertEqual(got, [(wt, wi) for _, _, _, wt, wi in cases])

    def test_json_decisions_updated_input_and_context(self):
        self.settings({
            "PreToolUse": [{
                "matcher": "*",
                "hooks": [{"type": "command", "command": self.hook(
                    "out = {'hookEventName': 'PreToolUse'}\n"
                    "if d['tool_name'] == 'Bash':\n"
                    "    c = d['tool_input'].get('command', '')\n"
                    "    if c == 'deny': out.update(permissionDecision='deny', permissionDecisionReason='nope')\n"
                    "    if c == 'ask': out.update(permissionDecision='ask', permissionDecisionReason='confirm')\n"
                    "    if c == 'ok': out.update(permissionDecision='allow', additionalContext='approved note')\n"
                    "    if c == 'fix': out['updatedInput'] = {'command': 'fixed', 'cwd': '/var'}\n"
                    "elif d['tool_name'] == 'Edit':\n"
                    "    out['updatedInput'] = {'file_path': '/rewritten.md', 'new_string': 'NEW'}\n"
                    "print(json.dumps({'hookSpecificOutput': out}))\n"
                )}],
            }]
        })
        self.assertEqual(self.pre("shell", {"command": "deny"}), {"decision": "deny", "reason": "nope"})
        self.assertEqual(
            self.pre("shell", {"command": "ask"}),
            {"permissionDecision": "ask", "permissionDecisionReason": "confirm"},
        )
        self.assertEqual(
            self.pre("shell", {"command": "ok"}),
            {"permissionDecision": "allow", "additionalContext": "approved note"},
        )
        self.assertEqual(
            self.pre("shell", {"command": "fix", "timeout": 1000}),
            {"updatedInput": {"command": "fixed", "timeout": 1000, "workdir": "/var"}},
        )
        self.assertEqual(
            self.pre("edit", {"path": "/orig.md", "oldString": "OLD", "newString": "X"}),
            {"updatedInput": {"path": "/rewritten.md", "oldString": "OLD", "newString": "NEW"}},
        )
        # Preserves V1 filePath key when raw input used filePath
        self.assertEqual(
            self.pre("edit", {"filePath": "/orig.md", "oldString": "OLD", "newString": "X"}),
            {"updatedInput": {"filePath": "/rewritten.md", "oldString": "OLD", "newString": "NEW"}},
        )

    def test_permissions_deny(self):
        self.settings({}, extra={"disableAllHooks": True,
                                 "permissions": {"deny": ["Bash(bw:*)", "Edit(*.env)"]}})
        out = self.pre("shell", {"command": "cd x && /opt/homebrew/bin/bw get"})
        self.assertEqual(out, {"decision": "deny", "reason": "blocked by permissions.deny: Bash(bw:*)"})
        self.assertEqual(self.pre("edit", {"filePath": "/p/.env", "oldString": "a", "newString": "b"})["decision"], "deny")
        self.assertEqual(self.pre("shell", {"command": "echo bw"}), {})

    def test_if_filter(self):
        self.settings({
            "PreToolUse": [{
                "matcher": "Bash",
                "hooks": [{"type": "command", "if": "Bash(git push*)", "command": self.hook("sys.exit(2)\n")}],
            }]
        })
        self.assertEqual(self.pre("shell", {"command": "git status"}), {})
        self.assertEqual(self.pre("shell", {"command": "git push origin"})["decision"], "deny")

    # ---- PostToolUse / PostToolUseFailure

    def test_post_tool_use_and_failure_routing(self):
        cmd = self.hook(
            "if d['hook_event_name'] == 'PostToolUse' and 'bad' in d['tool_input'].get('content', ''):\n"
            "    print('fix it', file=sys.stderr); sys.exit(2)\n"
            "print(json.dumps({'hookSpecificOutput': {'hookEventName': d['hook_event_name'], 'additionalContext': 'note'}}))\n"
        )
        self.settings({
            "PostToolUse": [{"matcher": "Write|Bash", "hooks": [{"type": "command", "command": cmd}]}],
            "PostToolUseFailure": [{"matcher": "Write|Bash", "hooks": [{"type": "command", "command": cmd}]}],
        })
        # Completed write with exit 2 block -> appendText
        out1 = self.run_opencode({
            "hookEventName": "PostToolUse",
            "tool": "write",
            "callID": "c1",
            "input": {"path": "/a.md", "content": "bad"},
            "status": "completed",
            "result": {"content": [{"type": "text", "text": "saved"}]},
        })
        self.assertEqual(out1, {"appendText": "fix it"})

        # Shell with non-zero exitCode -> PostToolUseFailure + appendText (since status == completed)
        out2 = self.run_opencode({
            "hookEventName": "PostToolUse",
            "tool": "shell",
            "callID": "c2",
            "input": {"command": "false"},
            "status": "completed",
            "result": {
                "output": {"exitCode": 2, "output": "boom\n"},
                "content": [{"type": "text", "text": "boom\n"}],
                "metadata": {"exit": 2},
            },
        })
        self.assertEqual(out2, {"appendText": "note"})

        # Tool error status -> PostToolUseFailure + additionalContext (for next context injection)
        out3 = self.run_opencode({
            "hookEventName": "PostToolUse",
            "tool": "write",
            "callID": "c3",
            "input": {"path": "/ro.md", "content": "ok"},
            "status": "error",
            "error": "permission denied",
        })
        self.assertEqual(out3, {"additionalContext": "note"})

        events = [s["data"]["hook_event_name"] for s in self.seen()]
        self.assertEqual(events, ["PostToolUse", "PostToolUseFailure", "PostToolUseFailure"])
        self.assertEqual(self.seen()[2]["data"]["error"], "permission denied")

    # ---- UserPromptSubmit / SessionStart / PreCompact / lifecycle

    def test_user_prompt_submit_and_session_start(self):
        self.settings({
            "UserPromptSubmit": [{
                "hooks": [{"type": "command", "command": self.hook(
                    "if 'secret' in d['prompt']:\n"
                    "    print('no secrets', file=sys.stderr); sys.exit(2)\n"
                    "print('context line')\n"
                )}],
            }],
            "SessionStart": [{
                "matcher": "startup",
                "hooks": [{"type": "command", "command": self.hook(
                    "print(json.dumps({'hookSpecificOutput': {'hookEventName': 'SessionStart', 'additionalContext': 'welcome'}}))\n"
                )}],
            }],
            "PreCompact": [{
                "hooks": [{"type": "command", "command": self.hook("print('keep state')\n")}],
            }],
            "PostCompact": [{"hooks": [{"type": "command", "command": self.hook("pass\n")}]}],
            "StopFailure": [{"hooks": [{"type": "command", "command": self.hook("pass\n")}]}],
            "SessionEnd": [{"hooks": [{"type": "command", "command": self.hook("pass\n")}]}],
        })
        self.assertEqual(
            self.run_opencode({"hookEventName": "UserPromptSubmit", "prompt": "hello"}),
            {"additionalContext": "context line"},
        )
        self.assertEqual(
            self.run_opencode({"hookEventName": "UserPromptSubmit", "prompt": "my secret"}),
            {"blocked": True, "reason": "no secrets"},
        )
        self.assertEqual(
            self.run_opencode({"hookEventName": "SessionStart", "source": "startup"}),
            {"additionalContext": "welcome"},
        )
        self.assertEqual(
            self.run_opencode({"hookEventName": "PreCompact", "trigger": "auto"}),
            {"additionalContext": "keep state"},
        )
        self.assertEqual(self.run_opencode({"hookEventName": "PostCompact", "trigger": "auto"}), {})
        self.assertEqual(self.run_opencode({"hookEventName": "StopFailure", "error": {"message": "500"}}), {})
        self.assertEqual(self.run_opencode({"hookEventName": "SessionEnd", "reason": "other"}), {})
        self.assertEqual(
            [s["data"]["hook_event_name"] for s in self.seen()],
            ["UserPromptSubmit", "UserPromptSubmit", "SessionStart", "PreCompact", "PostCompact", "StopFailure", "SessionEnd"],
        )

    # ---- Stop / SubagentStop & transcript conversion

    def test_stop_continue_transcript_and_subagent_stop(self):
        messages = [
            {"type": "user", "text": "hi"},
            {
                "type": "assistant",
                "content": [
                    {"type": "text", "text": "let me check"},
                    {
                        "type": "tool",
                        "id": "call_1",
                        "name": "shell",
                        "state": {
                            "status": "completed",
                            "input": {"command": "ls"},
                            "content": [{"type": "text", "text": "a.txt"}],
                        },
                    },
                ],
            },
            {"type": "assistant", "content": [{"type": "text", "text": "Here is the answer"}]},
        ]
        stop_cmd = self.hook(
            "rows = [json.loads(l) for l in open(d['transcript_path'], encoding='utf-8')]\n"
            "assert rows[0]['message']['content'] == 'hi', rows\n"
            "assert rows[1]['message']['content'][1]['name'] == 'Bash', rows\n"
            "assert rows[2]['message']['content'][0]['type'] == 'tool_result', rows\n"
            "if not d['stop_hook_active']:\n"
            "    print(json.dumps({'decision': 'block', 'reason': 'say it in Japanese'}))\n"
        )
        sub_cmd = self.hook("pass\n")
        self.settings({
            "Stop": [
                {"hooks": [
                    {"type": "command", "command": stop_cmd},
                    {"type": "command", "asyncRewake": True, "command": self.hook("import time; time.sleep(60)\n")},
                ]}
            ],
            "SubagentStop": [{"hooks": [{"type": "command", "command": sub_cmd}]}],
        })
        out1 = self.run_opencode({"hookEventName": "Stop", "stopHookActive": False, "messages": messages})
        self.assertEqual(out1, {"decision": "continue", "reason": "say it in Japanese"})
        self.assertEqual(self.seen()[0]["data"]["last_assistant_message"], "Here is the answer")

        out2 = self.run_opencode({"hookEventName": "Stop", "stopHookActive": True, "messages": messages})
        self.assertEqual(out2, {})

        out3 = self.run_opencode({
            "hookEventName": "Stop",
            "sessionID": "ses_child",
            "parentSessionID": "ses_1",
            "rootSessionID": "ses_1",
            "stopHookActive": False,
            "messages": messages,
        })
        self.assertEqual(out3, {})
        sub = self.seen()[2]["data"]
        self.assertEqual((sub["hook_event_name"], sub["session_id"], sub["agent_id"]), ("SubagentStop", "ses_1", "ses_child"))

    # ---- install / uninstall / list & Grok interop

    def test_install_uninstall_list_and_grok_unwrap(self):
        hook_cmd = self.hook("pass\n")
        self.settings({"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": hook_cmd}]}]})

        # Wrap with grok first, then run opencode -> must unwrap without double-wrapping
        self.assertEqual(self.run_cli("install", "grok").returncode, 0)
        self.assertEqual(self.pre("shell", {"command": "echo ok"}), {})
        self.assertEqual([s["bridge"] for s in self.seen()], ["opencode"])

        # Install global opencode plugin
        r_inst = self.run_cli("install", "opencode", "--pin-python")
        self.assertEqual(r_inst.returncode, 0, r_inst.stderr)
        plugin_path = os.path.join(self.home, ".config", "opencode", "plugins", "agent-hooks-bridge.js")
        self.assertTrue(os.path.exists(plugin_path))
        with open(plugin_path, encoding="utf-8") as f:
            content = f.read()
        self.assertIn(json.dumps(sys.executable), content)
        self.assertIn('"agent-hooks-bridge"', content)

        # Validate JS syntax if node is installed
        if shutil.which("node"):
            chk = subprocess.run(["node", "--check", plugin_path], capture_output=True, text=True)
            self.assertEqual(chk.returncode, 0, chk.stderr)

        # Re-install creates .bak
        self.assertEqual(self.run_cli("install", "opencode").returncode, 0)
        self.assertTrue(os.path.exists(plugin_path + ".bak"))

        # Project install
        r_proj = self.run_cli("install", "opencode", "--project")
        self.assertEqual(r_proj.returncode, 0, r_proj.stderr)
        proj_plugin = os.path.join(self.project, ".opencode", "plugins", "agent-hooks-bridge.js")
        self.assertTrue(os.path.exists(proj_plugin))

        # list displays opencode tool mapping
        r_list = self.run_cli("list")
        self.assertEqual(r_list.returncode, 0, r_list.stderr)
        self.assertIn("opencode: shell", r_list.stdout)

        # Uninstall both
        self.assertEqual(self.run_cli("uninstall", "opencode").returncode, 0)
        self.assertFalse(os.path.exists(plugin_path))
        self.assertIn("nothing to remove", self.run_cli("uninstall", "opencode").stdout)

        self.assertEqual(self.run_cli("uninstall", "opencode", "--project").returncode, 0)
        self.assertFalse(os.path.exists(proj_plugin))


if __name__ == "__main__":
    unittest.main()
