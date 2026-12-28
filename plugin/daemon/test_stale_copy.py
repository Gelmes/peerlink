"""A plugin copy left behind by a reload keeps an agent's earlier id alive. Run: python3 -m unittest discover -s plugin/daemon"""
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.environ.setdefault("PEERLINK_HOME", tempfile.mkdtemp(prefix="peerlink-stale-test-"))

import peerlinkd  # noqa: E402


class StaleCopyTest(unittest.TestCase):
    """poster's conversation ran as `old`, and carries on as `new` in the same process (pid 4242); an older daemon
    left both listed, so the old copy's heartbeats kept `old` alive as poster-2, taking poster's notices."""

    def setUp(self):
        peerlinkd.load_config()
        now = peerlinkd.time.time()
        for sid, name in (("old", "poster-2"), ("new", "poster")):
            peerlinkd.sessions[sid] = {"id": sid, "name": name, "cwd": "/x/ig", "pid": 4242, "last_seen": now}
        peerlinkd.succeeded_by["old"] = "new"
        peerlinkd.inboxes.clear()

    def tearDown(self):
        for sid in ("old", "new", "other"):
            peerlinkd.sessions.pop(sid, None)
        peerlinkd.succeeded_by.pop("old", None)
        peerlinkd.inboxes.clear()

    def test_the_old_id_is_refused_from_the_process_that_carries_it_on_and_dropped(self):
        newer = peerlinkd.stale_copy("old", 4242, "/x/ig")
        self.assertEqual(newer["id"], "new")
        out = peerlinkd.stale_copy_refused("old", newer, {"pid": 4242})
        self.assertNotIn("old", peerlinkd.sessions)
        self.assertEqual(out["duplicate"]["name"], "poster")

    def test_the_old_id_from_another_process_or_folder_is_not_a_stale_copy(self):
        self.assertIsNone(peerlinkd.stale_copy("old", 5151, "/x/ig"))
        self.assertIsNone(peerlinkd.stale_copy("old", 4242, "/x/other"))
        self.assertIsNone(peerlinkd.stale_copy("old", None, "/x/ig"))
        self.assertIsNone(peerlinkd.stale_copy("new", 4242, "/x/ig"), "the id that carries it on is no copy")

    def test_a_successor_that_ended_hands_over_to_the_one_after_it(self):
        peerlinkd.sessions["new"]["last_seen"] = 0
        peerlinkd.succeeded_by["new"] = "other"
        peerlinkd.sessions["other"] = {"id": "other", "name": "poster", "cwd": "/x/ig", "pid": 4242, "last_seen": peerlinkd.time.time()}
        try:
            self.assertEqual(peerlinkd.stale_copy("old", 4242, "/x/ig")["id"], "other")
        finally:
            peerlinkd.succeeded_by.pop("new", None)

    def test_a_schedule_tells_the_agent_that_made_it_even_beside_another_in_its_folder(self):
        peerlinkd.sessions.pop("old")
        peerlinkd.sessions["other"] = {"id": "other", "name": "helper", "cwd": "/x/ig", "pid": 5151,
                                       "last_seen": peerlinkd.time.time() + 1}
        peerlinkd.schedule_told({"requester": {"id": "old", "name": "poster-2", "cwd": "/x/ig"}}, "c22 approved")
        self.assertEqual([m["text"] for m in peerlinkd.inboxes.get("new", [])], ["c22 approved"])
        self.assertNotIn("other", peerlinkd.inboxes)


if __name__ == "__main__":
    unittest.main()
