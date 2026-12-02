"""Files for a paired app (appfiles.py): only inside the allowed folders, never a secret, read-only.
Run: python3 -m unittest discover -s plugin/daemon -p test_appfiles.py"""
import os
import sys
import tempfile
import unittest
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from rig import Rig  # noqa: E402
import appfiles  # noqa: E402
import test_clients  # noqa: E402


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data if isinstance(data, bytes) else data.encode())


class AppFilesTest(unittest.TestCase):
    def setUp(self):
        self.home = os.path.realpath(tempfile.mkdtemp(prefix="peerlink-files-home-"))
        self.repo = os.path.join(self.home, "Projects", "shop")
        self.notes = os.path.join(self.home, "Notes")
        write(os.path.join(self.repo, "README.md"), "# Shop\r\nhello\r\n")
        write(os.path.join(self.repo, "src", "app.py"), "print(1)\n")
        write(os.path.join(self.repo, "logo.png"), b"\x89PNG\r\n\x1a\n\0\0")
        write(os.path.join(self.repo, "blob.bin"), b"ab\0cd")
        write(os.path.join(self.repo, ".env"), "TOKEN=x")
        write(os.path.join(self.repo, "deploy.pem"), "-----BEGIN")
        write(os.path.join(self.repo, ".ssh", "config"), "Host x")
        write(os.path.join(self.repo, "file10.txt"), "")
        write(os.path.join(self.repo, "file9.txt"), "")
        write(os.path.join(self.notes, "Daily", "2026-12-01.md"), "notes")
        write(os.path.join(self.home, "outside.txt"), "not yours")
        self.roots = [self.repo, self.notes]

    def view(self, p, base=""):
        return appfiles.view(p, base, self.roots, self.home)

    def status(self, p, base=""):
        with self.assertRaises(appfiles.FileError) as cm:
            self.view(p, base)
        return cm.exception.status

    def test_a_file_a_folder_and_their_kinds(self):
        out = self.view(os.path.join(self.repo, "README.md"))
        self.assertEqual((out["kind"], out["text"], out["truncated"]), ("markdown", "# Shop\nhello\n", False))
        self.assertEqual(out["up"], self.repo)
        self.assertEqual(self.view(os.path.join(self.repo, "logo.png"))["kind"], "image")
        self.assertNotIn("text", self.view(os.path.join(self.repo, "blob.bin")))
        d = self.view(self.repo)
        names = [e["name"] for e in d["entries"]]
        # Folders first, numbers in order, and secrets never listed.
        self.assertEqual(names[0], "src")
        self.assertLess(names.index("file9.txt"), names.index("file10.txt"))
        self.assertFalse({".env", "deploy.pem", ".ssh"} & set(names))
        self.assertIsNone(d["up"])  # the root's parent is outside: no way up

    def test_relative_paths_look_in_the_agents_folder_then_the_roots(self):
        self.assertEqual(self.view("src/app.py", self.repo)["text"], "print(1)\n")
        self.assertEqual(self.view(os.path.join("Daily", "2026-12-01.md"), self.repo)["text"], "notes")
        self.assertEqual(self.status("nope.txt", self.repo), 404)
        self.assertEqual(self.status("  "), 400)

    def test_outside_the_roots_and_secrets_are_refused(self):
        self.assertEqual(self.status(os.path.join(self.home, "outside.txt")), 403)
        self.assertEqual(self.status(os.path.join(self.repo, "..", "..", "outside.txt")), 403)
        for name in (".env", "deploy.pem", os.path.join(".ssh", "config")):
            self.assertEqual(self.status(os.path.join(self.repo, name)), 403, name)
        # A path under a denied folder named by an absolute path given as deny_abs.
        with self.assertRaises(appfiles.FileError):
            appfiles.view(os.path.join(self.notes, "Daily", "2026-12-01.md"), "", self.roots, self.home, [self.notes])

    def test_a_link_cant_lead_out(self):
        link = os.path.join(self.repo, "escape.txt")
        try:
            os.symlink(os.path.join(self.home, "outside.txt"), link)
        except (OSError, NotImplementedError):
            self.skipTest("no symlinks here")
        self.assertEqual(self.status(link), 403)

    def test_raw_serves_images_inline_and_the_rest_as_a_download(self):
        data, ctype, headers = appfiles.raw(os.path.join(self.repo, "logo.png"), "", self.roots, self.home)
        self.assertEqual((data[:4], ctype), (b"\x89PNG", "image/png"))
        self.assertTrue(headers["Content-Disposition"].startswith("inline"))
        self.assertIn("sandbox", headers["Content-Security-Policy"])
        _, ctype, headers = appfiles.raw(os.path.join(self.repo, "blob.bin"), "", self.roots, self.home)
        self.assertEqual(ctype, "application/octet-stream")
        self.assertTrue(headers["Content-Disposition"].startswith("attachment"))
        with self.assertRaises(appfiles.FileError) as cm:
            appfiles.raw(self.repo, "", self.roots, self.home)
        self.assertEqual(cm.exception.status, 400)


