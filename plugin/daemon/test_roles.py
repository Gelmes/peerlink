"""A role is an agent's brief: it's kept whole up to ROLE_MAX, and one past it is refused, never cut silently.
Run: python3 -m unittest discover -s plugin/daemon"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from rig import Rig  # noqa: E402


class RoleTest(unittest.TestCase):
    def setUp(self):
        self.rig = Rig()
        self.rig.__enter__()
        self.addCleanup(self.rig.__exit__, None, None, None)

    def test_a_long_role_from_the_web_ui_is_kept_whole(self):
        a = self.rig.agent("mailman")
        role = ("Draft emails for review. " * 100).strip()  # about 2,500 characters
        self.rig.user("POST", f"/api/sessions/{a.sid}/config", {"role": role})
        a.poll()
        self.assertEqual(a.config.get("role"), role)

    def test_a_role_past_the_limit_is_refused_saying_so(self):
        a = self.rig.agent("mailman")
        code, out = self.rig.call("POST", f"/api/sessions/{a.sid}/config", {"role": "x" * 4001}, user=True)
        self.assertEqual(code, 400, out)
        self.assertIn("4000 limit", out["error"])
        lead = self.rig.agent("lead")
        code, out = self.rig.call("POST", f"/api/sessions/{lead.sid}/role", {"agent": "lead", "role": "y" * 4001})
        self.assertEqual(code, 400, out)


if __name__ == "__main__":
    unittest.main()
