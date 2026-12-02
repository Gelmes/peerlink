"""Slash commands for a paired app's picker (slashcmds.py): built-ins, skills and commands, and the history.
Run: python3 -m unittest discover -s plugin/daemon -p test_slashcmds.py"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from rig import Rig  # noqa: E402
import test_clients  # noqa: E402


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


class CommandsTest(unittest.TestCase):
    app = test_clients.ClientTest.app

    def setUp(self):
        self.claude = tempfile.mkdtemp(prefix="peerlink-claude-")
        write(os.path.join(self.claude, "skills", "deploy", "SKILL.md"), "---\nname: deploy\ndescription: Ship it\n---\nbody")
        write(os.path.join(self.claude, "commands", "standup.md"), "---\ndescription: Write the standup\n---\n")
        plugin = os.path.join(self.claude, "plugins", "cache", "tools")
        write(os.path.join(plugin, "commands", "lint.md"), "---\ndescription: Lint\n---\n")
        write(os.path.join(self.claude, "plugins", "installed_plugins.json"), json.dumps({"plugins": {"tools@market": [{"installPath": plugin}]}}))
        self.rig = Rig(env={"CLAUDE_CONFIG_DIR": self.claude})
        self.rig.__enter__()
        self.addCleanup(self.rig.__exit__, None, None, None)
        self.repo = self.rig.folder("repo")
        write(os.path.join(self.repo, ".claude", "commands", "release.md"), "---\ndescription: Cut a release\n---\n")
        hist = [{"display": "/compact keep the plan", "project": "/elsewhere", "timestamp": 1},
                {"display": "/release 1.2", "project": self.repo, "timestamp": 2},
                {"display": "/can you look at this file please", "project": self.repo, "timestamp": 3},
                {"display": "/compact keep the plan", "project": "/elsewhere", "timestamp": 4}]
        write(os.path.join(self.claude, "history.jsonl"), "\n".join(json.dumps(h) for h in hist) + "\n")
        self.sid = "11111111-2222-3333-4444-555555555555"
        self.rig.call("POST", "/api/sessions", {"id": self.sid, "name": "builder", "cwd": self.repo, "plugin": "rig"})
        inv = self.rig.user("POST", "/api/clients/invites", {"scopes": ["read"]})
        self.token = self.app("POST", "/register", body={"name": "phone", "invite": inv["invite"], "scopes": ["read"]})[1]["token"]

    def test_available_and_recent_for_an_agents_folder(self):
        code, out = self.app("GET", f"/sessions/{self.sid}/commands", self.token)
        self.assertEqual(code, 200, out)
        names = {c["name"]: c for c in out["available"]}
        self.assertEqual(names["clear"]["source"], "built-in")
        self.assertEqual((names["deploy"]["desc"], names["deploy"]["source"]), ("Ship it", "personal"))
        self.assertEqual(names["standup"]["source"], "personal")
        self.assertEqual(names["release"]["source"], "repo")
        self.assertEqual(names["tools:lint"]["source"], "plugin tools")
        # This project's first, then newest; a sentence that only starts with "/" isn't a command.
        self.assertEqual(out["recent"], [{"text": "/release 1.2", "count": 1, "here": True},
                                         {"text": "/compact keep the plan", "count": 2, "here": False}])
        # Without an agent: no project commands; a stopped one is 409.
        code, out = self.app("GET", "/commands", self.token)
        self.assertEqual(code, 200, out)
        self.assertNotIn("release", {c["name"] for c in out["available"]})
        self.assertEqual(self.app("GET", "/commands?session=a999", self.token)[0], 409)


if __name__ == "__main__":
    unittest.main()
