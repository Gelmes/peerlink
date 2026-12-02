"""Web Push from the daemon (webpush.py, step 2c of the app API): the payload encryption and VAPID signature checked
against RFC 8291 and 8292, then a daemon pushing an agent's prompt to a fake push service and closing it.
Run: python3 -m unittest discover -s plugin/daemon -p test_push.py"""
import base64
import http.server
import json
import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import webpush  # noqa: E402

if webpush.available():
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def point(key):
    return key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def vapid_pair():
    k = ec.generate_private_key(ec.SECP256R1())
    return b64(point(k)), b64(k.private_numbers().private_value.to_bytes(32, "big"))


class Phone:
    """A browser's side of a subscription: its keys, and decrypting what it's sent (RFC 8291)."""

    def __init__(self, endpoint):
        self.key, self.auth = ec.generate_private_key(ec.SECP256R1()), os.urandom(16)
        self.sub = {"endpoint": endpoint, "keys": {"p256dh": b64(point(self.key)), "auth": b64(self.auth)}}

    def decrypt(self, body):
        salt, rs, idlen = body[:16], int.from_bytes(body[16:20], "big"), body[20]
        as_pub, cipher = body[21:21 + idlen], body[21 + idlen:]
        self_test = rs == webpush.RECORD_SIZE
        shared = self.key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_pub))
        ikm = webpush._hkdf(self.auth, shared, b"WebPush: info\x00" + point(self.key) + as_pub, 32)
        cek = webpush._hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
        nonce = webpush._hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
        plain = AESGCM(cek).decrypt(nonce, cipher, None)
        assert self_test and plain.endswith(b"\x02"), "one record, ending with the last-record delimiter"
        return json.loads(plain[:-1])


@unittest.skipUnless(webpush.available(), "needs the cryptography package")
class WebPushTest(unittest.TestCase):
    def test_rfc8291_hkdf_matches_the_rfc_example(self):
        # RFC 8291 section 5's example keys give its IKM, CEK and nonce.
        d = webpush.b64d
        ua_pub = d("BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4")
        as_pub = d("BP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A8")
        auth, salt = d("BTBZMqHH6r4Tts7J_aSIgg"), d("DGv6ra1nlYgDCS1FRnbzlw")
        shared = d("kyrL1jIIOHEzg3sM2ZWRHDRB62YACZhhSlknJ672kSs")
        ikm = webpush._hkdf(auth, shared, b"WebPush: info\x00" + ua_pub + as_pub, 32)
        self.assertEqual(webpush.b64e(ikm), "S4lYMb_L0FxCeq0WhDx813KgSYqU26kOyzWUdsXYyrg")
        self.assertEqual(webpush.b64e(webpush._hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)), "oIhVW04MRdy2XN9CiKLxTg")
        self.assertEqual(webpush.b64e(webpush._hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)), "4h_95klXJ5E_qnoN")

    def test_a_payload_decrypts_on_the_phone(self):
        phone = Phone("https://fcm.googleapis.com/fcm/send/x")
        body = webpush.encrypt(json.dumps({"title": "hi"}).encode(), phone.sub["keys"]["p256dh"], phone.sub["keys"]["auth"])
        self.assertEqual(phone.decrypt(body), {"title": "hi"})
        with self.assertRaises(ValueError):
            webpush.encrypt(b"x" * 4000, phone.sub["keys"]["p256dh"], phone.sub["keys"]["auth"])

    def test_the_vapid_header_verifies_with_the_public_key(self):
        pub, priv = vapid_pair()
        h = webpush.vapid_auth("https://web.push.apple.com/abc", pub, priv, "mailto:x@example.com", now=1000)
        t, k = h[len("vapid t="):].split(", k=")
        self.assertEqual(k, pub)
        head, claims, sig = t.split(".")
        self.assertEqual(json.loads(webpush.b64d(claims)), {"aud": "https://web.push.apple.com", "exp": 1000 + 43200, "sub": "mailto:x@example.com"})
        raw = webpush.b64d(sig)
        key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), webpush.b64d(pub))
        key.verify(encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")),
                   f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))

    def test_keys_and_subscriptions_are_checked(self):
        pub, priv = vapid_pair()
        other, _ = vapid_pair()
        self.assertEqual(webpush.check_key(pub, priv, "mailto:a@b.co"), "")
        self.assertIn("belong", webpush.check_key(other, priv, "mailto:a@b.co"))
        self.assertIn("subject", webpush.check_key(pub, priv, "a@b.co"))
        phone = Phone("https://updates.push.services.mozilla.com/wpush/v2/x")
        self.assertEqual(webpush.check_subscription(phone.sub)[1], "")
        for endpoint in ("https://evil.example.com/x", "http://fcm.googleapis.com/x", "https://googleapis.com.evil.io/x"):
            self.assertIn("endpoint", webpush.check_subscription({**phone.sub, "endpoint": endpoint})[1])


