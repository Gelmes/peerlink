"""Images a paired app attaches to a chat (step 5 of the app API): saved in ~/.peerlink/uploads for the agent to read,
only images, only there, and shown back by name.
Run: python3 -m unittest discover -s plugin/daemon -p test_uploads.py"""
import json
import os
import sys
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from rig import Rig  # noqa: E402
import test_clients  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 32


class UploadTest(unittest.TestCase):
    app = test_clients.ClientTest.app

    def setUp(self):
        self.rig = Rig()
        self.rig.__enter__()
        self.addCleanup(self.rig.__exit__, None, None, None)
        self.sid = "11111111-2222-3333-4444-555555555555"
        self.rig.call("POST", "/api/sessions", {"id": self.sid, "name": "builder", "cwd": self.rig.folder("builder"), "plugin": "rig"})

    def paired(self, scope):
        inv = self.rig.user("POST", "/api/clients/invites", {"scopes": [scope]})
        code, out = self.app("POST", "/register", body={"name": f"app-{scope}", "invite": inv["invite"], "scopes": [scope]})
        self.assertEqual(code, 200, out)
        return out["token"]

    def raw(self, method, path, token, data=None, ctype=None):
        h = {"Host": f"127.0.0.1:{self.rig.port}", "Authorization": f"Bearer {token}", **({"Content-Type": ctype} if ctype else {})}
        req = urllib.request.Request(f"http://127.0.0.1:{self.rig.port}/api/client{path}", method=method, headers=h, data=data)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.headers.get("Content-Type"), r.read()
        except urllib.error.HTTPError as err:
            return err.code, err.headers.get("Content-Type"), err.read()

    def test_an_image_is_saved_for_the_agent_and_shown_back(self):
        manage, drive = self.paired("manage"), self.paired("drive")
        self.assertEqual(self.raw("POST", f"/sessions/{self.sid}/upload", manage, PNG, "image/png")[0], 403)
        code, _, body = self.raw("POST", f"/sessions/{self.sid}/upload", drive, PNG, "image/png")
        self.assertEqual(code, 200, body)
        out = json.loads(body)
        self.assertTrue(os.path.isabs(out["path"]), out)
        self.assertEqual(os.path.realpath(os.path.dirname(out["path"])), os.path.realpath(os.path.join(self.rig.home, "uploads")))
        with open(out["path"], "rb") as f:
            self.assertEqual(f.read(), PNG)
        self.assertEqual((out["bytes"], out["name"].endswith(".png")), (len(PNG), True))
        # Shown back to an app with read, by name only.
        read = self.paired("read")
        code, ctype, data = self.raw("GET", f"/uploads/{out['name']}", read)
        self.assertEqual((code, ctype, data), (200, "image/png", PNG))
        self.assertEqual(self.raw("GET", "/uploads/..%2Fconfig.json", read)[0], 404)
        self.assertEqual(self.raw("GET", "/uploads/pc-1234567890123-abcdefgh.png", read)[0], 404)
        # WebP passes; the agent id names the session too.
        aid = next(r for r in self.app("GET", "/sessions", drive)[1]["sessions"] if r["sid"] == self.sid)["id"]
        self.assertEqual(self.raw("POST", f"/sessions/{aid}/upload", drive, WEBP, "image/webp")[0], 200)

    def test_only_images_and_only_for_a_running_agent(self):
        drive = self.paired("drive")
        self.assertEqual(self.raw("POST", f"/sessions/{self.sid}/upload", drive, b"#!/bin/sh\n", "text/x-sh")[0], 415)
        self.assertEqual(self.raw("POST", f"/sessions/{self.sid}/upload", drive, b"#!/bin/sh\nnot a png", "image/png")[0], 415)
        self.assertEqual(self.raw("POST", f"/sessions/{self.sid}/upload", drive, b"RIFF\x00\x00\x00\x00WAVEfmt ", "image/webp")[0], 415)
        code, _, body = self.raw("POST", "/sessions/a999/upload", drive, PNG, "image/png")
        self.assertEqual((code, json.loads(body)["state"]), (409, "gone"))
        self.assertFalse([f for f in os.listdir(os.path.join(self.rig.home, "uploads"))] if os.path.isdir(os.path.join(self.rig.home, "uploads")) else [])

    def test_a_big_image_is_refused_unread_and_old_ones_are_pruned(self):
        drive = self.paired("drive")
        code, _, _ = self.raw("POST", f"/sessions/{self.sid}/upload", drive, PNG + b"\x00" * (15 << 20), "image/png")
        self.assertEqual(code, 413)
        up = os.path.join(self.rig.home, "uploads")
        os.makedirs(up, exist_ok=True)
        old = os.path.join(up, "pc-1000000000000-aaaaaaaa.png")
        with open(old, "wb") as f:
            f.write(PNG)
        os.utime(old, (time.time() - 31 * 86400,) * 2)
        self.assertEqual(self.raw("POST", f"/sessions/{self.sid}/upload", drive, PNG, "image/png")[0], 200)
        self.assertFalse(os.path.exists(old))


if __name__ == "__main__":
    unittest.main()
