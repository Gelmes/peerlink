"""Tasks linked to Jira tickets, and the Inbox's FYI list. peerlink never calls Jira: it keeps the keys, links them,
groups tasks by them and reminds the lead when a linked task changes. Each test runs the real daemon (rig.py).
Run: python3 -m unittest discover -s plugin/daemon"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from rig import Rig  # noqa: E402


class JiraTest(unittest.TestCase):
    def setUp(self):
        self.rig = Rig(config={"jira_base_url": "https://acme.atlassian.net"})
        self.rig.__enter__()
        self.addCleanup(self.rig.__exit__, None, None, None)

    def task(self, tid):
        return next(t for t in self.rig.user("GET", "/api/tasks")["tasks"] if t["id"] == tid)

    def test_a_task_gets_its_tickets_from_jira_and_from_keys_in_its_title(self):
        lead, dev = self.rig.agent("lead"), self.rig.agent("dev")
        out = lead.send(to="dev", kind="task", text="[ABC-445] Fix the carrier offset\nSee also XYZ-3208. UTF-8 and SHA-256 aren't tickets.", jira=["smar-374"])
        self.assertEqual(self.task(out["task"])["jira"], ["SMAR-374", "ABC-445", "XYZ-3208"])
        code, err = lead.send(ok=False, to="dev", kind="task", text="x", jira=["not a key"])
        self.assertEqual(code, 400, err)
        # The task tool's view links them.
        _, view = dev.call("GET", f"/api/tasks/{out['task']}?by={dev.sid}")
        self.assertIn({"key": "ABC-445", "url": "https://acme.atlassian.net/browse/ABC-445"}, view["task"]["jira"])

    def test_tickets_are_changed_with_update_task_or_a_note_and_listed_by_ticket(self):
        lead, dev = self.rig.agent("lead"), self.rig.agent("dev")
        tid = lead.send(to="dev", kind="task", text="Probe the hub")["task"]
        code, out = dev.call("POST", f"/api/tasks/{tid}", {"jira": ["ABC-1"]})
        self.assertEqual((code, out["task"]["jira"]), (200, ["ABC-1"]))
        self.assertEqual(out["task"]["status"], "open", "linking alone changes no status")
        code, _ = dev.call("POST", f"/api/tasks/{tid}/note", {"text": "on it", "jira_add": ["ABC-2"]})
        self.assertEqual(code, 200)
        self.assertEqual(self.task(tid)["jira"], ["ABC-1", "ABC-2"])
        other = lead.send(to="dev", kind="task", text="[ABC-2] Second part")["task"]
        dev.call("POST", f"/api/tasks/{other}", {"status": "done", "note": "ok"})
        self.assertEqual([t["id"] for t in self.rig.user("GET", "/api/tasks?jira=ch-2")["tasks"]], [other, tid])
        tickets = {x["key"]: x for x in self.rig.user("GET", "/api/jira")["tickets"]}
        self.assertEqual((tickets["ABC-2"]["open"], tickets["ABC-2"]["closed"]), ([tid], [other]))
        dev.call("POST", f"/api/tasks/{tid}", {"status": "done", "note": "ok"})
        tickets = {x["key"]: x for x in self.rig.user("GET", "/api/jira")["tickets"]}
        self.assertTrue(tickets["ABC-1"]["no_open_task"])
        # Someone off the task's tree can't relink it.
        stranger = self.rig.agent("stranger")
        self.assertEqual(stranger.call("POST", f"/api/tasks/{tid}", {"jira": []})[0], 403)

    def test_the_lead_is_reminded_to_post_when_a_linked_task_changes_and_whoever_asked_hears_it_once(self):
        lead = self.rig.agent("lead", space="bench")
        self.rig.user("POST", "/api/spaces/bench/lead", {"cwd": lead.cwd})
        mid = self.rig.agent("mid", space="bench")
        dev = self.rig.agent("dev", space="bench")
        tid = mid.send(to="dev", kind="task", text="[ABC-445] Measure ch 72")["task"]
        dev.call("POST", f"/api/tasks/{tid}", {"status": "done", "note": "offset 1.2 kHz"})
        got = lead.expect("Task " + tid)
        self.assertIn("ABC-445", got["text"])
        self.assertIn("post it to Jira", got["text"])
        # Whoever asked hears it closed, with the tickets on that one message.
        closed = mid.expect(f"Task {tid} ✅ done")
        self.assertIn("Jira: ABC-445", closed["text"])
        # The lead asking: one message, not two.
        tid2 = lead.send(to="dev", kind="task", text="[ABC-446] Measure ch 30")["task"]
        dev.call("POST", f"/api/tasks/{tid2}", {"status": "done", "note": "done"})
        lead.expect(f"Task {tid2} ✅ done")
        lead.poll()
        self.assertEqual(sum(1 for m in lead.seen if tid2 in m["text"]), 1)

    def test_no_reminder_when_it_is_off(self):
        self.rig.user("PUT", "/api/config", {"jira_notify": "off"})
        lead = self.rig.agent("lead", space="bench")
        self.rig.user("POST", "/api/spaces/bench/lead", {"cwd": lead.cwd})
        mid, dev = self.rig.agent("mid", space="bench"), self.rig.agent("dev", space="bench")
        tid = mid.send(to="dev", kind="task", text="[ABC-445] Measure")["task"]
        dev.call("POST", f"/api/tasks/{tid}", {"status": "done", "note": "ok"})
        closed = mid.expect(f"Task {tid} ✅ done")
        self.assertNotIn("Jira:", closed["text"])
        lead.poll()
        self.assertFalse(any(tid in m["text"] for m in lead.seen))

    def test_the_inbox_lists_fyis_until_you_mark_them_read(self):
        a = self.rig.agent("builder")
        fyi = a.send(to="user", text="Build finished.")["id"]
        ask = a.send(to="user", text="Ship it?", expects_reply=True)["id"]
        inbox = self.rig.user("GET", "/api/snapshot")["inbox"]
        self.assertEqual([m["id"] for m in inbox["fyi"]], [fyi])
        self.assertNotIn(ask, [m["id"] for m in inbox["fyi"]])
        # An agent can't mark your messages read.
        self.assertEqual(self.rig.call("POST", "/api/feed/read", {"ids": [fyi]})[0], 403)
        self.assertEqual(self.rig.user("POST", "/api/feed/read", {"ids": [fyi]})["read"], [fyi])
        self.assertEqual(self.rig.user("GET", "/api/snapshot")["inbox"]["fyi"], [])
        feed = {m["id"]: m for m in self.rig.user("GET", "/api/feed")["messages"]}
        self.assertEqual((feed[fyi]["state"], feed[ask]["state"]), ("read", "open"))


if __name__ == "__main__":
    unittest.main()
