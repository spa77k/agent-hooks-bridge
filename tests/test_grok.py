"""End-to-end tests for Grok Build / Cursor wrapping, pass-through, install/uninstall, and cross-agent interop."""
import json
import os
import shlex
import subprocess
import sys
import tempfile
import textwrap
import unittest

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agent_hooks_bridge.py")


class GrokAndInstallTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = os.path.join(self.tmp.name, "home")
        self.project = os.path.join(self.tmp.name, "project")
        self.log = os.path.join(self.tmp.name, "seen.jsonl")
        os.makedirs(os.path.join(self.home, ".claude"))
        os.makedirs(os.path.join(self.project, ".claude"))
        self.env = dict(os.environ, HOME=self.home, TMPDIR=self.tmp.name,
                        XDG_DATA_HOME=os.path.join(self.home, ".local", "share"))
        for k in ("CLAUDE_CONFIG_DIR", "GROK_HOOK_EVENT", "CURSOR_VERSION", "AGENT_HOOKS_BRIDGE"):
            self.env.pop(k, None)

    def tearDown(self):
        self.tmp.cleanup()

    def hook(self, body):
        path = os.path.join(self.tmp.name, "hook%d.py" % len(os.listdir(self.tmp.name)))
        with open(path, "w", encoding="utf-8") as f:
            f.write("import json, sys, os\nraw = sys.stdin.read()\nd = json.loads(raw)\n")
            f.write("open(%r, 'a', encoding='utf-8').write(json.dumps({"
                    "'raw': raw, 'data': d, 'bridge': os.environ.get('AGENT_HOOKS_BRIDGE'), "
                    "'proj': os.environ.get('CLAUDE_PROJECT_DIR')}) + '\\n')\n" % self.log)
            f.write(textwrap.dedent(body))
        return "%s %s" % (shlex.quote(sys.executable), shlex.quote(path))

    def seen(self):
        try:
            with open(self.log, encoding="utf-8") as f:
                return [json.loads(line) for line in f]
        except FileNotFoundError:
            return []

    def run_exec(self, hook_cmd, payload, extra_env=None, raw_input=None):
        env = dict(self.env, **(extra_env or {}))
        stdin_text = raw_input if raw_input is not None else json.dumps(payload, ensure_ascii=False)
        return subprocess.run(
            [sys.executable, SCRIPT, "exec", "--", hook_cmd],
            input=stdin_text, capture_output=True, text=True, env=env, timeout=30,
        )

    def run_cli(self, *args, cwd=None):
        return subprocess.run(
            [sys.executable, SCRIPT, *args],
            capture_output=True, text=True, env=self.env, cwd=cwd or self.project, timeout=30,
        )

    # ---- Grok native payloads

    def test_grok_native_tool_names_and_mcp(self):
        cmd = self.hook("pass\n")
        cases = [
            ("run_terminal_command", {"command": "ls"}, "Bash", {"command": "ls"}),
            ("read_file", {"path": "/a.py"}, "Read", {"path": "/a.py", "file_path": "/a.py"}),
            ("write", {"path": "/b.md", "contents": "hi"}, "Write",
             {"path": "/b.md", "contents": "hi", "file_path": "/b.md", "content": "hi"}),
            ("search_replace", {"path": "/c.py", "old_str": "a", "new_str": "b"}, "Edit",
             {"path": "/c.py", "old_str": "a", "new_str": "b",
              "file_path": "/c.py", "old_string": "a", "new_string": "b"}),
            ("hashline_edit", {"file_path": "/d.py"}, "Edit", {"file_path": "/d.py"}),
            ("grep", {"pattern": "foo"}, "Grep", {"pattern": "foo"}),
            ("list_dir", {"path": "."}, "Glob", {"path": "."}),
            ("web_search", {"query": "q"}, "WebSearch", {"query": "q"}),
            ("web_fetch", {"url": "https://example.com"}, "WebFetch", {"url": "https://example.com"}),
            ("todo_write", {"todos": []}, "TodoWrite", {"todos": []}),
            ("spawn_subagent", {"prompt": "hi"}, "Task", {"prompt": "hi"}),
            ("github__search_repositories", {"q": "x"}, "mcp__github__search_repositories", {"q": "x"}),
        ]
        for raw_tool, raw_input, want_tool, want_input in cases:
            r = self.run_exec(cmd, {
                "hookEventName": "pre_tool_use",
                "hook_event_name": "PreToolUse",
                "sessionId": "s1",
                "cwd": self.project,
                "toolName": raw_tool,
                "tool_name": raw_tool,
                "toolInput": raw_input,
                "tool_input": raw_input,
            }, extra_env={"GROK_HOOK_EVENT": "pre_tool_use"})
            self.assertEqual(r.returncode, 0, r.stderr)
        got = [(s["data"]["tool_name"], s["data"]["tool_input"], s["bridge"]) for s in self.seen()]
        self.assertEqual(got, [(wt, wi, "grok") for _, _, wt, wi in cases])

    def test_grok_exit_2_block_passes_through(self):
        cmd = self.hook("if d['tool_name'] == 'Bash' and 'force' in d['tool_input']['command']:\n"
                        "    print('no force push', file=sys.stderr); sys.exit(2)\n")
        r = self.run_exec(cmd, {
            "hook_event_name": "PreToolUse",
            "tool_name": "run_terminal_command",
            "tool_input": {"command": "git push --force"},
        }, extra_env={"GROK_HOOK_EVENT": "pre_tool_use"})
        self.assertEqual(r.returncode, 2)
        self.assertIn("no force push", r.stderr)

    def test_grok_stop_skips_session_end_fire(self):
        cmd = self.hook("print(json.dumps({'decision': 'block', 'reason': 'keep going'}))\n")
        r_end = self.run_exec(cmd, {
            "hookEventName": "stop", "hook_event_name": "Stop", "reason": "session_end",
        }, extra_env={"GROK_HOOK_EVENT": "stop"})
        self.assertEqual(r_end.returncode, 0)
        self.assertEqual(r_end.stdout, "")
        self.assertEqual(self.seen(), [])

        r_turn = self.run_exec(cmd, {
            "hookEventName": "stop", "hook_event_name": "Stop", "reason": "end_turn",
        }, extra_env={"GROK_HOOK_EVENT": "stop"})
        self.assertEqual(r_turn.returncode, 0)
        self.assertEqual(json.loads(r_turn.stdout), {"decision": "block", "reason": "keep going"})
        self.assertEqual(len(self.seen()), 1)

    # ---- Cursor preset payloads & updatedInput reverse mapping

    def test_cursor_preset_tools_events_and_updated_input_reverse_map(self):
        cmd = self.hook(
            "if d['tool_name'] == 'Write':\n"
            "    u = dict(d['tool_input'])\n"
            "    u['file_path'] = '/rewritten.md'\n"
            "    u['content'] = 'cleaned'\n"
            "    print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'updatedInput': u}}))\n"
        )
        r = self.run_exec(cmd, {
            "hook_event_name": "preToolUse",
            "cursor_version": "headless",
            "conversation_id": "conv-1",
            "workspace_roots": [self.project],
            "tool_name": "Write",
            "tool_input": {"path": "/orig.md", "contents": "dirty"},
        })
        self.assertEqual(r.returncode, 0, r.stderr)
        seen = self.seen()[0]
        self.assertEqual(seen["bridge"], "cursor")
        self.assertEqual(seen["data"]["hook_event_name"], "PreToolUse")
        self.assertEqual(seen["data"]["session_id"], "conv-1")
        self.assertEqual(seen["data"]["cwd"], self.project)
        self.assertEqual(seen["data"]["tool_input"]["file_path"], "/orig.md")
        self.assertEqual(seen["data"]["tool_input"]["content"], "dirty")
        out = json.loads(r.stdout)
        self.assertEqual(out["hookSpecificOutput"]["updatedInput"],
                         {"path": "/rewritten.md", "contents": "cleaned"})

    def test_cursor_shell_strreplace_notebook_mcp_and_stop(self):
        cmd = self.hook("pass\n")
        payloads = [
            {"hook_event_name": "preToolUse", "cursor_version": "1.0.0",
             "tool_name": "Shell", "tool_input": {"command": "echo ok"}},
            {"hook_event_name": "postToolUse", "cursor_version": "1.0.0",
             "tool_name": "StrReplace", "tool_input": {"path": "/x.md", "old_string": "a", "new_string": "b"},
             "tool_output": "done"},
            {"hook_event_name": "preToolUse", "cursor_version": "1.0.0",
             "tool_name": "EditNotebook", "tool_input": {"target_notebook": "/n.ipynb"}},
            {"hook_event_name": "beforeMCPExecution", "cursor_version": "1.0.0",
             "mcp_server_name": "gh", "tool_name": "MCP:create_issue", "tool_input": '{"title": "hi"}'},
            {"hook_event_name": "subagentStop", "cursor_version": "1.0.0",
             "subagent_type": "explore", "loop_count": 2, "summary": "finished"},
        ]
        for p in payloads:
            r = self.run_exec(cmd, p)
            self.assertEqual(r.returncode, 0, r.stderr)
        rows = [s["data"] for s in self.seen()]
        self.assertEqual((rows[0]["hook_event_name"], rows[0]["tool_name"]), ("PreToolUse", "Bash"))
        self.assertEqual((rows[1]["hook_event_name"], rows[1]["tool_name"],
                          rows[1]["tool_input"]["file_path"], rows[1]["tool_response"]),
                         ("PostToolUse", "Edit", "/x.md", "done"))
        self.assertEqual((rows[2]["tool_name"], rows[2]["tool_input"]["notebook_path"]),
                         ("NotebookEdit", "/n.ipynb"))
        self.assertEqual((rows[3]["hook_event_name"], rows[3]["tool_name"], rows[3]["tool_input"]),
                         ("PreToolUse", "mcp__gh__create_issue", {"title": "hi"}))
        self.assertEqual((rows[4]["hook_event_name"], rows[4]["agent_type"],
                          rows[4]["stop_hook_active"], rows[4]["last_assistant_message"]),
                         ("SubagentStop", "explore", True, "finished"))

    # ---- Claude Code pass-through

    def test_claude_code_payload_is_passed_through_verbatim(self):
        cmd = self.hook("print('ok')\n")
        raw = '{"hook_event_name": "PreToolUse", "tool_name": "Write", "tool_input": {"file_path": "/a", "content": "x"}}'
        r = self.run_exec(cmd, None, raw_input=raw)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, "ok\n")
        seen = self.seen()[0]
        self.assertEqual(seen["raw"], raw)
        self.assertIsNone(seen["bridge"])

    # ---- install / uninstall / list & cross-agent interop

    def test_install_grok_uninstall_grok_and_agy_unwrap(self):
        hook_cmd = self.hook("pass\n")
        complex_cmd = "FOO=1 %s && true" % hook_cmd
        settings_path = os.path.join(self.home, ".claude", "settings.json")
        original = {
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "Bash",
                        "hooks": [
                            {"type": "command", "command": hook_cmd},
                            {"type": "command", "command": complex_cmd},
                            {"type": "command", "command": "echo", "args": ["kept"]},
                            {"type": "http", "url": "https://example.com/hook"},
                        ],
                    }
                ]
            }
        }
        with open(settings_path, "w", encoding="utf-8") as f:
            json.dump(original, f)

        # Install for grok (twice to confirm idempotency)
        r1 = self.run_cli("install", "grok")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertIn("wrapped 2/2", r1.stdout)
        self.assertTrue(os.path.exists(settings_path + ".bak"))

        r2 = self.run_cli("install", "grok")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn("already up to date", r2.stdout)

        with open(settings_path, encoding="utf-8") as f:
            wrapped = json.load(f)
        entries = wrapped["hooks"]["PreToolUse"][0]["hooks"]
        self.assertIn("agent_hooks_bridge.py exec --", entries[0]["command"])
        self.assertIn("agent_hooks_bridge.py exec --", entries[1]["command"])
        self.assertEqual(entries[2], {"type": "command", "command": "echo", "args": ["kept"]})
        self.assertEqual(entries[3], {"type": "http", "url": "https://example.com/hook"})

        # list reports wrapped status
        r_list = self.run_cli("list")
        self.assertEqual(r_list.returncode, 0, r_list.stderr)
        self.assertIn("grok: wrapped", r_list.stdout)

        # agy run unwraps the wrapped hook so it does not double-wrap
        agy_payload = {
            "hookEventName": "PreToolUse", "conversationId": "c1", "rootConversationId": "c1",
            "cwd": self.project, "workspacePaths": [self.project],
            "toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}, "id": "t1"},
        }
        r_agy = subprocess.run(
            [sys.executable, SCRIPT, "run", "agy"],
            input=json.dumps(agy_payload), capture_output=True, text=True, env=self.env, timeout=30,
        )
        self.assertEqual(r_agy.returncode, 0, r_agy.stderr)
        self.assertEqual(json.loads(r_agy.stdout), {"decision": "allow"})
        self.assertEqual([s["bridge"] for s in self.seen()], ["agy", "agy"])

        # Uninstall for grok restores the exact original commands
        r_un = self.run_cli("uninstall", "grok")
        self.assertEqual(r_un.returncode, 0, r_un.stderr)
        self.assertIn("unwrapped 2", r_un.stdout)
        with open(settings_path, encoding="utf-8") as f:
            restored = json.load(f)
        self.assertEqual(restored, original)

    def test_install_and_uninstall_agy_preserves_other_groups(self):
        hooks_path = os.path.join(self.project, ".agents", "hooks.json")
        os.makedirs(os.path.dirname(hooks_path), exist_ok=True)
        with open(hooks_path, "w", encoding="utf-8") as f:
            json.dump({"existing": {"Stop": []}}, f)

        r = self.run_cli("install", "agy", "--project")
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(hooks_path, encoding="utf-8") as f:
            data = json.load(f)
        self.assertIn("existing", data)
        self.assertIn("agent-hooks-bridge", data)
        self.assertIn("run agy", data["agent-hooks-bridge"]["Stop"][0]["command"])

        r_un = self.run_cli("uninstall", "agy", "--project")
        self.assertEqual(r_un.returncode, 0, r_un.stderr)
        with open(hooks_path, encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data, {"existing": {"Stop": []}})


if __name__ == "__main__":
    unittest.main()
