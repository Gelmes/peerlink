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

    def test_an_invite_that_grants_alerts_spares_the_first_keys_ask(self):
        self.assertEqual(self.rig.call("POST", "/api/clients/invites", {"scopes": ["read"], "grants": ["root"]}, user=True)[0], 400)
        inv = self.rig.user("POST", "/api/clients/invites", {"scopes": ["read"], "grants": ["push"]})
        self.assertEqual(inv["grants"], ["push"])
        code, out = self.app("POST", "/register", body={"name": "phone", "invite": inv["invite"], "scopes": ["read"]})
        self.assertEqual((code, out["grants"]), (200, ["push"]), out)
        token = out["token"]
        self.assertEqual(self.app("GET", "/me", token)[1]["grants"], ["push"])
        # Read alone can't hand over a key; manage with the grant can, without an ask.
        inv = self.rig.user("POST", "/api/clients/invites", {"scopes": ["manage"], "grants": ["push"]})
        token = self.app("POST", "/register", body={"name": "phone2", "invite": inv["invite"], "scopes": ["manage"]})[1]["token"]
        key = key_pair()
        code, out = self.app("POST", "/push/key", token, key)
        self.assertEqual((code, out.get("preapproved")), (200, True), out)
        self.assertFalse(any(i.get("step_up") for i in self.rig.user("GET", "/api/inbox")["items"]))
        # A different key later still asks.
        th, got, item = self.ask_in_background(token)
        self.rig.user("POST", "/api/inbox", {"kind": "approval", "id": item["id"], "action": "deny"})
        th.join(10)
        self.assertEqual(got["r"][0], 403, got)
        self.assertEqual(self.app("GET", "/push/key", token)[1]["publicKey"], key["publicKey"])

    def test_deny_in_the_browser_refuses_the_call(self):
        manager = self.paired("setup", ["manage"])
        th, got, item = self.ask_in_background(manager)
        self.rig.user("POST", "/api/inbox", {"kind": "approval", "id": item["id"], "action": "deny"})
        th.join(10)
        self.assertEqual((got["r"][0], got["r"][1].get("step_up")), (403, True), got)
        self.assertIn("denied in the web UI", got["r"][1]["error"])
        self.assertIsNone(self.app("GET", "/push/key", manager)[1]["publicKey"])


class StartAskTest(unittest.TestCase):
    """An app's own start of an agent is the one ask an app may answer: one with manage allows it from its Inbox, as
    it approves an agent's request to start one."""
    app = test_clients.ClientTest.app

    def setUp(self):
        self.rig = Rig(env={"PEERLINK_TEST_ANSWER": "web"})
        self.rig.__enter__()
        self.addCleanup(self.rig.__exit__, None, None, None)

    def paired(self, name, scopes):
        inv = self.rig.user("POST", "/api/clients/invites", {"scopes": scopes})
        code, out = self.app("POST", "/register", body={"name": name, "invite": inv["invite"], "scopes": scopes})
        self.assertEqual(code, 200, out)
        return out["token"]

    def start_in_background(self, token, folder):
        got = {}
        th = threading.Thread(target=lambda: got.update(r=self.app("POST", "/agents/start", token, {"dir": folder})), daemon=True)
        th.start()
        end = time.time() + 10
        while time.time() < end:
            items = [i for i in self.app("GET", "/inbox", token)[1]["items"] if i.get("step_up")]
            if items:
                return th, got, items[0]
            time.sleep(0.2)
        self.fail("the ask never reached the app's Inbox")

    def test_an_app_with_manage_allows_its_own_start_from_its_inbox(self):
        phone, reader = self.paired("phone", ["manage"]), self.paired("reader", ["converse"])
        th, got, item = self.start_in_background(phone, self.rig.folder("lab"))
        self.assertTrue(item.get("app_ok"), item)
        self.assertIn("asks to start a Claude Code agent", item["text"])
        # Not an app below manage, and not an agent holding the key.
        self.assertEqual(self.app("POST", "/inbox", reader, {"kind": "approval", "id": item["id"], "action": "approve"})[0], 403)
        self.assertEqual(self.rig.call("POST", "/api/inbox", {"kind": "approval", "id": item["id"], "action": "approve"})[0], 403)
        code, out = self.app("POST", "/inbox", phone, {"kind": "approval", "id": item["id"], "action": "approve"})
        self.assertEqual((code, out.get("answer")), (200, "allowed"), out)
        th.join(10)
        self.assertEqual((got["r"][0], got["r"][1].get("status")), (200, "started"), got)

    def test_denied_in_the_app_nothing_starts(self):
        phone = self.paired("phone", ["manage"])
        th, got, item = self.start_in_background(phone, self.rig.folder("lab"))
        self.app("POST", "/inbox", phone, {"kind": "approval", "id": item["id"], "action": "deny"})
        th.join(10)
        self.assertEqual((got["r"][0], got["r"][1].get("step_up")), (403, True), got)
        self.assertIn("denied in the app phone", got["r"][1]["error"])


if __name__ == "__main__":
    unittest.main()
