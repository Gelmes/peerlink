"""After a reboot: the list of running agents, the one question to you, resuming only on your yes, and the opt-in
start at login. Run: python3 -m unittest discover -s plugin/daemon -k reboot"""
import json
import os
import sys
import tempfile
import time
import unittest
import unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.environ.setdefault("PEERLINK_HOME", tempfile.mkdtemp(prefix="peerlink-reboot-test-"))

import peerlinkd as d  # noqa: E402
import reboot  # noqa: E402
from rig import Agent, Rig  # noqa: E402


SID = "5ad5fb3d-280a-400d-a0c1-c2b75da4f509"


def read(path):
    with open(path) as f:
        return f.read()


class RunningList(unittest.TestCase):
    NOW = 10_000.0

    def rec(self, sid, agent, seen_ago=1, **kw):
        return {"id": sid, "agent": agent, "name": agent, "cwd": f"/x/{agent}", "last_seen": self.NOW - seen_ago, **kw}

    def test_lists_live_agents_and_those_a_shutdown_may_have_ended(self):
        sessions = {"s1": self.rec("s1", "web"), "s2": self.rec("s2", "api", seen_ago=reboot.GRACE_S + 5)}
        left = {"s3": {**self.rec("s3", "ops"), "left": self.NOW - 20}, "s4": {**self.rec("s4", "old"), "left": self.NOW - reboot.GRACE_S - 1}}
        self.assertEqual([a["name"] for a in reboot.running(sessions, left, self.NOW)], ["ops", "web"])

    def test_leaves_out_terminated_agents_and_mcp_clients(self):
        sessions = {"s1": self.rec("s1", "web", terminate={"by": "you"}), "s2": self.rec("s2", "desk", plugin="peerlink-mcp 1.0"),
                    "s3": self.rec("s3", "api")}
        listed = reboot.running(sessions, {}, self.NOW, client=d.is_client)
        self.assertEqual([a["name"] for a in listed], ["api"])

    def test_one_entry_per_agent_its_newest_session(self):
        sessions = {"old": self.rec("old", "web", seen_ago=60), "new": self.rec("new", "web", seen_ago=2)}
        self.assertEqual([a["sid"] for a in reboot.running(sessions, {}, self.NOW)], ["new"])

    def test_asks_only_after_a_reboot_and_not_about_a_stale_list(self):
        snap = {"boot": 1000, "ts": self.NOW - 60, "agents": [{"sid": "s1", "cwd": "/x/web", "name": "web"}]}
        self.assertEqual(reboot.to_ask(snap, 1000 + reboot.SAME_BOOT_S - 1, self.NOW), [])  # the same boot: a daemon restart
        self.assertEqual([a["sid"] for a in reboot.to_ask(snap, 9000, self.NOW)], ["s1"])
        self.assertEqual(reboot.to_ask({**snap, "ts": self.NOW - reboot.SNAPSHOT_MAX_AGE_S - 1}, 9000, self.NOW), [])
        self.assertEqual(reboot.to_ask(None, 9000, self.NOW), [])

    def test_a_new_sign_in_counts_when_fast_startup_kept_the_boot_time(self):
        snap = {"boot": 1000, "login": 2000, "ts": self.NOW - 60, "agents": [{"sid": "s1", "cwd": "/x/web", "name": "web"}]}
        self.assertEqual(reboot.to_ask(snap, 1000, self.NOW, 2000), [])  # a daemon restart, or sleep
        self.assertEqual([a["sid"] for a in reboot.to_ask(snap, 1000, self.NOW, 9000)], ["s1"])
        self.assertEqual(reboot.to_ask(snap, 1000, self.NOW, 0), [])  # it can't be told now
        older = {k: v for k, v in snap.items() if k != "login"}
        self.assertEqual(reboot.to_ask(older, 1000, self.NOW, 9000), [])  # saved before sign-in times were kept

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_the_sign_in_time_is_read_and_in_the_past(self):
        at = reboot.login_time()
        self.assertLess(at, time.time())
        self.assertTrue(at == 0 or at > 1_500_000_000, at)  # 0 in a session nobody signed in to


