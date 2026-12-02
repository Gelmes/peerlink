"""An agent's repo for a paired app's diff view (gitdiff.py): a real throwaway repo, read through the client API.
Run: python3 -m unittest discover -s plugin/daemon -p test_gitdiff.py"""
import os
import shutil
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from rig import Rig  # noqa: E402
import test_clients  # noqa: E402


def run(cwd, *args):
    subprocess.run(["git", "-C", cwd, *args], check=True, capture_output=True)


@unittest.skipUnless(shutil.which("git"), "needs git")
class DiffTest(unittest.TestCase):
    app = test_clients.ClientTest.app

    def setUp(self):
        self.rig = Rig()
        self.rig.__enter__()
        self.addCleanup(self.rig.__exit__, None, None, None)
        self.repo = self.rig.folder("repo")
        run(self.repo, "init", "-q", "-b", "main")
        run(self.repo, "config", "user.email", "alex@example.com")
        run(self.repo, "config", "user.name", "alex")
        for name, text in (("a.txt", "one\ntwo\n"), ("b.txt", "keep\n")):
            with open(os.path.join(self.repo, name), "w", newline="\n") as f:
                f.write(text)
        run(self.repo, "add", ".")
        run(self.repo, "commit", "-q", "-m", "first")
        with open(os.path.join(self.repo, "a.txt"), "w", newline="\n") as f:
            f.write("one\nTWO\nthree\n")
        with open(os.path.join(self.repo, "b.txt"), "w", newline="\n") as f:
            f.write("keep\nstaged\n")
        run(self.repo, "add", "b.txt")
        with open(os.path.join(self.repo, "new.txt"), "w", newline="\n") as f:
            f.write("hello\n")
        self.sid = "11111111-2222-3333-4444-555555555555"
        self.rig.call("POST", "/api/sessions", {"id": self.sid, "name": "builder", "cwd": self.repo, "plugin": "rig"})
        inv = self.rig.user("POST", "/api/clients/invites", {"scopes": ["read"]})
        self.token = self.app("POST", "/register", body={"name": "phone", "invite": inv["invite"], "scopes": ["read"]})[1]["token"]

    def test_the_working_tree_commits_and_one_commit(self):
        code, out = self.app("GET", f"/sessions/{self.sid}/diff", self.token)
        self.assertEqual(code, 200, out)
        self.assertEqual((out["branch"], out["id"][:1]), ("main", "a"))
        files = {(f["path"], f["source"]): f for f in out["files"]}
        self.assertEqual(set(files), {("b.txt", "staged"), ("a.txt", "unstaged"), ("new.txt", "new")})
        a = files[("a.txt", "unstaged")]
        self.assertEqual((a["status"], a["add"], a["del"]), ("M", 2, 1))
        self.assertIn("+TWO", a["lines"])
        self.assertEqual(files[("new.txt", "new")]["lines"], ["@@ -0,0 +1,1 @@", "+hello"])
        code, out = self.app("GET", f"/sessions/{self.sid}/diff?view=commits", self.token)
        self.assertEqual(code, 200, out)
        [c] = out["commits"]
        self.assertEqual((c["subject"], c["author"], c["files"], c["add"]), ("first", "alex", 2, 3))
        code, out = self.app("GET", f"/sessions/{self.sid}/diff?sha={c['sha']}", self.token)
        self.assertEqual(code, 200, out)
        self.assertEqual((out["commit"]["subject"], sorted(f["path"] for f in out["files"])), ("first", ["a.txt", "b.txt"]))
        self.assertTrue(all(f["status"] == "A" for f in out["files"]))
        self.assertEqual(self.app("GET", f"/sessions/{self.sid}/diff?sha=--output=x", self.token)[0], 400)

    def test_no_repo_and_no_agent(self):
        sid = "99999999-2222-3333-4444-555555555555"
        self.rig.call("POST", "/api/sessions", {"id": sid, "name": "plain", "cwd": self.rig.folder("plain"), "plugin": "rig"})
        code, out = self.app("GET", f"/sessions/{sid}/diff", self.token)
        self.assertEqual((code, out.get("state")), (409, "no-repo"), out)
        code, out = self.app("GET", "/sessions/a999/diff", self.token)
        self.assertEqual((code, out.get("state")), (409, "gone"), out)


if __name__ == "__main__":
    unittest.main()
