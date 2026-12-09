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
        out = lead.send(to="dev", kind="task", text="[APP-445] Fix the login timeout\nSee also OPS-3208. UTF-8 and SHA-256 aren't tickets.", jira=["web-374"])
        self.assertEqual(self.task(out["task"])["jira"], ["WEB-374", "APP-445", "OPS-3208"])
        code, err = lead.send(ok=False, to="dev", kind="task", text="x", jira=["not a key"])
        self.assertEqual(code, 400, err)
        # The task tool's view links them.
        _, view = dev.call("GET", f"/api/tasks/{out['task']}?by={dev.sid}")
        self.assertIn({"key": "APP-445", "url": "https://acme.atlassian.net/browse/APP-445"}, view["task"]["jira"])

    def test_tickets_are_changed_with_update_task_or_a_note_and_listed_by_ticket(self):
        lead, dev = self.rig.agent("lead"), self.rig.agent("dev")
        tid = lead.send(to="dev", kind="task", text="Probe the hub")["task"]
        code, out = dev.call("POST", f"/api/tasks/{tid}", {"jira": ["APP-1"]})
        self.assertEqual((code, out["task"]["jira"]), (200, ["APP-1"]))
        self.assertEqual(out["task"]["status"], "open", "linking alone changes no status")
        code, _ = dev.call("POST", f"/api/tasks/{tid}/note", {"text": "on it", "jira_add": ["APP-2"]})
        self.assertEqual(code, 200)
        self.assertEqual(self.task(tid)["jira"], ["APP-1", "APP-2"])
        other = lead.send(to="dev", kind="task", text="[APP-2] Second part")["task"]
        dev.call("POST", f"/api/tasks/{other}", {"status": "done", "note": "ok"})
        self.assertEqual([t["id"] for t in self.rig.user("GET", "/api/tasks?jira=app-2")["tasks"]], [other, tid])
        tickets = {x["key"]: x for x in self.rig.user("GET", "/api/jira")["tickets"]}
        self.assertEqual((tickets["APP-2"]["open"], tickets["APP-2"]["closed"]), ([tid], [other]))
        dev.call("POST", f"/api/tasks/{tid}", {"status": "done", "note": "ok"})
        tickets = {x["key"]: x for x in self.rig.user("GET", "/api/jira")["tickets"]}
        self.assertTrue(tickets["APP-1"]["no_open_task"])
        # Someone off the task's tree can't relink it.
        stranger = self.rig.agent("stranger")
        self.assertEqual(stranger.call("POST", f"/api/tasks/{tid}", {"jira": []})[0], 403)

    def test_the_lead_is_reminded_to_post_when_a_linked_task_changes_and_whoever_asked_hears_it_once(self):
        lead = self.rig.agent("lead", space="bench")
        self.rig.user("POST", "/api/spaces/bench/lead", {"cwd": lead.cwd})
        mid = self.rig.agent("mid", space="bench")
        dev = self.rig.agent("dev", space="bench")
        tid = mid.send(to="dev", kind="task", text="[APP-445] Measure ch 72")["task"]
        dev.call("POST", f"/api/tasks/{tid}", {"status": "done", "note": "offset 1.2 kHz"})
        got = lead.expect("Task " + tid)
        self.assertIn("APP-445", got["text"])
        self.assertIn("post it to Jira", got["text"])
        # Whoever asked hears it closed, with the tickets on that one message.
        closed = mid.expect(f"Task {tid} ✅ done")
        self.assertIn("Jira: APP-445", closed["text"])
        # The lead asking: one message, not two.
        tid2 = lead.send(to="dev", kind="task", text="[APP-446] Measure ch 30")["task"]
        dev.call("POST", f"/api/tasks/{tid2}", {"status": "done", "note": "done"})
        lead.expect(f"Task {tid2} ✅ done")
        lead.poll()
        self.assertEqual(sum(1 for m in lead.seen if tid2 in m["text"]), 1)

    def test_no_reminder_when_it_is_off(self):
        self.rig.user("PUT", "/api/config", {"jira_notify": "off"})
        lead = self.rig.agent("lead", space="bench")
        self.rig.user("POST", "/api/spaces/bench/lead", {"cwd": lead.cwd})
        mid, dev = self.rig.agent("mid", space="bench"), self.rig.agent("dev", space="bench")
        tid = mid.send(to="dev", kind="task", text="[APP-445] Measure")["task"]
        dev.call("POST", f"/api/tasks/{tid}", {"status": "done", "note": "ok"})
        closed = mid.expect(f"Task {tid} ✅ done")
        self.assertNotIn("Jira:", closed["text"])
        lead.poll()
        self.assertFalse(any(tid in m["text"] for m in lead.seen))

    def test_the_inbox_lists_fyis_until_you_dismiss_them(self):
        a = self.rig.agent("builder")
        fyi = a.send(to="user", text="Build finished.")["id"]
        ask = a.send(to="user", text="Ship it?", expects_reply=True)["id"]
        inbox = self.rig.user("GET", "/api/snapshot")["inbox"]
        self.assertEqual([m["id"] for m in inbox["fyi"]], [fyi])
        self.assertNotIn(ask, [m["id"] for m in inbox["fyi"]])
        # An agent can't mark your messages read.
        self.assertEqual(self.rig.call("POST", "/api/feed/read", {"ids": [fyi]})[0], 403)
        self.assertEqual(self.rig.user("POST", "/api/feed/read", {"ids": [fyi]})["read"], [fyi])
        # Read (an app showed it) isn't dismissed: it stays in the Inbox until you dismiss it.
        [left] = self.rig.user("GET", "/api/snapshot")["inbox"]["fyi"]
        self.assertEqual((left["id"], left["read"]), (fyi, True))
        self.assertEqual(self.rig.call("POST", "/api/feed/dismiss", {"ids": [fyi]})[0], 403)
        # Dismiss takes FYIs only: a question is answered or dismissed in its own card.
        self.assertEqual(self.rig.user("POST", "/api/feed/dismiss", {"ids": [fyi, ask]})["dismissed"], [fyi])
        self.assertEqual(self.rig.user("GET", "/api/snapshot")["inbox"]["fyi"], [])
        feed = {m["id"]: m for m in self.rig.user("GET", "/api/feed")["messages"]}
        self.assertEqual((feed[fyi]["state"], feed[ask]["state"]), ("dismissed", "open"))


    def test_a_commit_hash_is_found_in_the_repositories_agents_work_in(self):
        import subprocess
        repo = self.rig.folder("app")
        g = lambda *a: subprocess.run(["git", "-C", repo, *a], capture_output=True, text=True, check=True).stdout.strip()
        g("init", "-q")
        g("-c", "user.name=alex", "-c", "user.email=alex@example.com", "commit", "-q", "--allow-empty", "-m", "Fix the login timeout")
        g("remote", "add", "origin", "https://alex:secret@github.com/acme/app.git")
        sha = g("rev-parse", "HEAD")
        self.rig.agent("dev", folder=repo)
        self.rig.agent("ops")  # a folder that isn't a repository is skipped
        out = self.rig.user("GET", f"/api/commits/{sha[:7]}")
        self.assertEqual(len(out["found"]), 1, out)
        c = out["found"][0]
        self.assertEqual((c["hash"], c["subject"], c["author"], c["repo"]), (sha, "Fix the login timeout", "alex", "app"))
        self.assertEqual(c["url"], f"https://github.com/acme/app/commit/{sha}", "no user or token in the link")
        self.assertEqual(self.rig.user("GET", "/api/commits/0000000abc")["found"], [])
        code, _ = self.rig.call("GET", "/api/commits/not-a-hash", user=True)
        self.assertEqual(code, 400)
        dev = self.rig.agents[0]
        code, _ = dev.call("GET", "/api/commits/" + sha)
        self.assertEqual(code, 403, "only the web UI looks commits up")


if __name__ == "__main__":
    unittest.main()