class StartAtLogin(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="peerlink-login-")
        os.environ["PEERLINK_TEST_AUTOSTART_HOME"] = self.home
        self.addCleanup(os.environ.pop, "PEERLINK_TEST_AUTOSTART_HOME", None)
        self.kept = d.config.get("start_at_login")
        self.addCleanup(d.config.__setitem__, "start_at_login", self.kept)

    def test_off_by_default(self):
        self.assertIs(d.DEFAULT_CONFIG["start_at_login"], False)
        self.assertIn("start_at_login", d.BROWSER_ONLY_SETTINGS)
        self.assertIn("resume_after_reboot", d.BROWSER_ONLY_SETTINGS)

    def test_turning_it_on_adds_the_entry_and_off_removes_it(self):
        for platform in ("darwin", "linux"):
            argv = ["/usr/bin/python3", "/opt/peerlink/peerlinkd.py", "start"]
            self.assertEqual(reboot.autostart_install(argv, self.home, platform), "")
            self.assertTrue(reboot.autostart_installed(self.home, platform))
            path = reboot._plist_path(self.home) if platform == "darwin" else reboot._desktop_path(self.home)
            text = read(path)
            self.assertIn("/opt/peerlink/peerlinkd.py", text)
            self.assertEqual(reboot.autostart_remove(self.home, platform), "")
            self.assertFalse(reboot.autostart_installed(self.home, platform))
            self.assertEqual(reboot.autostart_remove(self.home, platform), "")  # gone already: still fine

    def test_a_linux_exec_line_quotes_as_the_desktop_spec_says(self):
        self.assertEqual(reboot._desktop_quote('/opt/my apps/$x"q'), '"/opt/my apps/\\\\$x\\\\"q"')

    @unittest.skipUnless(sys.platform in ("darwin", "linux"), "the LaunchAgent and the autostart file")
    def test_the_setting_drives_the_entry(self):
        d.config["start_at_login"] = True
        self.assertEqual(d.sync_autostart(), "")
        self.assertTrue(reboot.autostart_installed(self.home))
        self.assertIn(os.path.abspath(d.__file__), read(reboot._plist_path(self.home) if sys.platform == "darwin" else reboot._desktop_path(self.home)))
        d.config["start_at_login"] = False
        self.assertEqual(d.sync_autostart(), "")
        self.assertFalse(reboot.autostart_installed(self.home))


class TheQuestion(unittest.TestCase):
    def setUp(self):
        self.addCleanup(d.resume_ask.clear)
        d.resume_ask.clear()

    def test_a_resume_starts_claude_with_resume_and_its_id_only(self):
        self.assertEqual(d.launch_args({"resume": "5ad5fb3d-280a", "model": "opus", "effort": "max"}), ["--resume", "5ad5fb3d-280a"])

    def test_a_conversation_already_open_in_another_terminal_is_not_resumed_again(self):
        # Opened by hand with claude --resume and still starting up: no session has checked in yet.
        a = {"sid": SID, "cwd": HERE, "name": "web", "agent": "a9"}
        how, why = d.resume_one(a, [f"node C:\\npm\\claude\\cli.js --resume {SID}"])
        self.assertEqual(how, "skipped")
        self.assertIn("already open", why)
        # Another conversation's process doesn't count.
        self.assertEqual(d.already_running(a, ["claude --resume 77adf96c-0000-4000-8000-000000000000", "claude"]), "")

    def test_the_question_names_each_agent_folder_and_session(self):
        ask = {"agents": [{"sid": "5ad5fb3d-1111", "cwd": "/x/web", "name": "web"}, {"sid": "77adf96c-2222", "cwd": "/x/api", "name": ""}]}
        text = d.ask_view(ask)
        for part in ("web in /x/web (session 5ad5fb3d-1111)", "api in /x/api (session 77adf96c-2222)", "2 agents"):
            self.assertIn(part, text)

    def test_a_damaged_saved_question_is_asked_afresh(self):
        saved = {"boot": 1, "ts": time.time(), "agents": [{"sid": SID, "cwd": "/x/web", "name": "web"}], "ask": {"id": "bogus", "status": "denied"}}
        kept = d.BOOT[0]
        self.addCleanup(d.BOOT.__setitem__, 0, kept)
        d.BOOT[0] = 10_000_000
        d.ask_after_reboot(saved)
        self.assertEqual(d.resume_ask["id"], "b1")

    def test_a_session_id_that_isnt_one_is_never_typed_or_started(self):
        bad = ["s1; rm -rf ~", "$(touch x)", "5ad5fb3d-280a-400d-a0c1-c2b75da4f509 --dangerously-skip-permissions", "ZZZZZZZZ-280a-400d-a0c1-c2b75da4f509"]
        saved = {"boot": 1, "ts": time.time(), "agents": [{"sid": SID, "cwd": "/x/web", "name": "web"}]
                 + [{"sid": b, "cwd": f"/x/bad{n}", "name": f"bad{n}"} for n, b in enumerate(bad)]}
        kept = d.BOOT[0]
        self.addCleanup(d.BOOT.__setitem__, 0, kept)
        d.BOOT[0] = 10_000_000
        d.ask_after_reboot(saved)
        self.assertEqual([a["sid"] for a in d.resume_ask["agents"]], [SID])
        self.assertEqual([a["name"] for a in d.resume_ask["skipped"]], [f"bad{n}" for n in range(len(bad))])
        text = d.ask_view(d.resume_ask)
        self.assertIn("Not resumed, because the saved session id isn't a valid one", text)
        self.assertIn("bad0 in /x/bad0", text)
        self.assertNotIn("rm -rf", text)
        for b in bad + [""]:  # and resume_one refuses it outright, before any terminal or launch
            self.assertEqual(d.resume_one({"sid": b, "cwd": HERE})[0], "")

    def test_no_answer_within_a_day_is_a_no(self):
        d.resume_ask.update({"id": "b1", "created": time.time() - d.SPAWN_TTL_S - 1, "status": "pending", "agents": [{"sid": "s", "cwd": "/x"}]})
        self.assertTrue(d.expire_resume_ask(time.time()))
        self.assertEqual(d.resume_ask["status"], "expired")
        self.assertEqual(d.decide_resume("b1", True, "late")[0], 409)


