"""Tests for Antigravity CLI (agy) agents: starting one, its setup in agy, and its MCP server's hooks and tools.
Run: python3 -m unittest discover -s plugin/daemon -k test_agy"""
import json
import os
import sys
import tempfile
import time
import unittest
import unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.environ.setdefault("PEERLINK_HOME", tempfile.mkdtemp(prefix="peerlink-agy-test-"))

import peerlinkd  # noqa: E402
import peerlink_agy as agy  # noqa: E402

d = peerlinkd
CONV = "019ff422-3dbb-4048-8225-05f2e09ed1bb"


class StartingOne(unittest.TestCase):
    def setUp(self):
        d.load_config()
        self.addCleanup(d.agy_launches.clear)

    def launch(self, sp):
        calls = []

        def run(argv, **kw):
            calls.append(argv)
            return unittest.mock.Mock(returncode=0, stdout=json.dumps({"address": "t42"}), stderr="")
        with unittest.mock.patch.object(d, "find_hc", lambda: "/bin/hc"), unittest.mock.patch.object(agy, "find_agy", lambda: "/bin/agy"), \
                unittest.mock.patch.object(agy, "install", lambda *a: ""), unittest.mock.patch.object(agy, "trust_workspace", lambda p: True), \
                unittest.mock.patch.object(d.subprocess, "run", run):
            how, err = d.launch(sp)
        return how, err, next(c for c in calls if c[1:2] == ["run"])

    def test_an_agy_agent_starts_in_herdr_with_its_launch_id_model_and_effort(self):
        sp = {"id": "s9", "dir": "/x/api", "name": "gem", "space": "lab", "cli": "agy", "model": "gemini-4-neon", "effort": "high",
              "requester": {"id": "", "cwd": "/x/lead"}}
        how, err, argv = self.launch(sp)
        self.assertEqual((how, err), ("in the herdr app (hc attach t42)", ""))
        tail = argv[argv.index("peerlink.space=lab") + 1:]
        self.assertEqual(tail[1:4], [os.path.join(agy.HERE, "peerlink_agy.py"), "exec", "PEERLINK_AGY=s9"])
        self.assertIn("--", tail)
        self.assertEqual(tail[-8:-6], ["/bin/agy", "--no-server"])
        self.assertEqual(tail[-4:], ["--model", "gemini-4-neon", "--effort", "high"])
        allow = json.loads(tail[tail.index("--settings") + 1])["permissions"]["allow"]
        self.assertIn("mcp(peerlink/send_message)", allow)
        self.assertTrue(all(a.startswith("mcp(peerlink/") for a in allow), "only its own tools")
        self.assertEqual({k: d.agy_launches["s9"][k] for k in ("name", "space", "dir")}, {"name": "gem", "space": "lab", "dir": "/x/api"})

    def test_a_resumed_agy_conversation_starts_agy_on_it(self):
        sp = {"id": "resume-agy-019f", "dir": "/x/api", "name": "gem", "resume": "agy-" + CONV, "requester": {"name": "peerlink", "cwd": "/x/api"}}
        how, err, argv = self.launch(sp)
        self.assertEqual(argv[-2:], ["--conversation", CONV])
        self.assertTrue(d.resumable({"sid": "agy-" + CONV}))
        self.assertFalse(d.resumable({"sid": "agy-nope"}))
        self.assertEqual(d.resume_in_terminal({"sid": "agy-" + CONV, "terminal": "hc:t1@2"})[0], "")

    def test_the_launch_line_says_it_is_agy_and_a_claude_launch_is_unchanged(self):
        self.assertIn("Antigravity CLI: agy --no-server", d.launch_note({"cli": "agy", "model": "m1"}))
        self.assertTrue(d.launch_note({"cli": "agy", "model": "m1"}).endswith("--model m1."))
        self.assertEqual(d.launch_args({"model": "opus"}), ["--model", "opus"])

    def test_asking_for_another_kind_or_without_agy_or_herdr_is_refused(self):
        self.assertEqual(d.agent_cli(None), ("", ""))
        self.assertIn("claude or agy", d.agent_cli("codex")[1])
        with unittest.mock.patch.object(agy, "find_agy", lambda: ""):
            self.assertIn("isn't installed", d.agent_cli("agy")[1])
        with unittest.mock.patch.object(agy, "find_agy", lambda: "/bin/agy"), unittest.mock.patch.object(d, "find_hc", lambda: ""):
            self.assertIn("herdr", d.agent_cli("agy")[1])
        with unittest.mock.patch.object(agy, "find_agy", lambda: "/bin/agy"), unittest.mock.patch.object(d, "find_hc", lambda: "/bin/hc"):
            self.assertEqual(d.agent_cli("agy"), ("agy", ""))


