"""An ask that gates an app's riskiest calls (confirm_on_screen) waits on this machine's screen and, at once, in the
web UI's Inbox: your signed-in browser can answer it from anywhere, first answer counts; no app or agent can.
Run: python3 -m unittest discover -s plugin/daemon -p test_screen_ask.py"""
import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from rig import Rig  # noqa: E402
import test_clients  # noqa: E402

import webpush  # noqa: E402


def key_pair():
    from test_push import vapid_pair
    pub, priv = vapid_pair()
    return {"publicKey": pub, "privateKey": priv, "subject": "mailto:me@example.com"}


@unittest.skipUnless(webpush.available(), "the ask is made through push/key, which checks the key with cryptography")
class ScreenAskTest(unittest.TestCase):
    app = test_clients.ClientTest.app

    def setUp(self):
        # "web": nobody at the screen, so only the web UI can answer.
        self.rig = Rig(env={"PEERLINK_TEST_ANSWER": "web"})
        self.rig.__enter__()
        self.addCleanup(self.rig.__exit__, None, None, None)

    def paired(self, name, scopes):
        inv = self.rig.user("POST", "/api/clients/invites", {"scopes": scopes})
        code, out = self.app("POST", "/register", body={"name": name, "invite": inv["invite"], "scopes": scopes})
        self.assertEqual(code, 200, out)
        return out["token"]

    def ask_in_background(self, token):
        got = {}
        self.key = key_pair()
        th = threading.Thread(target=lambda: got.update(r=self.app("POST", "/push/key", token, self.key)), daemon=True)
        th.start()
        end = time.time() + 10
        while time.time() < end:
            items = [i for i in self.rig.user("GET", "/api/inbox")["items"] if i.get("step_up")]
            if items:
                return th, got, items[0]
            time.sleep(0.2)
        self.fail("the ask never reached the Inbox")

    def test_your_browser_allows_an_apps_call_from_the_inbox(self):
        manager = self.paired("setup", ["manage"])
        th, got, item = self.ask_in_background(manager)
        self.assertTrue(item["id"].startswith("su"), item)
        self.assertIn("send notifications", item["text"])
        # Not an app (it could allow its own call), not an agent with the key; and apps don't see it.
        self.assertEqual(self.app("POST", "/inbox", manager, {"kind": "approval", "id": item["id"], "action": "approve"})[0], 403)
        self.assertEqual(self.rig.call("POST", "/api/inbox", {"kind": "approval", "id": item["id"], "action": "approve"})[0], 403)
        self.assertFalse(any(i["id"] == item["id"] for i in self.app("GET", "/inbox", manager)[1]["items"]))
        out = self.rig.user("POST", "/api/inbox", {"kind": "approval", "id": item["id"], "action": "approve"})
        self.assertEqual(out.get("answer"), "allowed", out)
        th.join(10)
        self.assertEqual(got["r"][0], 200, got)
        self.assertEqual(self.app("GET", "/push/key", manager)[1]["publicKey"], self.key["publicKey"])
        # It has left the Inbox, and a second answer changes nothing.
        self.assertFalse(any(i.get("step_up") for i in self.rig.user("GET", "/api/inbox")["items"]))
        self.assertEqual(self.rig.call("POST", "/api/inbox", {"kind": "approval", "id": item["id"], "action": "deny"}, user=True)[0], 409)

    def test_deny_in_the_browser_refuses_the_call(self):
        manager = self.paired("setup", ["manage"])
        th, got, item = self.ask_in_background(manager)
        self.rig.user("POST", "/api/inbox", {"kind": "approval", "id": item["id"], "action": "deny"})
        th.join(10)
        self.assertEqual((got["r"][0], got["r"][1].get("step_up")), (403, True), got)
        self.assertIn("denied in the web UI", got["r"][1]["error"])
        self.assertIsNone(self.app("GET", "/push/key", manager)[1]["publicKey"])


if __name__ == "__main__":
    unittest.main()