class AfterARestart(unittest.TestCase):
    """The real daemon on the rig: agents run, the machine restarts (a new boot time and kill -9), you're asked."""

    def rig(self, boot="1000000"):
        self.sink = os.path.join(tempfile.mkdtemp(prefix="peerlink-launch-"), "launched.jsonl")
        rig = Rig(env={"PEERLINK_TEST_BOOT": boot, "PEERLINK_TEST_LAUNCH": self.sink})
        rig.__enter__()
        self.addCleanup(rig.__exit__, None, None, None)
        return rig

    def test_a_shutdown_with_fast_startup_asks_too(self):
        rig = self.rig()
        rig.env["PEERLINK_TEST_LOGIN"] = "1500000"
        rig.restart()
        web = Agent(rig, "web", rig.folder("web"))
        web.poll()
        rig.restart()  # the same sign-in: only the daemon restarted
        web.poll()
        with open(os.path.join(rig.home, "running.json")) as f:
            self.assertIsNone(json.load(f)["ask"])
        rig.env["PEERLINK_TEST_LOGIN"] = "2500000"  # signed in again, the boot time the same
        rig.crash()
        with open(os.path.join(rig.home, "running.json")) as f:
            self.assertEqual([a["name"] for a in json.load(f)["ask"]["agents"]], ["web"])

    def launched(self):
        try:
            with open(self.sink) as f:
                return [json.loads(line) for line in f]
        except OSError:
            return []

    def reboot(self, rig, boot="2000000"):
        rig.env["PEERLINK_TEST_BOOT"] = boot
        rig.crash()

    def team(self, rig):
        out = {}
        for name in ("web", "api", "done", "shut"):
            a = Agent(rig, name, rig.folder(name))
            a.register()
            out[name] = a
        rig.call("DELETE", f"/api/sessions/{out['done'].sid}?reason=prompt_input_exit")  # /exit: on purpose
        rig.call("DELETE", f"/api/sessions/{out['shut'].sid}?reason=other")  # a signal, as a shutdown sends
        return out

    def question(self, rig):
        return next((i for i in rig.user("GET", "/api/inbox")["items"] if i["id"].startswith("b")), None)

    def test_you_are_asked_once_and_yes_resumes_each_agent(self):
        rig = self.rig()
        team = self.team(rig)
        self.reboot(rig)
        q = self.question(rig)
        self.assertIsNotNone(q, "no question after the reboot")
        for name in ("web", "api", "shut"):
            self.assertIn(f"{name} in {d.tilde_path(team[name].cwd)} (session {team[name].sid})", q["text"])
        self.assertNotIn(team["done"].sid, q["text"])
        self.assertEqual(self.launched(), [], "nothing starts before you answer")
        rig.user("POST", "/api/inbox", {"kind": "approval", "id": q["id"], "action": "approve"})
        rig.wait(lambda: len(self.launched()) == 3, "three agents to start", timeout=15)
        got = sorted((x["dir"], tuple(x["args"])) for x in self.launched())
        self.assertEqual(got, sorted((team[n].cwd, ("--resume", team[n].sid)) for n in ("web", "api", "shut")))
        self.assertIsNone(self.question(rig))
        rig.crash()  # the same boot: a daemon restart doesn't ask again
        self.assertIsNone(self.question(rig))

    def test_an_agent_you_started_before_answering_is_not_resumed_again(self):
        """You open some terminals yourself, then say yes: those agents are running already, so a resume would make an
        agent-2, or run one conversation in two terminals."""
        rig = self.rig()
        team = self.team(rig)
        self.reboot(rig)
        q = self.question(rig)
        team["web"].register()  # its own conversation, resumed by hand
        fresh = Agent(rig, "api", team["api"].cwd)  # a new conversation in api's folder: the same agent
        fresh.register()
        rig.agents.append(fresh)
        rig.user("POST", "/api/inbox", {"kind": "approval", "id": q["id"], "action": "approve"})
        rig.wait(lambda: len(self.launched()) >= 1, "one agent to start", timeout=15)
        time.sleep(3)
        self.assertEqual([x["args"] for x in self.launched()], [["--resume", team["shut"].sid]])

    def test_only_you_answer_and_no_means_nothing_starts(self):
        rig = self.rig()
        self.team(rig)
        self.reboot(rig)
        q = self.question(rig)
        code, _ = rig.call("POST", "/api/inbox", {"kind": "approval", "id": q["id"], "action": "approve"})  # an agent, with the key
        self.assertEqual(code, 403)
        for setting in ("start_at_login", "resume_after_reboot"):
            self.assertEqual(rig.call("PUT", "/api/config", {setting: True if setting == "start_at_login" else False})[0], 403)
        rig.user("POST", "/api/inbox", {"kind": "approval", "id": q["id"], "action": "deny"})
        time.sleep(1)
        self.assertEqual(self.launched(), [])

    def test_a_daemon_restart_without_a_reboot_asks_nothing(self):
        rig = self.rig()
        self.team(rig)
        rig.crash()
        self.assertIsNone(self.question(rig))