class AppFilesRouteTest(unittest.TestCase):
    app = test_clients.ClientTest.app

    def start(self, **config):
        self.rig = Rig(config=config)
        self.rig.__enter__()
        self.addCleanup(self.rig.__exit__, None, None, None)
        self.repo = self.rig.folder("repo")
        write(os.path.join(self.repo, "notes.md"), "hi")
        write(os.path.join(self.repo, ".env"), "TOKEN=x")
        self.sid = "11111111-2222-3333-4444-555555555555"
        self.rig.call("POST", "/api/sessions", {"id": self.sid, "name": "builder", "cwd": self.repo, "plugin": "rig"})
        inv = self.rig.user("POST", "/api/clients/invites", {"scopes": ["read"]})
        self.token = self.app("POST", "/register", body={"name": "phone", "invite": inv["invite"], "scopes": ["read"]})[1]["token"]

    def get(self, route, **q):
        return self.app("GET", f"{route}?{urllib.parse.urlencode(q)}", self.token)

    def test_a_read_app_opens_files_in_its_agents_folders_only(self):
        self.start()
        code, out = self.get("/files", path="notes.md", session=self.sid)
        self.assertEqual((code, out.get("text")), (200, "hi"), out)
        self.assertEqual(self.get("/files", path=self.repo)[1]["kind"], "dir")
        self.assertEqual(self.get("/files", path=".env", session=self.sid)[0], 403)
        self.assertEqual(self.get("/files", path=os.path.join(self.rig.home, "config.json"))[0], 403)
        req = urllib.request.Request(f"http://127.0.0.1:{self.rig.port}/api/client/files/raw?"
                                     + urllib.parse.urlencode({"path": os.path.join(self.repo, "notes.md")}),
                                     headers={"Host": f"127.0.0.1:{self.rig.port}", "Authorization": f"Bearer {self.token}"})
        with urllib.request.urlopen(req, timeout=10) as r:
            self.assertEqual((r.read(), r.headers["X-Content-Type-Options"]), (b"hi", "nosniff"))
            self.assertIn("attachment", r.headers["Content-Disposition"])
        self.assertEqual(self.app("GET", "/files?path=x", "not-a-token")[0], 401)
        # Only the browser changes where apps may look.
        self.assertEqual(self.rig.call("POST", "/api/config", {"app_file_roots": "/"})[0], 403)

    def test_switched_off_no_app_reads_files(self):
        self.start(app_files=False)
        code, out = self.get("/files", path="notes.md", session=self.sid)
        self.assertEqual((code, out.get("setting")), (403, "app_files"), out)

    def test_listed_folders_replace_the_agents_folders(self):
        other = tempfile.mkdtemp(prefix="peerlink-files-other-")
        write(os.path.join(other, "a.txt"), "listed")
        self.start(app_file_roots=other)
        self.assertEqual(self.get("/files", path=os.path.join(other, "a.txt"))[1].get("text"), "listed")
        self.assertEqual(self.get("/files", path="notes.md", session=self.sid)[0], 403)  # the agent's folder isn't listed


if __name__ == "__main__":
    unittest.main()
