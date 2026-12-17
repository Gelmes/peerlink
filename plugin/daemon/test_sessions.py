"""Sessions for paired apps (steps 2a and 2b of the app API): each running agent's state, the prompt waiting in its
terminal, and an answer to that prompt sent as keys, through a fake hc that plays the screens and logs the keys.
Run: python3 -m unittest discover -s plugin/daemon -p test_sessions.py"""
import http.client
import json
import os
import stat
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from rig import Rig  # noqa: E402
import test_clients  # noqa: E402

FAKE_HC = r'''
import json, os, sys
d = os.environ["FAKE_HC_DIR"]
prog, args = sys.argv[1], sys.argv[2:]
if prog == "herdr-app":
    with open(os.path.join(d, "keys.log"), "a", encoding="utf-8") as f:
        f.write(json.dumps(["herdr-app", *args]) + "\n")
    sys.exit(0)
with open(os.path.join(d, "screens.json"), encoding="utf-8") as f:
    screens = json.load(f)
if args[:1] == ["read"]:
    sys.stdout.buffer.write((screens[0] if screens else "").encode("utf-8"))
    sys.exit(0)
if args[:1] in (["keys"], ["send"]):
    with open(os.path.join(d, "keys.log"), "a", encoding="utf-8") as f:
        f.write(json.dumps(args) + "\n")
    if len(screens) > 1:
        with open(os.path.join(d, "screens.json"), "w", encoding="utf-8") as f:
            json.dump(screens[1:], f)
    sys.exit(0)
sys.exit(1)
'''

PERMISSION = "Bash command\n  rm -rf build\nDo you want to proceed?\n❯ 1. Yes\n  2. No, and tell Claude what to do differently (esc)"