class StartsAroundAReboot(unittest.TestCase):
    """A schedule that fires before the reboot's resume, and a start whose herdr terminal outlived the reboot."""

    def setUp(self):
        self.saved = dict(d.resume_ask)
        self.addCleanup(lambda: (d.resume_ask.clear(), d.resume_ask.update(self.saved)))

    def test_a_schedule_doesnt_start_the_agent_the_resume_brings_back(self):
        d.resume_ask.clear()
        d.resume_ask.update({"id": "b1", "status": "pending", "note": "", "agents": [{"name": "web", "cwd": HERE, "sid": "s"}]})
        with d.lock:
            self.assertTrue(d.reboot_will_resume("WEB", HERE))
            self.assertFalse(d.reboot_will_resume("other", HERE))
            d.resume_ask.update(status="approved")  # being carried out
            self.assertTrue(d.reboot_will_resume("web", HERE))
            d.resume_ask.update(note="resumed 1")  # done: a later run starts it as usual
            self.assertFalse(d.reboot_will_resume("web", HERE))
            d.resume_ask.update(status="denied", note="")
            self.assertFalse(d.reboot_will_resume("web", HERE))

    def hc_run(self, out, terminals):
        class R:
            returncode, stdout, stderr = 1, "", out
        with unittest.mock.patch.object(d.subprocess, "run", return_value=R()), \
                unittest.mock.patch.object(d, "hc_terminals", return_value=terminals), \
                unittest.mock.patch.object(d, "hc_app_space", return_value=""):
            sp = {"id": "c1", "dir": HERE, "name": "web"}
            return d.launch_hc("hc", "claude", sp), sp

    def test_a_terminal_already_holding_the_name_is_that_start_not_a_failure(self):
        taken = json.dumps({"error": {"kind": "name_taken", "message": "a live terminal is already named \"web-c1\""}})
        (how, err), sp = self.hc_run(taken, [{"address": "t1h", "name": "web-c1", "state": "live", "status": {"state": "idle"}}])
        self.assertEqual((how, err, sp["hc"]), ("still starting in the herdr app (hc attach t1h)", "", "t1h"))
        blocked = {"state": "blocked", "kind": "permission", "msg": "trust this folder"}
        (how, err), _ = self.hc_run(taken, [{"address": "t1h", "name": "web-c1", "state": "live", "status": blocked}])
        self.assertEqual(how, "")
        self.assertIn('waiting at "trust this folder": run hc attach t1h', err)
        (how, err), _ = self.hc_run("boom", [])
        self.assertEqual((how, err), ("", "boom"))

    def test_with_herdr_and_no_tmux_the_reason_is_herdrs(self):
        with unittest.mock.patch.dict(os.environ, {"PEERLINK_TEST_LAUNCH": ""}), \
                unittest.mock.patch.object(d, "find_claude", return_value="claude"), \
                unittest.mock.patch.object(d, "find_hc", return_value="hc"), \
                unittest.mock.patch.object(d, "launch_hc", return_value=("", "no room")), \
                unittest.mock.patch.object(d.shutil, "which", return_value=None), \
                unittest.mock.patch.object(d.os, "access", return_value=False), \
                unittest.mock.patch.object(d.sys, "platform", "win32"):
            self.assertEqual(d.launch({"id": "c1", "dir": HERE}), ("", "the herdr app couldn't start it: no room"))


if __name__ == "__main__":
    unittest.main()
