"""Reload now: the web UI has the daemon type /reload-plugins into the terminals of agents on an older plugin.
Run: python3 -m unittest discover -s plugin/daemon -k reload"""
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.environ.setdefault("PEERLINK_HOME", tempfile.mkdtemp(prefix="peerlink-reload-test-"))

import peerlinkd as d  # noqa: E402
from rig import Rig  # noqa: E402


class ReloadAgents(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        d.load_config(save=False)

    def setUp(self):
        self.typed = []
        kept = d.type_into_terminal
        self.addCleanup(setattr, d, "type_into_terminal", kept)
        d.type_into_terminal = lambda term, text: (self.typed.append((term, text)), ("", "" if term else "no terminal"))[1]
        saved = dict(d.sessions)
        self.addCleanup(lambda: (d.sessions.clear(), d.sessions.update(saved)))
        d.sessions.clear()

    def add(self, sid, name, plugin, **kw):
        d.sessions[sid] = {"id": sid, "name": name, "agent": "a-" + sid, "plugin": plugin, "last_seen": d.time.time(), **kw}

    def test_types_only_into_idle_agents_on_an_older_plugin(self):
        self.add("s1", "old-idle", "0.0.1", terminal="hc:t1@1")
        self.add("s2", "old-busy", "0.0.1", terminal="hc:t2@2", busy=True)
        self.add("s3", "current", d.VERSION, terminal="hc:t3@3")
        self.add("s4", "no-terminal", "0.0.1")
        out = d.reload_agents()
        self.assertEqual(out["sent"], ["old-idle"])
        self.assertEqual(sorted(self.typed), [("", "/reload-plugins"), ("hc:t1@1", "/reload-plugins")])  # never the busy one
        self.assertEqual({s["name"] for s in out["skipped"]}, {"old-busy", "no-terminal"})

    def test_only_the_agents_named(self):
        self.add("s1", "one", "0.0.1", terminal="hc:t1@1")
        self.add("s2", "two", "0.0.1", terminal="hc:t2@2")
        self.assertEqual(d.reload_agents(["a-s2"])["sent"], ["two"])


class Route(unittest.TestCase):
    def test_only_the_browser_starts_it(self):
        with Rig() as rig:
            rig.agent("builder")
            self.assertEqual(rig.call("POST", "/api/agents/reload", {})[0], 403)
            out = rig.user("POST", "/api/agents/reload", {})
            # The rig's agent runs plugin "rig", older than the daemon, in no terminal peerlink can type into.
            self.assertEqual(out["sent"], [])
            self.assertEqual([s["name"] for s in out["skipped"]], ["builder"])


if __name__ == "__main__":
    unittest.main()
