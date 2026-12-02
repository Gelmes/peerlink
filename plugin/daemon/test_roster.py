"""Each agent once: a conversation opened a second time while it runs gets nothing, a pane that only shows an agent's
terminal (hc attach) is that agent's viewer and not an agent, a test rig's agents stay out of the live daemon, and the
copied Resume command runs in place inside a herdr pane."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["PEERLINK_HOME"] = tempfile.mkdtemp(prefix="peerlink-roster-test-")

import peerlinkd as d  # noqa: E402
from rig import Rig  # noqa: E402


def dead_pid():
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


class SameConversationTwice(unittest.TestCase):
    def test_the_second_process_gets_no_messages_and_takes_over_when_the_first_ends(self):
        with Rig() as rig:
            a = rig.agent("api")
            holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            self.addCleanup(holder.kill)
            first, second = holder.pid, os.getpid()  # two processes that both run
            body = {"id": a.sid, "name": "api", "cwd": a.cwd, "plugin": "rig"}
            self.assertEqual(rig.call("POST", "/api/sessions", {**body, "pid": first})[0], 200)
            b = rig.agent("web")
            b.send(to="api", text="for the first one")
            code, out = rig.call("POST", "/api/sessions", {**body, "pid": second, "terminal": "hc:t9@1"})
            self.assertEqual(code, 409)
            self.assertEqual(out["duplicate"]["name"], "api")
            code, out = rig.call("POST", f"/api/sessions/{a.sid}/heartbeat", {"pid": second, "busy": False})
            self.assertEqual(code, 409)
            self.assertNotIn("inbox", out)
            code, out = rig.call("POST", f"/api/sessions/{a.sid}/heartbeat", {"pid": first, "busy": False})
            self.assertEqual(code, 200)
            self.assertIn("for the first one", json.dumps(out.get("inbox", [])))
            rig.wait(lambda: "agent duplicate" in rig.output(), "the duplicate told to the user")
            # A third copy is refused too; once the first one ends, the second is that agent.
            self.assertEqual(rig.call("POST", "/api/sessions", {**body, "pid": dead_pid()})[0], 409)
            holder.kill()
            holder.wait()
            self.assertEqual(rig.call("POST", "/api/sessions", {**body, "pid": second})[0], 200)
            self.assertEqual(rig.call("POST", f"/api/sessions/{a.sid}/heartbeat", {"pid": second, "busy": False})[0], 200)


class QuestionBoxInTheTerminal(unittest.TestCase):
    def test_it_reaches_the_inbox_with_its_options_and_leaves_once_answered(self):
        with Rig() as rig:
            a = rig.agent("phone")
            qs = [{"question": "How should it be published?", "header": "Publish",
                   "options": [{"label": "Clean, keep history", "description": "one new commit"}, {"label": "Push as-is"}]}]
            code, out = rig.call("POST", f"/api/sessions/{a.sid}/asking", {"questions": qs})
            self.assertEqual(code, 200)
            items = [i for i in rig.user("GET", "/api/inbox")["items"] if i["kind"] == "question"]
            self.assertEqual(len(items), 1)
            self.assertIn("How should it be published?", items[0]["text"])
            self.assertIn("one new commit", items[0]["text"])
            # Answered in the terminal: it leaves the Inbox.
            self.assertEqual(rig.call("POST", f"/api/sessions/{a.sid}/asking", {"questions": None})[0], 200)
            self.assertFalse([i for i in rig.user("GET", "/api/inbox")["items"] if i["kind"] == "question"])
            # Asked again and answered in the Inbox: the answer reaches the agent as a message.
            mid = rig.call("POST", f"/api/sessions/{a.sid}/asking", {"questions": qs})[1]["id"]
            rig.user("POST", "/api/inbox", {"kind": "question", "id": mid, "action": "reply", "text": "Push as-is"})
            rig.wait(lambda: any("Push as-is" in m.get("text", "") for m in a.poll()), "the answer delivered")


class Roster(unittest.TestCase):
    def setUp(self):
        d.load_config(save=False)
        for name, value in (("sessions", {}), ("agent_of", {}), ("roster_cache", {"at": 0.0, "out": None})):
            p = unittest.mock.patch.object(d, name, value)
            p.start()
            self.addCleanup(p.stop)

    def run_roster(self, terms, info, procs):
        ls = unittest.mock.Mock(returncode=0, stdout=json.dumps({"terminals": terms}), stderr="")
        with unittest.mock.patch.object(d, "find_hc", lambda: "/bin/hc"), \
                unittest.mock.patch.object(d.subprocess, "run", lambda *a, **k: ls), \
                unittest.mock.patch.object(d, "hc_terminal", lambda addr: info.get(addr, {})), \
                unittest.mock.patch.object(d, "process_table", lambda: procs):
            return d.roster()

    def test_a_pane_attached_to_an_agents_terminal_is_its_viewer_not_another_agent(self):
        now = time.time()
        d.sessions["s1"] = {"id": "s1", "name": "honcho", "cwd": "/x", "pid": 500, "terminal": "hc:t2q@500", "last_seen": now}
        d.sessions["s2"] = {"id": "s2", "name": "rex", "cwd": "/x", "pid": 600, "terminal": "hc:t3f@600", "last_seen": now}
        terms = [
            {"address": "t10", "agent": "claude-code", "cwd": "/y", "state": "live", "where": "Center / Hub"},  # shell running hc attach
            {"address": "t19", "agent": "claude-code", "cwd": "/z", "state": "live", "where": "Center / 2"},   # hc attach in front
            {"address": "t14", "agent": "pwsh.exe", "cwd": "/x", "state": "live", "where": "Center / 3"},      # just a shell
            {"address": "t2q", "agent": "claude-code", "cwd": "/x", "state": "live", "name": "pl-honcho"},
            {"address": "t3f", "agent": "claude-code", "cwd": "/x", "state": "live", "name": "pl-rex"},
        ]
        info = {"t10": {"pid": 100, "foreground": {"argv": ["pwsh.exe"]}},
                "t19": {"pid": 190, "foreground": {"argv": ["hc", "attach", "t3f"]}},
                "t14": {"pid": 140, "foreground": {"argv": ["pwsh.exe"]}}}
        procs = [(101, 100, '"C:\\hc\\hc.exe" attach pl-honcho'), (500, 1, "claude.exe --resume s1"),
                 (600, 1, "claude.exe"), (700, 1, "claude.exe --resume s2"), (800, 1, "hc run --bg claude --resume s2")]
        out = self.run_roster(terms, info, procs)
        rows = {r["name"]: r for r in out["agents"]}
        self.assertEqual(set(rows), {"honcho", "rex"})
        self.assertEqual((rows["honcho"]["terminal"], rows["honcho"]["place"]), ("t2q", "Center / Hub"))
        self.assertEqual(rows["honcho"]["viewers"], [{"terminal": "t10", "place": "Center / Hub"}])
        self.assertEqual(rows["rex"]["place"], "Center / 2")
        self.assertEqual(rows["honcho"]["duplicates"], [])
        self.assertEqual([x["pid"] for x in rows["rex"]["duplicates"]], [700])  # not the hc run that started it
        self.assertEqual([t["terminal"] for t in out["other_terminals"]], ["t14"])

    def test_a_session_with_no_pid_on_record_is_not_its_own_duplicate(self):
        d.sessions["s1"] = {"id": "s1", "name": "george", "cwd": "/x", "terminal": "hc:t3b@9", "last_seen": time.time()}
        out = self.run_roster([], {}, [(900, 1, "claude.exe --resume s1")])
        self.assertEqual(out["agents"][0]["duplicates"], [])
        d.roster_cache.update(at=0.0, out=None)
        out = self.run_roster([], {}, [(900, 1, "claude.exe --resume s1"), (901, 1, "claude.exe --resume s1")])
        self.assertEqual([x["pid"] for x in out["agents"][0]["duplicates"]], [901])


class RigFolders(unittest.TestCase):
    def test_the_live_daemon_refuses_a_rig_agent_and_a_test_daemon_does_not(self):
        rig_cwd = tempfile.mkdtemp(prefix="peerlink-rig-work-")
        self.addCleanup(os.rmdir, rig_cwd)
        with unittest.mock.patch.object(d, "SCRATCH_HOME", False):
            self.assertTrue(d.rig_folder(os.path.join(rig_cwd, "web")))
            self.assertFalse(d.rig_folder("/Users/x/Projects/peerlink-rig-notes"))
            # Left behind in agents.json by a test: never resumed after a reboot.
            self.assertEqual(d.resume_one({"sid": "a1f339dd-383e-4a9e-8c17-5eabb0680f56", "cwd": rig_cwd})[0], "skipped")
        self.assertFalse(d.rig_folder(rig_cwd))


class ResumeCommand(unittest.TestCase):
    def test_it_runs_in_place_in_a_herdr_pane_and_detached_elsewhere(self):
        with unittest.mock.patch.dict(d.HAS_HC, {"hc": True}):
            cmd = d.resume_command("abc", "/x/api", "API")
        self.assertIn("HC_TERMINAL_ID", cmd)
        self.assertIn("claude --resume abc", cmd.split("else")[0])
        self.assertIn("hc attach pl-api", cmd.split("else")[1])
        with unittest.mock.patch.dict(d.HAS_HC, {"hc": False}):
            self.assertNotIn("hc", d.resume_command("abc", "/x/api", "API").replace("abc", ""))


if __name__ == "__main__":
    unittest.main()


class WindowsProcessTableTest(unittest.TestCase):
    """On Windows the process table is read in-process (no PowerShell, no WMI): it finds this process, its parent and
    its command line."""

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_it_lists_this_process_with_its_parent_and_command_line(self):
        import peerlinkd
        table = peerlinkd.win_process_table()
        me = [row for row in table if row[0] == os.getpid()]
        self.assertEqual(len(me), 1, me)
        self.assertEqual(me[0][1], os.getppid())
        self.assertIn("unittest", me[0][2])
