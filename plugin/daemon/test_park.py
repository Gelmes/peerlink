"""Auto-park (park_idle_days): a standing agent idle that long is ended and kept as parked; a message that would wake
it resumes its own conversation (resume_parked). A test's day is a few seconds (PEERLINK_TEST_PARK_DAY_S).
Run: python3 -m unittest discover -s plugin/daemon -p test_park.py"""
import json
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from rig import Agent, Rig  # noqa: E402


class ParkTest(unittest.TestCase):
    def setUp(self):
        self.rig = Rig(env={"PEERLINK_TEST_PARK_DAY_S": "2"})
        self.rig.__enter__()
        self.addCleanup(self.rig.__exit__, None, None, None)

    def launched(self):
        path = os.path.join(self.rig.home, "launched.jsonl")
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return [json.loads(x) for x in f if x.strip()]

    def heartbeat(self, agent):
        return self.rig.call("POST", f"/api/sessions/{agent.sid}/heartbeat", {"busy": False, "ack": []})[1]

    def park(self, agent, timeout=40):
        """Keep the agent polling, idle, until the daemon ends it; then it exits, as Claude Code does."""
        self.rig.wait(lambda: self.heartbeat(agent).get("terminate"), f"{agent.name} to be parked", timeout)
        agent.quit()

    def test_an_idle_agent_is_parked_and_a_question_to_it_resumes_its_conversation(self):
        self.rig.user("POST", "/api/config", {"auto_park": True, "park_idle_days": 1})
        sleepy = self.rig.agent("sleepy")
        self.park(sleepy)
        other = self.rig.agent("other")
        out = other.send(to="sleepy", text="Are you there?", expects_reply=True)
        self.assertIn("resumed", out.get("note", ""), out)
        resumed = self.rig.wait(lambda: [x for x in self.launched() if "--resume" in x["args"]], "the parked agent to be resumed", 10)
        self.assertEqual((resumed[0]["dir"], resumed[0]["args"]), (sleepy.cwd, ["--resume", sleepy.sid]))
        # Its conversation comes back (the same session id) and finds the question waiting.
        back = Agent(self.rig, "sleepy", sleepy.cwd)
        back.sid = sleepy.sid
        back.register()
        self.rig.agents.append(back)
        back.expect("Are you there?")
        self.assertFalse(self.heartbeat(back).get("terminate"))  # resumed, not ended again

    def test_an_fyi_waits_without_resuming_and_off_means_never_resumed(self):
        self.rig.user("POST", "/api/config", {"auto_park": True, "park_idle_days": 1})
        sleepy = self.rig.agent("sleepy")
        self.park(sleepy)
        other = self.rig.agent("other")
        other.send(to="sleepy", text="Just so you know.")  # an FYI doesn't wake an idle agent, so it resumes nothing
        self.rig.user("POST", "/api/config", {"resume_parked": False})
        out = other.send(to="sleepy", text="A question?", expects_reply=True)
        self.assertNotIn("resumed", out.get("note", ""), out)
        time.sleep(1)
        self.assertEqual(self.launched(), [])

    def test_off_by_default_and_only_you_turn_it_on(self):
        self.assertEqual(self.rig.call("POST", "/api/config", {"auto_park": True})[0], 403)  # an agent's key
        self.assertEqual(self.rig.call("POST", "/api/config", {"park_idle_days": 1})[0], 403)
        self.rig.user("POST", "/api/config", {"park_idle_days": 1})  # days alone, with the toggle off, park nothing
        sleepy = self.rig.agent("sleepy")
        end = time.time() + 14
        while time.time() < end:
            self.assertFalse(self.heartbeat(sleepy).get("terminate"))
            time.sleep(1)


    def stays(self, agent, seconds):
        end = time.time() + seconds
        while time.time() < end:
            self.assertFalse(self.heartbeat(agent).get("terminate"), f"{agent.name} was ended right after it came back")
            time.sleep(0.2)

    def test_an_agent_you_resume_by_hand_is_not_parked_again_at_once(self):
        self.rig.user("POST", "/api/config", {"auto_park": True, "park_idle_days": 1})
        sleepy = self.rig.agent("sleepy")
        self.park(sleepy)
        # You resume it yourself (claude --resume), with no message for it: a day must pass again before it's parked.
        back = Agent(self.rig, "sleepy", sleepy.cwd)
        back.sid = sleepy.sid
        back.register()
        self.rig.agents.append(back)
        self.stays(back, 12)  # the daemon sweeps every 10s

    def test_a_new_process_for_an_agent_that_was_closed_starts_its_idle_clock_over(self):
        self.rig.user("POST", "/api/config", {"auto_park": True, "park_idle_days": 1})
        cwd = self.rig.folder("closer")
        a = Agent(self.rig, "closer", cwd)
        self.assertEqual(self.rig.call("POST", "/api/sessions", {"id": a.sid, "name": "closer", "cwd": cwd, "plugin": "rig", "pid": 100})[0], 200)
        self.rig.agents.append(a)
        self.rig.call("POST", f"/api/sessions/{a.sid}/heartbeat", {"busy": True})  # a turn: its idle clock is set
        self.heartbeat(a)
        a.quit()  # you closed it before it was parked
        time.sleep(2.5)  # more than a (test) day passes
        self.assertEqual(self.rig.call("POST", "/api/sessions", {"id": a.sid, "name": "closer", "had_name": "closer", "cwd": cwd, "plugin": "rig", "pid": 200})[0], 200)
        self.stays(a, 12)


if __name__ == "__main__":
    unittest.main()
