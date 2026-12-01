"""Your answer to a question about a task reaches the agent that asked for the task, not only its owner and those
under it: an agent asks its lead for an approval, the lead asks you on that task, and the asker hears your answer."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from rig import Rig  # noqa: E402


class DecisionReachesTheRequester(unittest.TestCase):
    def test_the_agent_that_asked_for_the_task_hears_your_answer(self):
        with Rig() as rig:
            dev, lead = rig.agent("dev"), rig.agent("boss")
            tid = dev.send(to="boss", kind="task", text="Approval request: deploy 1.2.3?")["task"]
            lead.poll()
            mid = lead.send(to="user", text="Deploy 1.2.3?", expects_reply=True, options=["Deploy", "Hold"], task=tid)["id"]
            rig.user("POST", "/api/inbox", {"kind": "question", "id": mid, "action": "reply", "text": "Deploy"})
            got = rig.wait(lambda: [m for m in dev.poll() if "Decision from" in m.get("text", "")], "the decision at the requester")
            self.assertIn("Deploy", got[0]["text"])
            # Told once, not again by the fan-out or the reply.
            self.assertFalse([m for m in dev.poll() if "Decision from" in m.get("text", "")])


if __name__ == "__main__":
    unittest.main()
