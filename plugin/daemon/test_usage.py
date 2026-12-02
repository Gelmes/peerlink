"""Token usage for a paired app (usage.py): hourly buckets from transcripts, read on from where the last scan stopped.
Run: python3 -m unittest discover -s plugin/daemon -p test_usage.py"""
import json
import os
import sys
import tempfile
import time
import unittest
import unittest.mock
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from rig import Rig  # noqa: E402
import test_clients  # noqa: E402
import usage  # noqa: E402


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def line(ts, mid, model="claude-opus-5-5", cwd="/x/shop", inp=10, out=20, cw=30, cr=40):
    return json.dumps({"type": "assistant", "timestamp": iso(ts), "cwd": cwd,
                       "message": {"id": mid, "model": model, "usage": {"input_tokens": inp, "output_tokens": out,
                                                                         "cache_creation_input_tokens": cw,
                                                                         "cache_read_input_tokens": cr}}}) + "\n"


class UsageTest(unittest.TestCase):
    def setUp(self):
        self.claude = tempfile.mkdtemp(prefix="peerlink-usage-claude-")
        self.cache = os.path.join(tempfile.mkdtemp(prefix="peerlink-usage-home-"), "usage-cache.json")
        env = unittest.mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": self.claude})
        env.start()
        self.addCleanup(env.stop)
        usage._state.update(path="", cache=None, last_scan=0.0)
        self.file = os.path.join(self.claude, "projects", "C--x-shop", "a.jsonl")
        os.makedirs(os.path.dirname(self.file))
        self.now = time.time()

    def append(self, text):
        with open(self.file, "a", encoding="utf-8", newline="") as f:
            f.write(text)

    def fresh(self):
        usage._state["last_scan"] = 0.0
        return usage.summary(self.cache)

    def test_a_reply_counts_once_and_cache_reads_stay_apart(self):
        t = self.now - 60
        # One reply over three lines repeating its id, a user line, a synthetic one, and a line with no tokens.
        self.append(line(t, "a") + line(t, "a") + line(t, "a")
                    + json.dumps({"type": "user", "timestamp": iso(t), "message": {"usage": {"input_tokens": 5}}}) + "\n"
                    + line(t, "s", model="<synthetic>") + line(t, "z", inp=0, out=0, cw=0, cr=0)
                    + line(t, "b", model="claude-sonnet-5-5", cwd="C:\\Users\\x\\blog", inp=1, out=2, cw=3, cr=4))
        out = usage.summary(self.cache)
        h = out["last5h"]
        # a + b + the synthetic one in the totals; the synthetic one in no model or folder row.
        self.assertEqual((h["in"], h["out"], h["cw"], h["cr"]), (21, 42, 63, 84))
        self.assertEqual(h["total"], 21 + 42 + 63)
        self.assertEqual([(m["name"], m["total"]) for m in h["models"]], [("opus-5-5", 60), ("sonnet-5-5", 6)])
        self.assertEqual([p["name"] for p in h["projects"]], ["shop", "blog"])
        self.assertEqual(len(out["days"]), 7)
        self.assertEqual(out["days"][-1]["total"], out["today"]["total"])
        self.assertIsInstance(out["now"], int)

    def test_it_reads_on_from_where_it_stopped_and_keeps_that_across_a_restart(self):
        t = self.now - 60
        self.append(line(t, "a") + line(t, "b")[:25])  # the second reply only half written
        self.assertEqual(usage.summary(self.cache)["last5h"]["in"], 10)
        self.append(line(t, "b")[25:])
        self.assertEqual(self.fresh()["last5h"]["in"], 20)
        # A daemon restart keeps the offsets: the same bytes aren't counted again.
        usage._state.update(path="", cache=None, last_scan=0.0)
        self.assertEqual(usage.summary(self.cache)["last5h"]["in"], 20)
        self.append(line(t, "c"))
        self.assertEqual(self.fresh()["last5h"]["in"], 30)
        # A file that shrank was rewritten: it's read again from the start.
        with open(self.file, "w", encoding="utf-8") as f:
            f.write(line(t, "d"))
        self.assertEqual(self.fresh()["last5h"]["in"], 40)

    def test_old_lines_fall_out_and_a_recent_scan_is_reused(self):
        self.append(line(self.now - 40 * 86400, "old") + line(self.now - 8 * 3600, "earlier") + line(self.now - 60, "new"))
        out = usage.summary(self.cache)
        self.assertEqual(out["last5h"]["in"], 10)  # 8 h ago is outside the last 5 hours
        self.assertEqual(out["week"]["in"], 20)  # 40 days ago isn't kept at all
        self.append(line(self.now - 30, "later"))
        self.assertEqual(usage.summary(self.cache)["last5h"]["in"], 10)  # scanned under 30 s ago: not again yet
        self.assertEqual(self.fresh()["last5h"]["in"], 20)


class UsageRouteTest(unittest.TestCase):
    app = test_clients.ClientTest.app

    def test_a_read_app_sees_usage(self):
        claude = tempfile.mkdtemp(prefix="peerlink-claude-")
        f = os.path.join(claude, "projects", "p", "a.jsonl")
        os.makedirs(os.path.dirname(f))
        with open(f, "w", encoding="utf-8") as fh:
            fh.write(line(time.time() - 60, "a"))
        rig = Rig(env={"CLAUDE_CONFIG_DIR": claude})
        rig.__enter__()
        self.addCleanup(rig.__exit__, None, None, None)
        self.rig = rig
        inv = rig.user("POST", "/api/clients/invites", {"scopes": ["read"]})
        token = self.app("POST", "/register", body={"name": "phone", "invite": inv["invite"], "scopes": ["read"]})[1]["token"]
        code, out = self.app("GET", "/usage", token)
        self.assertEqual(code, 200, out)
        self.assertEqual((out["last5h"]["total"], out["limit"]), (60, None))
        self.assertEqual(self.app("GET", "/usage", "not-a-token")[0], 401)


if __name__ == "__main__":
    unittest.main()