class SetUpInAgy(unittest.TestCase):
    def setUp(self):
        # Never this machine's own ~/.gemini: another test module may have imported peerlink_agy first.
        patch = unittest.mock.patch.object(agy, "GEMINI", tempfile.mkdtemp(prefix="gemini-"))
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_folder_is_trusted_unless_it_has_agy_config_or_holds_home(self):
        work = tempfile.mkdtemp(prefix="agy-work-")
        self.assertTrue(agy.trust_workspace(work))
        self.assertTrue(agy.trust_workspace(work))  # once
        with open(os.path.join(agy.GEMINI, "antigravity-cli", "settings.json")) as f:
            self.assertEqual(json.load(f)["trustedWorkspaces"], [os.path.normpath(work)])
        own = tempfile.mkdtemp(prefix="agy-own-")
        os.makedirs(os.path.join(own, ".agents"))
        self.assertFalse(agy.trust_workspace(own))
        self.assertFalse(agy.trust_workspace(os.path.expanduser("~")))

    def test_the_plugin_and_mcp_entry_are_installed_once_and_again_when_they_change(self):
        ran = []
        ok = lambda argv, **kw: ran.append(argv) or unittest.mock.Mock(returncode=0, stdout="", stderr="")
        mark = os.path.join(agy.HOME, "agy", "installed")
        if os.path.exists(mark):
            os.remove(mark)
        self.assertEqual(agy.install("/bin/agy", "/usr/bin/python3", run=ok), "")
        self.assertEqual([a[1:3] for a in ran], [["plugin", "install"], ["mcp", "add"]])
        self.assertEqual(ran[1][3:], ["peerlink", "/usr/bin/python3", os.path.join(agy.HERE, "peerlink_agy.py"), "mcp"])
        with open(os.path.join(agy.HOME, "agy-plugin", "hooks.json")) as f:
            hooks = json.load(f)["peerlink"]
        self.assertEqual(sorted(hooks), ["PostToolUse", "PreInvocation", "PreToolUse", "SessionStart", "Stop"])
        self.assertTrue(hooks["SessionStart"][0]["command"].endswith("peerlink_agy.py hook SessionStart"))
        self.assertEqual(hooks["PreToolUse"][0]["matcher"], "*")
        agy.install("/bin/agy", "/usr/bin/python3", run=ok)
        self.assertEqual(len(ran), 2, "nothing changed: not again")
        agy.install("/bin/agy", "/opt/python3", run=ok)
        self.assertEqual(len(ran), 4)
        fail = lambda argv, **kw: unittest.mock.Mock(returncode=1, stdout="", stderr="not signed in")
        self.assertIn("not signed in", agy.install("/bin/agy", "/other/python3", run=fail))


class FakeDaemon:
    def __init__(self):
        self.calls = []
        self.inbox = []

    def __call__(self, method, path, body=None, timeout=10):
        self.calls.append((method, path, body))
        if path == "/api/sessions":
            return 200, {"name": body["name"], "config": {"space": "lab", "role": "Writes the docs", "lead": "Alex", "guidance": "Talk to peers.",
                                                          "rules": [{"id": "r1", "text": "Be brief."}]}}
        if path.endswith("/heartbeat"):
            box, self.inbox = self.inbox, []
            return 200, {"name": "gem", "config": {"space": "lab", "role": "Writes the docs", "lead": "Alex", "guidance": "Talk to peers.",
                                                  "rules": [{"id": "r1", "text": "Be brief."}, {"id": "r2", "text": "Ask with buttons."}]},
                         "inbox": box}
        if path == "/api/messages":
            return 200, {"to": body["to"], "id": "m9"}
        if path == "/api/config":
            return 200, {"max_message_chars": 100}
        return 200, {}