class SessionsTest(unittest.TestCase):
    app = test_clients.ClientTest.app

    def setUp(self):
        self.hc = tempfile.mkdtemp(prefix="peerlink-fake-hc-")
        script = os.path.join(self.hc, "fake_hc.py")
        with open(script, "w", encoding="utf-8") as f:
            f.write(FAKE_HC)
        # herdr-app too, so a focus never reaches a real herdr window: it logs its arguments as hc does.
        for name in ("hc", "herdr-app"):
            if os.name == "nt":
                with open(os.path.join(self.hc, f"{name}.cmd"), "w") as f:
                    f.write(f'@"{sys.executable}" "{script}" {name} %*\n')
            else:
                exe = os.path.join(self.hc, name)
                with open(exe, "w") as f:
                    f.write(f'#!/bin/sh\nexec "{sys.executable}" "{script}" {name} "$@"\n')
                os.chmod(exe, os.stat(exe).st_mode | stat.S_IEXEC)
        self.screens([""])
        self.claude = tempfile.mkdtemp(prefix="peerlink-claude-dir-")
        self.rig = Rig(config={"use_herdr": False},
                       env={"PATH": self.hc + os.pathsep + os.environ.get("PATH", ""), "FAKE_HC_DIR": self.hc,
                            "CLAUDE_CONFIG_DIR": self.claude})
        self.rig.__enter__()
        self.addCleanup(self.rig.__exit__, None, None, None)
        self.sid = "11111111-2222-3333-4444-555555555555"
        code, out = self.rig.call("POST", "/api/sessions", {"id": self.sid, "name": "builder", "cwd": self.rig.folder("builder"),
                                                            "plugin": "rig", "terminal": "hc:t9@123"})
        self.assertEqual(code, 200, out)

    def screens(self, screens):
        with open(os.path.join(self.hc, "screens.json"), "w", encoding="utf-8") as f:
            json.dump(screens, f)

    def keys(self):
        path = os.path.join(self.hc, "keys.log")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as f:
            return [json.loads(x) for x in f if x.strip()]

    def paired(self, scope):
        inv = self.rig.user("POST", "/api/clients/invites", {"scopes": [scope]})
        code, out = self.app("POST", "/register", body={"name": f"app-{scope}", "invite": inv["invite"], "scopes": [scope]})
        self.assertEqual(code, 200, out)
        return out["token"]

    def row(self, token):
        code, out = self.app("GET", "/sessions", token)
        self.assertEqual(code, 200, out)
        return next(r for r in out["sessions"] if r["sid"] == self.sid)

    def prompting(self, **body):
        code, out = self.rig.call("POST", f"/api/sessions/{self.sid}/prompting", body)
        self.assertEqual(code, 200, out)
        return out["prompt"]

    def test_a_session_row_is_keyed_on_its_agent_and_says_working_idle_or_waiting(self):
        token = self.paired("read")
        row = self.row(token)
        self.assertTrue(row["id"].startswith("a"), row)
        self.assertEqual((row["name"], row["terminal"], row["state"], row["prompt"]), ("builder", "t9", "idle", None))
        self.assertEqual((row["model"], row["effort"]), ("", ""), "nothing said yet")
        self.rig.call("POST", f"/api/sessions/{self.sid}/heartbeat", {"busy": True, "model": "claude-sonnet-5-5", "effort": "high"})
        self.assertEqual(self.row(token)["state"], "working")
        self.assertEqual((self.row(token)["model"], self.row(token)["effort"]), ("claude-sonnet-5-5", "high"))
        p = self.prompting(kind="permission", tool="Bash", input={"command": "rm -rf build", "description": "Clean"})
        row = self.row(token)
        self.assertEqual(row["state"], "waiting")
        self.assertEqual({k: row["prompt"][k] for k in ("id", "kind", "tool", "summary")},
                         {"id": p["id"], "kind": "permission", "tool": "Bash", "summary": "rm -rf build"})
        self.assertIn("# Clean", row["prompt"]["detail"])
        # A Notification for the same prompt changes nothing; another tool's run leaves it open; its own closes it.
        self.assertEqual(self.prompting(kind="permission", source="notification", message="Claude needs your permission")["id"], p["id"])
        self.assertEqual(self.prompting(clear=True, tool="Read")["id"], p["id"])
        self.assertIsNone(self.prompting(clear=True, tool="Bash"))
        self.assertEqual(self.row(token)["state"], "working")
        # The agent id names it in the URL as well as its session id.
        self.assertEqual(self.app("GET", "/sessions", token)[1]["host"], self.rig.call("GET", "/api/health")[1]["host"])

    def test_a_turn_that_ended_with_an_answer_is_your_turn_with_its_last_words(self):
        token = self.paired("read")
        self.rig.call("POST", f"/api/sessions/{self.sid}/heartbeat", {"busy": True})
        working = self.row(token)
        self.assertGreater(working["last_activity"], time.time() - 5)  # a running turn is active now, not when it began
        long = "First part. " * 40 + "Done: PR #12 is open,\n\nwaiting on review."
        code, out = self.rig.call("POST", f"/api/sessions/{self.sid}/turn", {"answer": long, "reason": "answer"})
        self.assertEqual(code, 200, out)
        row = self.row(token)
        self.assertEqual(row["state"], "your_turn")
        self.assertTrue(row["last_message"].endswith("Done: PR #12 is open, waiting on review."), row["last_message"])
        self.assertLessEqual(len(row["last_message"]), 300)
        self.assertTrue(row["last_message"].startswith("…"))
        self.assertGreater(row["last_activity"], time.time() - 5)
        # Its next turn ends that; one interrupted, or with nothing to say, leaves it idle and keeps the last words.
        self.rig.call("POST", f"/api/sessions/{self.sid}/heartbeat", {"busy": True})
        self.assertEqual(self.row(token)["state"], "working")
        self.rig.call("POST", f"/api/sessions/{self.sid}/turn", {"answer": "", "reason": "aborted"})
        row = self.row(token)
        self.assertEqual(row["state"], "idle")
        self.assertTrue(row["last_message"].endswith("waiting on review."))
        self.assertEqual(self.rig.call("POST", "/api/sessions/nobody/turn", {"answer": "x", "reason": "answer"})[0], 404)

    def test_the_stream_sends_a_session_event_when_a_prompt_opens(self):
        token = self.paired("read")
        conn = http.client.HTTPConnection("127.0.0.1", self.rig.port, timeout=10)
        conn.request("GET", "/api/client/stream", headers={"Host": f"127.0.0.1:{self.rig.port}", "Authorization": f"Bearer {token}"})
        resp = conn.getresponse()
        self.addCleanup(conn.close)

        def next_session():
            event = None
            end = time.time() + 8
            while time.time() < end:
                line = resp.fp.readline().decode().strip()
                if line.startswith("event: "):
                    event = line[7:]
                elif line.startswith("data: ") and event == "session":
                    return json.loads(line[6:])
            self.fail("no session event")

        self.assertEqual(next_session()["state"], "idle")
        self.prompting(kind="permission", tool="Bash", input={"command": "make"})
        got = next_session()
        self.assertEqual((got["state"], got["prompt"]["summary"]), ("waiting", "make"))

    def test_a_permission_notification_on_its_own_says_what_it_is_for(self):
        drive = self.paired("drive")
        # The tool call running when it came: named, with its input, as a PermissionRequest's would be.
        p = self.prompting(kind="permission", source="notification", message="Claude needs your permission",
                           tool="mcp__x__deploy", input={"target": "staging"})
        self.assertEqual((p["kind"], p["tool"]), ("permission", "mcp__x__deploy"))
        self.assertIn("staging", p["summary"])
        self.assertIsNone(self.prompting(clear=True))
        # Nothing known: the notification's own words, as before.
        self.assertEqual(self.prompting(kind="permission", source="notification", message="Claude needs your permission")["summary"],
                         "Claude needs your permission")
        self.assertIsNone(self.prompting(clear=True))
        # peerlink's own question (a rule change): its text, answered only at the desk.
        ask = 'Rules lead builder asks to add rule r9 "Always run the tests" for every space. Allow it?'
        p = self.prompting(kind="permission", source="notification", message="Claude needs your permission",
                           desk=True, tool="Rule", summary=ask)
        self.assertEqual((p["kind"], p["tool"], p["summary"], p["detail"]), ("desk", "Rule", ask, ask))
        aid = self.row(drive)["id"]
        code, out = self.app("POST", f"/sessions/{aid}/prompt", drive, {"prompt_id": p["id"], "decision": "allow"})
        self.assertEqual(code, 409, out)
        self.assertIn("at the desk", out["error"])
        self.assertEqual(self.keys(), [])
        self.assertIsNone(self.prompting(clear=True))

    def test_an_app_with_drive_allows_a_permission_prompt_by_pressing_1(self):
        p = self.prompting(kind="permission", tool="Bash", input={"command": "rm -rf build"})
        self.screens([PERMISSION, "done"])
        manage = self.paired("manage")
        code, out = self.app("POST", f"/sessions/{self.sid}/prompt", manage, {"prompt_id": p["id"], "decision": "allow"})
        self.assertEqual(code, 403, out)
        self.assertIn("drive", out["error"])
        drive = self.paired("drive")
        aid = self.row(drive)["id"]
        self.assertEqual(self.app("POST", f"/sessions/{aid}/prompt", drive, {"prompt_id": "p999", "decision": "allow"})[0], 409)
        code, out = self.app("POST", f"/sessions/{aid}/prompt", drive, {"prompt_id": p["id"], "decision": "allow"})
        self.assertEqual(code, 200, out)
        self.assertEqual(self.keys(), [["keys", "t9", "1"]])
        self.assertIsNone(self.row(drive)["prompt"])
        # Twice is refused: the prompt is gone.
        self.assertEqual(self.app("POST", f"/sessions/{aid}/prompt", drive, {"prompt_id": p["id"], "decision": "allow"})[0], 409)

    def test_deny_presses_esc_and_an_agent_holding_the_key_cannot_answer(self):
        p = self.prompting(kind="permission", tool="Bash", input={"command": "rm -rf build"})
        self.screens([PERMISSION, "done"])
        self.assertEqual(self.rig.call("POST", f"/api/sessions/{self.sid}/prompt", {"prompt_id": p["id"], "decision": "deny"})[0], 403)
        self.assertEqual(self.keys(), [])
        out = self.rig.user("POST", f"/api/sessions/{self.sid}/prompt", {"prompt_id": p["id"], "decision": "deny"})
        self.assertEqual(out.get("answer"), "deny", out)
        self.assertEqual(self.keys(), [["keys", "t9", "esc"]])

    def test_a_prompt_the_desk_already_answered_is_refused_and_cleared(self):
        p = self.prompting(kind="permission", tool="Bash", input={"command": "rm -rf build"})
        self.screens(["$ claude is working…"])
        drive = self.paired("drive")
        code, out = self.app("POST", f"/sessions/{self.sid}/prompt", drive, {"prompt_id": p["id"], "decision": "allow"})
        self.assertEqual((code, out.get("state")), (409, "answered-elsewhere"), out)
        self.assertEqual(self.keys(), [])
        self.assertIsNone(self.row(drive)["prompt"])

    def test_a_question_box_is_answered_key_by_key_and_leaves_the_inbox(self):
        qs = [{"question": "Which branch?", "header": "Branch", "multiSelect": False,
               "options": [{"label": "main", "description": ""}, {"label": "dev", "description": ""}]},
              {"question": "Which checks?", "header": "Checks", "multiSelect": True,
               "options": [{"label": "lint"}, {"label": "unit"}, {"label": "e2e"}]}]
        code, asked = self.rig.call("POST", f"/api/sessions/{self.sid}/asking", {"questions": qs})
        self.assertEqual(code, 200, asked)
        drive = self.paired("drive")
        p = self.row(drive)["prompt"]
        self.assertEqual((p["kind"], len(p["questions"]), p["questions"][1]["multiSelect"]), ("question", 2, True))
        self.screens(["Which branch?\n1. main\n2. dev\nEnter to select",
                      "Which checks?\n1. lint\n2. unit\n3. e2e\nEnter to select",
                      "Review your answers\n1. Submit answers", "done"])
        bad = self.app("POST", f"/sessions/{self.sid}/prompt", drive, {"prompt_id": p["id"], "answers": [{"pick": [0]}]})
        self.assertEqual(bad[0], 400, bad)
        code, out = self.app("POST", f"/sessions/{self.sid}/prompt", drive,
                             {"prompt_id": p["id"], "answers": [{"pick": [1]}, {"pick": [0, 2]}]})
        self.assertEqual(code, 200, out)
        self.assertEqual(self.keys(), [["keys", "t9", "2"], ["keys", "t9", "1", "3", "right"], ["keys", "t9", "1"]])
        self.assertIsNone(self.row(drive)["prompt"])
        feed = self.rig.user("GET", "/api/feed")["messages"]
        self.assertTrue(next(m for m in feed if m["id"] == asked["id"])["state"] in ("dismissed", "done"), asked)

    def test_an_agent_in_no_terminal_peerlink_reaches_is_answered_at_the_desk(self):
        sid = "99999999-2222-3333-4444-555555555555"
        self.rig.call("POST", "/api/sessions", {"id": sid, "name": "plain", "cwd": self.rig.folder("plain"), "plugin": "rig"})
        code, out = self.rig.call("POST", f"/api/sessions/{sid}/prompting", {"kind": "permission", "tool": "Bash", "input": {"command": "ls"}})
        drive = self.paired("drive")
        code, out = self.app("POST", f"/sessions/{sid}/prompt", drive, {"prompt_id": out["prompt"]["id"], "decision": "allow"})
        self.assertEqual(code, 409, out)
        self.assertIn("desk", out["error"])
        code, out = self.app("POST", f"/sessions/{sid}/type", drive, {"text": "hello"})
        self.assertEqual((code, out.get("state")), (409, "no-terminal"), out)

    def test_an_app_with_drive_types_a_message_at_the_prompt_as_the_user(self):
        manage = self.paired("manage")
        self.assertEqual(self.app("POST", f"/sessions/{self.sid}/type", manage, {"text": "hi"})[0], 403)
        self.assertEqual(self.rig.call("POST", f"/api/sessions/{self.sid}/type", {"text": "hi"})[0], 403)
        drive = self.paired("drive")
        aid = self.row(drive)["id"]
        self.assertEqual(self.app("POST", f"/sessions/{aid}/type", drive, {"text": "  \r\n "})[0], 400)
        # (Windows' fake hc is a .cmd file, and cmd cuts an argument at a newline: the real hc.exe gets it whole.)
        sent, typed = ("/review the diff then push\x07 ", "/review the diff then push") if os.name == "nt" \
            else ("/review the diff\r\nthen push\x07 ", "/review the diff\nthen push")
        code, out = self.app("POST", f"/sessions/{aid}/type", drive, {"text": sent})
        self.assertEqual(code, 200, out)
        self.assertEqual((out["id"], out["chars"]), (aid, len(typed)))
        # A plain send, not --force: hc refuses it while a dialog is up rather than answer the dialog.
        self.assertEqual(self.keys(), [["send", "t9", typed]])
        # While a prompt waits, typing is refused with the prompt to answer.
        p = self.prompting(kind="permission", tool="Bash", input={"command": "make"})
        code, out = self.app("POST", f"/sessions/{aid}/type", drive, {"text": "hello"})
        self.assertEqual((code, out["state"], out["prompt"]["id"]), (409, "prompt", p["id"]), out)
        self.assertEqual(len(self.keys()), 1)
        # A stopped agent: 409 gone.
        self.rig.call("DELETE", f"/api/sessions/{self.sid}")
        code, out = self.app("POST", f"/sessions/{aid}/type", drive, {"text": "hello"})
        self.assertEqual((code, out.get("state")), (409, "gone"), out)

    def test_keys_presses_named_keys_and_refuses_others(self):
        drive = self.paired("drive")
        self.assertEqual(self.app("POST", f"/sessions/{self.sid}/keys", drive, {"keys": ["rm -rf"]})[0], 400)
        self.assertEqual(self.app("POST", f"/sessions/{self.sid}/keys", drive, {"keys": []})[0], 400)
        code, out = self.app("POST", f"/sessions/{self.sid}/keys", drive, {"keys": ["Escape"]})
        self.assertEqual((code, out["keys"]), (200, ["esc"]), out)
        code, out = self.app("POST", f"/sessions/{self.sid}/keys", drive, {"keys": ["shift+tab", "ctrl+c", "2"]})
        self.assertEqual(code, 200, out)
        self.assertEqual(self.keys(), [["keys", "t9", "esc"], ["keys", "t9", "shift+tab", "ctrl+c", "2"]])

    def transcript(self, *records):
        folder = os.path.join(self.claude, "projects", "".join(c if c.isalnum() else "-" for c in self.rig.folder("builder")))
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, self.sid + ".jsonl"), "a", encoding="utf-8", newline="") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")

    def test_an_app_reads_an_agents_chat_from_its_transcript_and_then_only_whats_new(self):
        say = lambda kind, content, uuid: {"type": kind, "uuid": uuid, "timestamp": "2026-12-01T10:00:00Z", "message": {"content": content}}
        self.transcript(say("user", "fix the build", "u1"),
                        say("assistant", [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "make"}}], "a1"))
        read = self.paired("read")
        aid = self.row(read)["id"]
        code, out = self.app("GET", f"/sessions/{aid}/transcript", read)
        self.assertEqual(code, 200, out)
        self.assertEqual((out["id"], out["sid"]), (aid, self.sid))
        self.assertEqual([(i["kind"], i.get("text") or i.get("summary")) for i in out["items"]], [("text", "fix the build"), ("tool", "make")])
        self.transcript(say("user", [{"type": "tool_result", "tool_use_id": "t1", "content": "built"}], "u2"),
                        say("assistant", [{"type": "text", "text": "Done."}], "a2"))
        code, more = self.app("GET", f"/sessions/{aid}/transcript?after={out['cursor']}", read)
        self.assertEqual([(i["id"], (i.get("result") or {}).get("text") or i.get("text")) for i in more["items"]], [("t1", "built"), ("a2:0", "Done.")])
        # The agent key holds no scopes; a stopped agent is 409 gone.
        self.assertEqual(self.rig.call("GET", f"/api/sessions/{self.sid}/transcript")[0], 403)
        self.assertEqual(len(self.rig.user("GET", f"/api/sessions/{self.sid}/transcript")["items"]), 3)
        self.rig.call("DELETE", f"/api/sessions/{self.sid}")
        code, out = self.app("GET", f"/sessions/{aid}/transcript", read)
        self.assertEqual((code, out.get("state")), (409, "gone"), out)

    def test_the_stream_sends_transcript_events_for_a_chat_the_app_read(self):
        say = lambda text, uuid: {"type": "assistant", "uuid": uuid, "message": {"content": [{"type": "text", "text": text}]}}
        self.transcript(say("hello", "a1"))
        token = self.paired("read")
        aid = self.row(token)["id"]
        first = self.app("GET", f"/sessions/{aid}/transcript", token)[1]
        conn = http.client.HTTPConnection("127.0.0.1", self.rig.port, timeout=10)
        conn.request("GET", "/api/client/stream", headers={"Host": f"127.0.0.1:{self.rig.port}", "Authorization": f"Bearer {token}"})
        resp = conn.getresponse()
        self.addCleanup(conn.close)
        time.sleep(1.5)
        self.transcript(say("working on it", "a2"))
        event, end = None, time.time() + 8
        while time.time() < end:
            line = resp.fp.readline().decode().strip()
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: ") and event == "transcript":
                got = json.loads(line[6:])
                self.assertEqual((got["id"], got["session"]), (aid, aid))
                self.assertEqual([i["text"] for i in got["items"]], ["working on it"])
                self.assertNotEqual(got["cursor"], first["cursor"])
                return
        self.fail("no transcript event")

    def test_an_app_with_manage_ends_an_agent_or_shows_it_in_herdr(self):
        read, manage = self.paired("read"), self.paired("manage")
        self.assertEqual(self.app("POST", f"/sessions/{self.sid}/stop", read, {})[0], 403)
        code, out = self.app("POST", f"/sessions/{self.sid}/focus", manage, {})
        self.assertEqual((code, out.get("terminal")), (200, "t9"), out)
        self.assertEqual(self.keys(), [["herdr-app", "do", "agent.focus", "--terminal", "t9"]])
        code, out = self.app("POST", f"/sessions/{self.sid}/stop", manage, {})
        self.assertEqual((code, out["id"][:1]), (200, "a"), out)
        self.assertTrue(self.app("POST", f"/sessions/{self.sid}/stop", manage, {})[1].get("already"))
        self.assertEqual(self.app("POST", "/sessions/a999/stop", manage, {})[1].get("state"), "gone")


if __name__ == "__main__":
    unittest.main()
