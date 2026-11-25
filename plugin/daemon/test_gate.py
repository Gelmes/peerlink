"""A schedule's gate: a command run (no model) before each run. Exit 0 sends the prompt, any other code skips the
slot, and a gate that can't run or times out sends it anyway. In-process, like test_chat.
Run: python3 -m unittest discover -s plugin/daemon"""
import os
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.environ["PEERLINK_HOME"] = tempfile.mkdtemp(prefix="peerlink-gate-test-")

import peerlinkd  # noqa: E402

PY = f'"{sys.executable}" -I -c'


class GateTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp(prefix="peerlink-gate-folder-")
        if not peerlinkd.config:
            peerlinkd.load_config()
        peerlinkd.inboxes.clear()  # ids start at c1 again in each test

    def schedule(self, gate, by=None):
        code, out = peerlinkd.create_schedule({"folder": self.folder, "prompt": "Check the intake.", "cron": "*/30 * * * *",
                                               "start": False, "gate": gate}, by)
        self.assertEqual(code, 200, out)
        c = peerlinkd.schedules[out["schedule"]["id"]]
        self.addCleanup(lambda: peerlinkd.schedules.pop(c["id"], None))
        return c

    def sent(self, c):
        return [m for q in peerlinkd.inboxes.values() for m in q if m.get("from_name") == f"schedule {c['id']}"]

    def due(self, c):
        """Make c due now and run its gate as the scheduler would, waiting for it."""
        with peerlinkd.lock:
            c["next_run"] = time.time() - 1
            due_at = c["next_run"]
            peerlinkd.gating.add(c["id"])
        peerlinkd.gate_then_fire(c["id"], due_at)

    def test_exit_0_sends_the_prompt_and_any_other_exit_skips_the_slot(self):
        c = self.schedule(f'{PY} "print(\'WAKE: 3 new emails\')"')
        self.due(c)
        self.assertEqual(len(self.sent(c)), 1)
        self.assertEqual((c["gate_last"]["result"], c["gate_last"]["code"], c["gate_last"]["line"]), ("wake", 0, "WAKE: 3 new emails"))
        c["gate"] = f'{PY} "import sys; print(\'SKIP: nothing new\'); sys.exit(1)"'
        before = c["next_run"]
        self.due(c)
        self.assertEqual(len(self.sent(c)), 1, "a skipped slot sends nothing")
        self.assertEqual((c["gate_last"]["result"], c["gate_last"]["line"], c["gate_skips"]), ("skip", "SKIP: nothing new", 1))
        self.assertGreater(c["next_run"], time.time(), "the next slot is set")
        self.assertIn("skipped", c["note"])
        self.assertEqual(c["status"], "active")
        self.assertIsNotNone(before)

    def test_a_gate_that_cannot_run_or_times_out_sends_the_prompt_anyway(self):
        c = self.schedule("this-command-does-not-exist-anywhere --flag")
        self.due(c)
        # cmd or sh says it isn't found and exits non-zero: that's a skip, not an error. A gate that can't even
        # start (an OSError) or runs too long is the one sent anyway.
        old = peerlinkd.GATE_TIMEOUT_S
        peerlinkd.GATE_TIMEOUT_S = 1
        self.addCleanup(setattr, peerlinkd, "GATE_TIMEOUT_S", old)
        c["gate"] = f'{PY} "import time; time.sleep(5)"'
        n = len(self.sent(c))
        self.due(c)
        self.assertEqual(len(self.sent(c)), n + 1)
        self.assertEqual(c["gate_last"]["result"], "error")
        self.assertIn("timed out", c["gate_last"]["line"])
        self.assertIn("sent anyway", c["note"])

    def test_an_agents_gate_waits_for_your_approval_even_with_auto_approve(self):
        by = {"id": "agent-1", "name": "mailman", "cwd": self.folder, "last_seen": time.time()}
        peerlinkd.sessions[by["id"]] = by
        self.addCleanup(peerlinkd.sessions.pop, by["id"], None)
        peerlinkd.config["auto_approve_all"] = True
        self.addCleanup(peerlinkd.config.__setitem__, "auto_approve_all", False)
        c = self.schedule(f'{PY} "pass"', by)
        self.assertEqual(c["status"], "pending")
        item = next(i for i in peerlinkd.inbox_items() if i["id"] == c["id"])
        self.assertIn("Gate:", item["text"])
        # Without a gate, auto-approve still lets it through.
        plain = self.schedule("", by)
        self.assertEqual(plain["status"], "active")

    def test_a_new_gate_on_a_running_schedule_waits_and_a_denial_keeps_it_as_it_was(self):
        by = {"id": "agent-2", "name": "mailman", "cwd": self.folder, "last_seen": time.time()}
        peerlinkd.sessions[by["id"]] = by
        self.addCleanup(peerlinkd.sessions.pop, by["id"], None)
        c = self.schedule("")
        self.assertEqual(c["status"], "active")
        code, out = peerlinkd.set_gate(c["id"], f'{PY} "pass"', by)
        self.assertEqual((code, out["schedule"]["status"]), (200, "pending"))
        peerlinkd.decide_schedule(c["id"], False, "test")
        self.assertEqual((c["status"], c["gate"]), ("active", ""))
        peerlinkd.set_gate(c["id"], f'{PY} "pass"', by)
        peerlinkd.decide_schedule(c["id"], True, "test")
        self.assertEqual((c["status"], c["gate"]), ("active", f'{PY} "pass"'))
        # Clearing it takes effect at once.
        code, out = peerlinkd.set_gate(c["id"], "", by)
        self.assertEqual((out["schedule"]["status"], out["schedule"]["gate"]), ("active", ""))
        # Someone else's schedule isn't theirs to gate.
        other = {"id": "agent-3", "name": "x", "cwd": tempfile.mkdtemp()}
        self.assertEqual(peerlinkd.set_gate(c["id"], "echo", other)[0], 403)
        self.assertEqual(peerlinkd.set_gate(c["id"], "a\nb", by)[0], 400)


if __name__ == "__main__":
    unittest.main()
