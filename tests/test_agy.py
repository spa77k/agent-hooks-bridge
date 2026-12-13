"""End-to-end tests: feed agy-shaped payloads to `agent_hooks_bridge.py run agy` and check agy-shaped answers."""
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agent_hooks_bridge.py")


class AdapterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = os.path.join(self.tmp.name, "home")
        self.project = os.path.join(self.tmp.name, "project")
        self.log = os.path.join(self.tmp.name, "seen.jsonl")
        os.makedirs(os.path.join(self.home, ".claude"))
        os.makedirs(os.path.join(self.project, ".claude"))
        self.transcript = os.path.join(self.tmp.name, "transcript_full.jsonl")
        self.env = dict(os.environ, HOME=self.home, TMPDIR=self.tmp.name)
        self.env.pop("CLAUDE_CONFIG_DIR", None)

    def tearDown(self):
        self.tmp.cleanup()

    def hook(self, body):
        """A hook script that records its input, then runs `body` (Python)."""
        path = os.path.join(self.tmp.name, "hook%d.py" % len(os.listdir(self.tmp.name)))
        with open(path, "w") as f:
            f.write("import json, sys, os\nd = json.load(sys.stdin)\n")
            f.write("open(%r, 'a').write(json.dumps(d) + '\\n')\n" % self.log)
            f.write(textwrap.dedent(body))
        return "%s %s" % (sys.executable, path)

    def settings(self, hooks, where="home", extra=None):
        path = os.path.join(self.home if where == "home" else self.project, ".claude",
                            "settings.json" if where != "local" else "settings.local.json")
        with open(path, "w") as f:
            json.dump(dict({"hooks": hooks}, **(extra or {})), f)

    def run_agy(self, payload):
        base = {"conversationId": "c1", "rootConversationId": "c1", "cwd": self.project,
                "workspacePaths": [self.project], "transcriptPath": self.transcript}
        r = subprocess.run([sys.executable, SCRIPT, "run", "agy"], input=json.dumps(dict(base, **payload)),
                           capture_output=True, text=True, env=self.env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def seen(self):
        try:
            with open(self.log) as f:
                return [json.loads(l) for l in f]
        except FileNotFoundError:
            return []

    def write_transcript(self, rows):
        with open(self.transcript, "w") as f:
            for row in rows:
                f.write(json.dumps(row) + "\n")

    def pre(self, name, args):
        return self.run_agy({"hookEventName": "PreToolUse", "toolCall": {"name": name, "args": args, "id": "t1"}})

    # ---- PreToolUse

    def test_exit_2_denies_with_stderr(self):
        self.settings({"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": self.hook(
            "if 'rm -rf' in d['tool_input']['command']:\n    print('no rm', file=sys.stderr); sys.exit(2)\n")}]}]})
        self.assertEqual(self.pre("run_command", {"CommandLine": "rm -rf /"}), {"decision": "deny", "reason": "no rm"})
        self.assertEqual(self.pre("run_command", {"CommandLine": "ls"}), {"decision": "allow"})
        first = self.seen()[0]
        self.assertEqual((first["tool_name"], first["tool_input"]["command"], first["hook_event_name"]),
                         ("Bash", "rm -rf /", "PreToolUse"))
        self.assertEqual(first["session_id"], "c1")

    def test_matcher_and_tool_mapping(self):
        cmd = self.hook("pass\n")
        self.settings({"PreToolUse": [{"matcher": "Edit|Write", "hooks": [{"type": "command", "command": cmd}]}]})
        self.pre("run_command", {"CommandLine": "ls"})
        self.pre("edit_file", {"Path": "/x.md", "Target": "a", "Replacement": "b"})
        self.pre("write_file", {"Path": "/y.md", "Content": "c"})
        got = [(s["tool_name"], s["tool_input"]) for s in self.seen()]
        self.assertEqual(got, [("Edit", {"file_path": "/x.md", "old_string": "a", "new_string": "b"}),
                               ("Write", {"file_path": "/y.md", "content": "c"})])

    def test_no_hooks_allows(self):
        self.assertEqual(self.pre("run_command", {"CommandLine": "ls"}), {"decision": "allow"})

    def test_json_deny_ask_allow_and_updated_input(self):
        self.settings({"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": self.hook(
            "c = d['tool_input'].get('command', '')\n"
            "dec = {'deny': 'deny', 'ask': 'ask', 'ok': 'allow'}.get(c)\n"
            "out = {'hookEventName': 'PreToolUse'}\n"
            "if dec: out.update(permissionDecision=dec, permissionDecisionReason='because ' + c)\n"
            "if c == 'fix': out['updatedInput'] = {'command': 'fixed'}\n"
            "print(json.dumps({'hookSpecificOutput': out}))\n")}]}]})
        self.assertEqual(self.pre("run_command", {"CommandLine": "deny"}), {"decision": "deny", "reason": "because deny"})
        self.assertEqual(self.pre("run_command", {"CommandLine": "ask"}), {"decision": "ask"})
        self.assertEqual(self.pre("run_command", {"CommandLine": "ok"}), {"decision": "auto_approve"})
        self.assertEqual(self.pre("run_command", {"CommandLine": "fix"}),
                         {"decision": "allow", "overwrite": {"CommandLine": "fixed"}})

    def test_if_filter(self):
        self.settings({"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "if": "Bash(git push*)",
                                                                       "command": self.hook("sys.exit(2)\n")}]}]})
        self.assertEqual(self.pre("run_command", {"CommandLine": "git status"})["decision"], "allow")
        self.assertEqual(self.pre("run_command", {"CommandLine": "git push origin"})["decision"], "deny")

    def test_project_and_local_settings_merge_and_disable(self):
        a, b = self.hook("pass\n"), self.hook("pass\n")
        self.settings({"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": a}]}]})
        self.settings({"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": b},
                                                                     {"type": "command", "command": a}]}]}, "local")
        self.pre("run_command", {"CommandLine": "ls"})
        self.assertEqual(len(self.seen()), 2)  # duplicate command runs once
        self.settings({}, "project", {"disableAllHooks": True})
        self.pre("run_command", {"CommandLine": "ls"})
        self.assertEqual(len(self.seen()), 2)

    def test_crashing_adapter_input_still_allows(self):
        self.settings({"PreToolUse": "not a list"})
        self.assertEqual(self.pre("run_command", {"CommandLine": "ls"}), {"decision": "allow"})

    # ---- PostToolUse and context carried to the next model call

    def test_post_block_appends_to_result_and_context_is_injected_later(self):
        self.settings({"PostToolUse": [{"matcher": "Write", "hooks": [{"type": "command", "command": self.hook(
            "if 'bad' in d['tool_input']['content']:\n    print('fix it', file=sys.stderr); sys.exit(2)\n"
            "print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PostToolUse', 'additionalContext': 'note'}}))\n")}]}]})
        out = self.run_agy({"hookEventName": "PostToolUse", "result": "saved",
                            "toolCall": {"name": "write_file", "args": {"Path": "/a", "Content": "bad"}}})
        self.assertEqual(out, {"overwriteResult": "saved\n\nfix it"})
        self.assertEqual(self.seen()[0]["tool_response"], "saved")
        out = self.run_agy({"hookEventName": "PostToolUse", "result": "saved",
                            "toolCall": {"name": "write_file", "args": {"Path": "/a", "Content": "ok"}}})
        self.assertEqual(out, {})
        out = self.run_agy({"hookEventName": "PreInvocation", "invocationNum": 3})
        self.assertEqual(out, {"injectSteps": [{"systemMessage": {"systemMessage": "note"}}]})
        self.assertEqual(self.run_agy({"hookEventName": "PreInvocation", "invocationNum": 4}), {})

    def test_failed_command_runs_post_tool_use_failure(self):
        cmd = self.hook("pass\n")
        self.settings({"PostToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": cmd}]}],
                       "PostToolUseFailure": [{"matcher": "Bash", "hooks": [{"type": "command", "command": cmd}]}]})
        self.run_agy({"hookEventName": "PostToolUse", "result": "Command exited with code 1.\n",
                      "toolCall": {"name": "run_command", "args": {"CommandLine": "false"}}})
        self.assertEqual([s["hook_event_name"] for s in self.seen()], ["PostToolUseFailure"])

    # ---- prompts, sessions, stop

    def test_user_prompt_submit_context_and_block(self):
        self.settings({"UserPromptSubmit": [{"hooks": [{"type": "command", "command": self.hook(
            "if 'secret' in d['prompt']:\n    print('no secrets', file=sys.stderr); sys.exit(2)\nprint('today is Monday')\n")}]}]})
        out = self.run_agy({"hookEventName": "PreInvocation", "invocationNum": 0, "lastUserInput": "hello"})
        self.assertEqual(out, {"injectSteps": [{"systemMessage": {"systemMessage": "today is Monday"}}]})
        out = self.run_agy({"hookEventName": "PreInvocation", "invocationNum": 0, "lastUserInput": "my secret"})
        self.assertEqual(out["terminationBehavior"], "terminate")
        self.run_agy({"hookEventName": "PreInvocation", "invocationNum": 1, "lastUserInput": "hello"})
        self.assertEqual(len(self.seen()), 2)

    def test_session_start(self):
        self.settings({"SessionStart": [{"matcher": "startup", "hooks": [{"type": "command", "command": self.hook(
            "print(json.dumps({'hookSpecificOutput': {'hookEventName': 'SessionStart', 'additionalContext': 'ctx'}}))\n")}]}]})
        out = self.run_agy({"hookEventName": "SessionStart"})
        self.assertEqual(out, {"injectSteps": [{"systemMessage": {"systemMessage": "ctx"}}]})

    def test_stop_continue_last_message_and_transcript(self):
        self.write_transcript([
            {"type": "USER_INPUT", "content": "<USER_REQUEST>\nhi\n</USER_REQUEST>\n<ADDITIONAL_METADATA>t</ADDITIONAL_METADATA>"},
            {"type": "PLANNER_RESPONSE", "content": "let me look", "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": "ls"}}]},
            {"type": "GENERIC", "content": "a.txt"},
            {"type": "PLANNER_RESPONSE", "content": "Here is the answer", "tool_calls": []},
        ])
        self.settings({"Stop": [{"hooks": [{"type": "command", "command": self.hook(
            "rows = [json.loads(l) for l in open(d['transcript_path'])]\n"
            "assert rows[1]['message']['content'][1]['name'] == 'Bash', rows\n"
            "assert rows[0]['message']['content'] == 'hi', rows\n"
            "if not d['stop_hook_active']:\n"
            "    print(json.dumps({'decision': 'block', 'reason': 'say it in Japanese'}))\n")}]}]})
        out = self.run_agy({"hookEventName": "Stop", "continuationActive": False, "executionNum": 0,
                            "terminationReason": "NO_TOOL_CALL"})
        self.assertEqual(out, {"decision": "continue", "reason": "say it in Japanese"})
        self.assertEqual(self.seen()[0]["last_assistant_message"], "Here is the answer")
        out = self.run_agy({"hookEventName": "Stop", "continuationActive": False, "executionNum": 1,
                            "terminationReason": "NO_TOOL_CALL"})
        self.assertEqual(out, {})
        self.assertEqual(self.run_agy({"hookEventName": "Stop", "terminationReason": "ERROR"}), {})
        self.assertEqual(len(self.seen()), 2)

    def test_async_rewake_is_skipped(self):
        self.settings({"Stop": [{"hooks": [{"type": "command", "asyncRewake": True, "timeout": 21600,
                                            "command": self.hook("import time; time.sleep(60)\n")}]}]})
        self.assertEqual(self.run_agy({"hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL"}), {})
        self.assertEqual(self.seen(), [])

    def test_subagent_stop(self):
        cmd = self.hook("pass\n")
        self.settings({"Stop": [{"hooks": [{"type": "command", "command": cmd}]}],
                       "SubagentStop": [{"hooks": [{"type": "command", "command": cmd}]}]})
        self.run_agy({"hookEventName": "Stop", "conversationId": "sub", "rootConversationId": "c1",
                      "terminationReason": "NO_TOOL_CALL"})
        s = self.seen()[0]
        self.assertEqual((s["hook_event_name"], s["agent_id"], s["session_id"]), ("SubagentStop", "sub", "c1"))


if __name__ == "__main__":
    unittest.main()