class FakePushService(http.server.BaseHTTPRequestHandler):
    got, status = [], [201]

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        type(self).got.append({"path": self.path, "headers": dict(self.headers), "body": body})
        self.send_response(type(self).status[0])
        self.end_headers()

    def log_message(self, *a):
        pass


@unittest.skipUnless(webpush.available(), "needs the cryptography package")
class DaemonPushTest(unittest.TestCase):
    def setUp(self):
        from rig import Rig
        import test_clients
        self.app = test_clients.ClientTest.app.__get__(self)
        FakePushService.got, FakePushService.status = [], [201]
        self.service = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakePushService)
        threading.Thread(target=self.service.serve_forever, daemon=True).start()
        self.addCleanup(self.service.shutdown)
        self.rig = Rig(env={"PEERLINK_TEST_ANSWER": "yes", "PEERLINK_TEST_PUSH_HOSTS": "127.0.0.1"})
        self.rig.__enter__()
        self.addCleanup(self.rig.__exit__, None, None, None)

    def paired(self, name, scopes):
        inv = self.rig.user("POST", "/api/clients/invites", {"scopes": scopes})
        code, out = self.app("POST", "/register", body={"name": name, "invite": inv["invite"], "scopes": scopes})
        self.assertEqual(code, 200, out)
        return out["token"]

    def pushes(self, n, phone):
        end = time.time() + 10
        while time.time() < end and len(FakePushService.got) < n:
            time.sleep(0.2)
        self.assertEqual(len(FakePushService.got), n, FakePushService.got)
        return [phone.decrypt(g["body"]) for g in FakePushService.got]

    def test_a_prompt_is_pushed_to_the_phone_and_closed_when_answered(self):
        pub, priv = vapid_pair()
        reader, manager = self.paired("phone", ["read"]), self.paired("setup", ["manage"])
        key = {"publicKey": pub, "privateKey": priv, "subject": "mailto:me@example.com"}
        self.assertEqual(self.app("POST", "/push/key", reader, key)[0], 403)
        code, out = self.app("POST", "/push/key", manager, key)
        self.assertEqual((code, out["publicKey"]), (200, pub), out)
        self.assertTrue(self.app("POST", "/push/key", manager, key)[1].get("unchanged"))
        self.assertEqual(self.app("GET", "/push/key", reader)[1]["publicKey"], pub)
        self.assertNotIn("privateKey", json.dumps(self.app("GET", "/push/key", reader)[1]))
        phone = Phone(f"http://127.0.0.1:{self.service.server_port}/sub/phone")
        self.assertEqual(self.app("POST", "/push/subscribe", reader, {"subscription": {**phone.sub, "endpoint": "https://evil.example.com/"}})[0], 400)
        code, out = self.app("POST", "/push/subscribe", reader, {"subscription": phone.sub})
        self.assertEqual(code, 200, out)
        self.assertEqual(self.app("GET", "/me", reader)[1]["push"], {"subscribed": True, "key_ok": True, "sends": True})
        if os.name != "nt":
            self.assertEqual(os.stat(os.path.join(self.rig.home, "push.json")).st_mode & 0o777, 0o600)
        time.sleep(2.5)  # the first look only notes what's open
        sid = "11111111-2222-3333-4444-555555555555"
        self.rig.call("POST", "/api/sessions", {"id": sid, "name": "builder", "cwd": self.rig.folder("builder"), "plugin": "rig"})
        self.rig.call("POST", f"/api/sessions/{sid}/prompting", {"kind": "permission", "tool": "Bash", "input": {"command": "make"}})
        [alert] = self.pushes(1, phone)
        host = self.rig.call("GET", "/api/health")[1]["host"]
        self.assertEqual((alert["type"], alert["title"], alert["body"]), ("approval", f"[{host}] builder wants to use Bash", "make"))
        self.assertTrue(alert["tag"].startswith("prompt-a"), alert)
        self.assertEqual(alert["data"]["agent"], alert["tag"][len("prompt-"):])
        h = FakePushService.got[0]["headers"]
        self.assertEqual((h["Content-Encoding"], h["Urgency"], h["Topic"]), ("aes128gcm", "high", alert["tag"]))
        self.assertTrue(h["Authorization"].startswith("vapid t="))
        self.rig.call("POST", f"/api/sessions/{sid}/prompting", {"clear": True, "tool": "Bash"})
        close = self.pushes(2, phone)[1]
        self.assertEqual(close, {"type": "close", "tag": alert["tag"]})
        # A push service that says the subscription is gone: it's dropped.
        FakePushService.status[0] = 410
        self.rig.call("POST", f"/api/sessions/{sid}/prompting", {"kind": "permission", "tool": "Bash", "input": {"command": "ls"}})
        self.pushes(3, phone)
        end = time.time() + 5
        while time.time() < end and self.app("GET", "/me", reader)[1]["push"]["subscribed"]:
            time.sleep(0.2)
        self.assertFalse(self.app("GET", "/me", reader)[1]["push"]["subscribed"])

    def test_a_question_to_you_is_pushed_and_closed_when_dismissed(self):
        from rig import Agent
        pub, priv = vapid_pair()
        reader, manager = self.paired("phone", ["read", "converse"]), self.paired("setup", ["manage"])
        self.app("POST", "/push/key", manager, {"publicKey": pub, "privateKey": priv, "subject": "mailto:me@example.com"})
        phone = Phone(f"http://127.0.0.1:{self.service.server_port}/sub/phone")
        self.app("POST", "/push/subscribe", reader, {"subscription": phone.sub})
        time.sleep(2.5)
        agent = Agent(self.rig, "lead", self.rig.folder("lead"))
        agent.register()
        out = agent.send(to="user", text="Merge the branch?", expects_reply=True)
        [alert] = self.pushes(1, phone)
        self.assertEqual((alert["tag"], alert["data"]["msg"], alert["data"]["kind"]), (f"pl-{out['id']}", out["id"], "question"))
        self.assertTrue(alert["title"].endswith("lead asks"), alert)
        self.assertEqual(alert["data"]["agent"][:1], "a")
        self.rig.user("POST", "/api/inbox", {"kind": "question", "id": out["id"], "action": "dismiss"})
        self.assertEqual(self.pushes(2, phone)[1], {"type": "close", "tag": alert["tag"]})
        self.assertEqual(self.app("DELETE", "/push/subscribe", reader), (200, {"ok": True, "removed": True}))
        self.assertEqual(self.app("GET", "/me", reader)[1]["push"]["subscribed"], False)

    def test_turn_alerts_go_only_to_the_apps_that_switched_them_on(self):
        pub, priv = vapid_pair()
        reader, other, manager = self.paired("phone", ["read"]), self.paired("tablet", ["read"]), self.paired("setup", ["manage"])
        self.app("POST", "/push/key", manager, {"publicKey": pub, "privateKey": priv, "subject": "mailto:me@example.com"})
        phone = Phone(f"http://127.0.0.1:{self.service.server_port}/sub/phone")
        tablet = Phone(f"http://127.0.0.1:{self.service.server_port}/sub/tablet")
        self.app("POST", "/push/subscribe", reader, {"subscription": phone.sub})
        self.app("POST", "/push/subscribe", other, {"subscription": tablet.sub})
        self.assertEqual(self.app("GET", "/push/prefs", reader), (200, {"your_turn": False, "done": False}))
        self.assertEqual(self.app("POST", "/push/prefs", reader, {"loud": True})[0], 400)
        self.assertEqual(self.app("POST", "/push/prefs", reader, {"your_turn": "yes"})[0], 400)
        self.assertEqual(self.app("POST", "/push/prefs", reader, {"your_turn": True}), (200, {"your_turn": True, "done": False}))
        self.assertEqual(self.app("POST", "/push/prefs", other, {"done": True}), (200, {"your_turn": False, "done": True}))
        self.assertEqual(self.app("GET", "/push/prefs", reader)[1], {"your_turn": True, "done": False})
        time.sleep(2.5)
        sid = "11111111-2222-3333-4444-555555555555"
        self.rig.call("POST", "/api/sessions", {"id": sid, "name": "builder", "cwd": self.rig.folder("builder"), "plugin": "rig"})
        self.rig.call("POST", f"/api/sessions/{sid}/turn", {"answer": "PR #12 is open.", "reason": "answer"})
        end = time.time() + 10
        while time.time() < end and len(FakePushService.got) < 2:
            time.sleep(0.2)
        by = {g["path"]: g for g in FakePushService.got}
        mine = phone.decrypt(by["/sub/phone"]["body"])
        theirs = tablet.decrypt(by["/sub/tablet"]["body"])
        host = self.rig.call("GET", "/api/health")[1]["host"]
        self.assertEqual((mine["type"], mine["title"], mine["body"], mine["data"]["kind"]),
                         ("alert", f"[{host}] builder is waiting on you", "PR #12 is open.", "your_turn"))
        self.assertTrue(mine["tag"].startswith("turn-a"), mine)
        self.assertEqual((mine["data"]["agent"], mine["data"]["host"]), (mine["tag"][len("turn-"):], host))
        self.assertEqual((theirs["data"]["kind"], theirs["tag"]), ("done", mine["tag"]))
        # A turn without an answer is done's alone; with neither on, nothing is pushed.
        self.rig.call("POST", f"/api/sessions/{sid}/turn", {"answer": "", "reason": "aborted"})
        end = time.time() + 10
        while time.time() < end and len(FakePushService.got) < 3:
            time.sleep(0.2)
        time.sleep(1)
        self.assertEqual([g["path"] for g in FakePushService.got[2:]], ["/sub/tablet"])
        self.assertEqual(tablet.decrypt(FakePushService.got[2]["body"])["data"]["kind"], "done")
        self.app("POST", "/push/prefs", reader, {"your_turn": False})
        self.app("POST", "/push/prefs", other, {"done": False})
        self.rig.call("POST", f"/api/sessions/{sid}/turn", {"answer": "again", "reason": "answer"})
        time.sleep(1.5)
        self.assertEqual(len(FakePushService.got), 3)

    def test_a_key_turned_down_on_screen_is_not_stored(self):
        self.rig.__exit__(None, None, None)
        from rig import Rig
        self.rig = Rig(env={"PEERLINK_TEST_ANSWER": "no"})
        self.rig.__enter__()
        pub, priv = vapid_pair()
        manager = self.paired("setup", ["manage"])
        code, out = self.app("POST", "/push/key", manager, {"publicKey": pub, "privateKey": priv, "subject": "mailto:me@example.com"})
        self.assertEqual((code, out.get("step_up")), (403, True), out)
        self.assertIsNone(self.app("GET", "/push/key", manager)[1]["publicKey"])


if __name__ == "__main__":
    unittest.main()