class TheAgentsSide(unittest.TestCase):
    def agent(self):
        a = agy.Agent("s9")
        a.who = {"name": "gem", "dir": "/x/api"}
        a.call = FakeDaemon()
        a.terminal_key = lambda: "hc:t42@10"
        a.term = "t42"
        return a

    def test_session_start_registers_the_conversation_and_briefs_it(self):
        a = self.agent()
        with unittest.mock.patch.object(agy.threading, "Thread"):
            out = a.hook("SessionStart", {"conversationId": CONV, "cwd": "/x/api", "modelName": "gemini-4-neon"})
        reg = a.call.calls[0][2]
        self.assertEqual((reg["id"], reg["name"], reg["cwd"], reg["terminal"]), ("agy-" + CONV, "gem", "/x/api", "hc:t42@10"))
        self.assertTrue(reg["plugin"].startswith("peerlink-agy "))
        brief = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        for part in ("Talk to peers.", 'Peers know you as "gem" in the "lab" space', "Writes the docs", "Alex leads your space", "- r1: Be brief.",
                     "Antigravity CLI"):
            self.assertIn(part, brief)

    def test_it_registers_at_once_and_becomes_its_conversation_when_agy_names_it(self):
        a = self.agent()
        with unittest.mock.patch.object(agy.threading, "Thread"):
            a.start()
            first = a.sid
            self.assertTrue(first.startswith("agy-new-"))
            self.assertFalse(peerlinkd.resumable({"sid": first}), "no conversation to resume yet")
            a.hook("SessionStart", {"conversationId": CONV, "cwd": "/x/api"})
        reg = [c[2] for c in a.call.calls if c[1] == "/api/sessions"]
        self.assertEqual((reg[1]["id"], reg[1]["succeeds"]), ("agy-" + CONV, first))
        self.assertEqual(a.sid, "agy-" + CONV)
        b = self.agent()
        b.who["resume"] = "agy-" + CONV
        with unittest.mock.patch.object(agy.threading, "Thread"):
            b.start()
            b.hook("SessionStart", {"conversationId": CONV, "cwd": "/x/api"})
        self.assertEqual([c[2]["id"] for c in b.call.calls if c[1] == "/api/sessions"], ["agy-" + CONV], "a resumed one is its conversation from the start")

    def test_a_rule_added_later_reaches_it_at_the_start_of_its_next_turn_only(self):
        a = self.agent()
        with unittest.mock.patch.object(agy.threading, "Thread"):
            a.hook("SessionStart", {"conversationId": CONV, "cwd": "/x/api"})
        a.busy = False
        out = a.hook("PreInvocation", {"invocationNum": 0})
        self.assertIn("- r2: Ask with buttons.", out["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertEqual(a.hook("PreInvocation", {"invocationNum": 0}), {})
        self.assertTrue(a.busy)

    def test_messages_that_came_during_a_turn_keep_it_going_and_an_idle_one_has_them_typed_in(self):
        a = self.agent()
        with unittest.mock.patch.object(agy.threading, "Thread"):
            a.hook("SessionStart", {"conversationId": CONV, "cwd": "/x/api"})
        a.call.inbox = [{"id": "m5", "from": "s-alex", "from_name": "Alex", "text": "Status?", "expects_reply": True, "ts": 1}]
        a.heartbeat()
        out = a.hook("Stop", {"terminationReason": "NO_TOOL_CALL"})
        self.assertEqual(out["decision"], "continue")
        self.assertEqual(out["reason"].split("\n")[:2], ["↘ Alex · m5 · reply expected", "Status?"])
        self.assertEqual(a.to_ack, ["m5"])
        self.assertEqual(a.hook("Stop", {"terminationReason": "NO_TOOL_CALL"}), {})
        self.assertFalse(a.busy)
        a.call.inbox = [{"id": "m6", "from": "s-alex", "from_name": "Alex", "text": "Ping", "task": "t3", "ts": 2}]
        a.heartbeat()
        typed = []
        a.hc = lambda *args, **kw: typed.append(args) or ""
        a.wake()
        self.assertEqual(typed[0][:2], ("send", "t42"))
        self.assertTrue(typed[0][2].startswith("↘ Alex · m6 · task t3\nPing"))
        self.assertTrue(a.busy)

    def test_messages_from_a_turn_that_was_cancelled_wait_for_it_to_be_idle(self):
        a = self.agent()
        with unittest.mock.patch.object(agy.threading, "Thread"):
            a.hook("SessionStart", {"conversationId": CONV, "cwd": "/x/api"})
        a.call.inbox = [{"id": "m5", "from": "s-alex", "from_name": "Alex", "text": "Status?", "ts": 1}]
        a.heartbeat()
        self.assertEqual(a.hook("Stop", {"terminationReason": "USER_CANCELED"}), {})
        self.assertIn("m5", a.pending)
        self.assertEqual(a.to_ack, [])

    def test_its_own_tools_never_ask_and_a_permission_dialog_is_reported_with_what_it_asks(self):
        a = self.agent()
        with unittest.mock.patch.object(agy.threading, "Thread"):
            a.hook("SessionStart", {"conversationId": CONV, "cwd": "/x/api"})
        self.assertEqual(a.hook("PreToolUse", {"toolCall": {"name": "mcp_peerlink_send_message"}}), {"decision": "allow"})
        self.assertEqual(a.hook("PreToolUse", {"toolCall": {"name": "run_command"}}), {})
        a.screen = lambda: ("● Ran (git push)\nCommand\n" + "─" * 40 + "\nRequesting permission for:\n   git push origin main\n"
                            "Run this command?\n> 1. Yes, run command\n  4. No, cancel")
        a.watch_prompt()
        self.assertEqual(a.call.calls[-1][1:], ("/api/sessions/agy-" + CONV + "/prompting",
                                                 {"kind": "permission", "tool": "run_command",
                                                  "input": {"command": "git push origin main", "question": "Run this command?"}}))
        n = len(a.call.calls)
        a.watch_prompt()
        self.assertEqual(len(a.call.calls), n, "reported once")
        a.hook("PostToolUse", {"toolCall": {"name": "run_command"}})
        self.assertEqual(a.call.calls[-1][2], {"clear": True})

    def test_an_mcp_tools_dialog_reads_as_what_it_is_for(self):
        screen = ("● Called 1 MCP tool (peerlink/send_message)\nMCP\n" + "─" * 60 + "\npeerlink/send_message\nAllow calling this tool?\n"
                  "> 1. Yes, allow tool call\n  2. Yes, and always allow\n  4. No, deny tool call")
        self.assertEqual(agy.dialog(screen), ("peerlink/send_message", "Allow calling this tool?"))
        self.assertIsNone(agy.dialog("> Auto mode: edits & safe commands auto-approved\n? for shortcuts"))

    def test_send_message_speaks_as_this_session_and_checks_the_length(self):
        a = self.agent()
        with unittest.mock.patch.object(agy.threading, "Thread"):
            a.hook("SessionStart", {"conversationId": CONV, "cwd": "/x/api"})
        self.assertEqual(a.tool("send_message", {"to": "user", "text": "Done?", "expects_reply": True, "options": ["Yes", "No"]}),
                         "Sent to user (m9). Their reply will arrive as a message.")
        sent = next(c[2] for c in a.call.calls if c[1] == "/api/messages")
        self.assertEqual((sent["from"], sent["to"], sent["options"]), ("agy-" + CONV, "user", ["Yes", "No"]))
        with self.assertRaises(agy.Refused):
            a.tool("send_message", {"to": "Alex", "text": "x" * 101})

    def test_retire_ends_it_once_the_turn_is_over(self):
        a = self.agent()
        with unittest.mock.patch.object(agy.threading, "Thread"):
            a.hook("SessionStart", {"conversationId": CONV, "cwd": "/x/api"})
        self.assertIn("retire when this turn ends", a.tool("retire", {}))
        self.assertTrue(a.terminate)
        a.call.inbox = [{"id": "m7", "from": "s-alex", "from_name": "Alex", "text": "late", "ts": 3}]
        a.heartbeat()
        self.assertEqual(a.hook("Stop", {"terminationReason": "NO_TOOL_CALL"}), {}, "a retiring agent doesn't go on")


    def test_a_sub_agent_agy_starts_during_a_turn_is_not_this_peer(self):
        sub = "0c470dca-ee77-462e-b288-a08d4572a11d"
        a = self.agent()
        with unittest.mock.patch.object(agy.threading, "Thread"):
            a.hook("SessionStart", {"conversationId": CONV, "cwd": "/x/api"})
        a.call.inbox = [{"id": "m5", "from": "s-alex", "from_name": "Alex", "text": "Status?", "ts": 1}]
        a.heartbeat()
        n = len(a.call.calls)
        self.assertEqual(a.hook("SessionStart", {"conversationId": sub, "cwd": "/x/api"}), {}, "no briefing for it")
        self.assertEqual(a.hook("PreInvocation", {"conversationId": sub, "invocationNum": 0}), {})
        self.assertEqual(a.hook("PreToolUse", {"conversationId": sub, "toolCall": {"name": "mcp_peerlink_list_peers"}}), {"decision": "allow"})
        self.assertEqual(a.hook("Stop", {"conversationId": sub, "terminationReason": "NO_TOOL_CALL"}), {}, "its end isn't this turn's")
        self.assertEqual(len(a.call.calls), n, "never registered as another agent")
        self.assertEqual((a.sid, a.busy), ("agy-" + CONV, True))
        self.assertIn("m5", a.pending, "the message waits for this peer's own turn")
        out = a.hook("Stop", {"conversationId": CONV, "terminationReason": "NO_TOOL_CALL"})
        self.assertEqual(out["decision"], "continue")
        a.hook("Stop", {"conversationId": CONV, "terminationReason": "NO_TOOL_CALL"})
        new = "2ad32dc5-0a40-4737-9002-23ccfcaa5ff8"
        a.hook("SessionStart", {"conversationId": new, "cwd": "/x/api"})
        self.assertEqual(a.sid, "agy-" + new, "a conversation started while idle (/new) is its own")

    def test_messages_typed_in_before_agy_is_ready_are_typed_again(self):
        a = self.agent()
        with unittest.mock.patch.object(agy.threading, "Thread"):
            a.start()
        typed, screen = [], [""]
        a.hc = lambda *args, **kw: typed.append(args) or ""
        a.screen = lambda: screen[0]
        a.call.inbox = [{"id": "m5", "from": "s-alex", "from_name": "Alex", "text": "Your brief", "ts": 1}]
        a.heartbeat()
        a.wake()
        a.check_woken()
        self.assertEqual(len(typed), 1, "not before it had time to start")
        a.woke = (a.woke[0] - agy.WAKE_CONFIRM_S, *a.woke[1:])
        a.check_woken()
        self.assertEqual([t[0] for t in typed], ["send", "send"], "lost: typed again")
        screen[0] = "> ↘ Alex · m5 · message\nYour brief"
        a.woke = (a.woke[0] - agy.WAKE_CONFIRM_S, *a.woke[1:])
        a.check_woken()
        self.assertEqual(typed[-1], ("keys", "t42", "enter"), "still in its prompt: submitted")
        a.hook("PreInvocation", {"invocationNum": 0})
        self.assertIsNone(a.woke, "a turn started")
        a.woke = (0, [], agy.WAKE_TRIES)
        a.check_woken()
        self.assertFalse(a.busy, "gives up after a few tries")

class OutsidePeerlink(unittest.TestCase):
    def test_a_session_peerlink_did_not_start_gets_no_tools_and_its_hooks_answer_nothing(self):
        import io
        rd = io.StringIO("\n".join(json.dumps(m) for m in [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_peers"}}]) + "\n")
        wr = io.StringIO()
        agy.serve_mcp(None, rd, wr)
        out = [json.loads(line) for line in wr.getvalue().splitlines()]
        self.assertEqual(out[0]["result"]["protocolVersion"], "2025-11-25")
        self.assertEqual(out[1]["result"]["tools"], [])
        self.assertTrue(out[2]["result"]["isError"])
        with unittest.mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(agy.ENV, None)
            with unittest.mock.patch.object(sys, "stdin", io.StringIO("{}")), unittest.mock.patch.object(sys, "stdout", io.StringIO()) as so:
                started = time.time()
                agy.main_hook("SessionStart")
                self.assertEqual(so.getvalue().strip(), "{}")
                self.assertLess(time.time() - started, 1)

    def test_every_tool_has_a_schema(self):
        names = [t["name"] for t in agy.tools_list()]
        self.assertIn("send_message", names)
        self.assertEqual(len(names), len(set(names)))


if __name__ == "__main__":
    unittest.main()
