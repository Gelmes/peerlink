"""Clients with scopes (docs/design-client-scopes.md): each call needs its scope; the browser is the owner; the key
holds none of your scopes; an app paired before scopes keeps what it could do."""
import json
import os
import sys
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import clientlink  # noqa: E402
from rig import Rig  # noqa: E402


class Grants(unittest.TestCase):
    def test_a_scope_brings_every_one_below_it(self):
        self.assertEqual(clientlink.grant(["manage"]), {"read", "converse", "manage"})
        self.assertEqual(clientlink.grant(["read", "owner"]), set(clientlink.SCOPES))
        self.assertEqual(clientlink.grant(["admin"]), frozenset())
        self.assertEqual(clientlink.grant(None), frozenset())

    def test_an_app_paired_before_scopes_keeps_what_it_could_do(self):
        self.assertEqual(clientlink.Clients.scopes_of({"enabled": True}), ["read", "converse", "manage"])
        self.assertEqual(clientlink.Clients.scopes_of({"scopes": []}), [])


class Scopes(unittest.TestCase):
    def setUp(self):
        self.rig = Rig().__enter__()
        self.addCleanup(self.rig.__exit__, None, None, None)

    def app(self, method, path, token, body=None):
        h = {"Content-Type": "application/json", "Host": f"127.0.0.1:{self.rig.port}", "Authorization": f"Bearer {token}"}
        req = urllib.request.Request(f"http://127.0.0.1:{self.rig.port}/api/client{path}", method=method, headers=h,
                                     data=None if body is None else json.dumps(body).encode())
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read() or b"{}")

    def pair(self, name):
        code, out = self.app("POST", "/register", "", {"name": name})
        self.assertEqual(code, 200, out)
        self.rig.user("POST", "/api/inbox", {"kind": "approval", "id": out["id"], "action": "approve"})
        return out["token"]

    def set_scopes(self, name, scopes):
        """Until pairing asks for scopes, a test narrows one in clients.json, read again on the daemon's restart."""
        path = os.path.join(self.rig.home, "clients.json")
        with open(path) as f:
            data = json.load(f)
        data["clients"][name]["scopes"] = scopes
        self.rig.stop()
        with open(path, "w") as f:
            json.dump(data, f)
        self.rig.start()

    def test_each_call_needs_its_scope(self):
        api = self.rig.agent("api")
        token = self.pair("phone")
        self.assertEqual(self.rig.user("GET", "/api/clients")["clients"][0]["scopes"], ["read", "converse", "manage"])
        self.set_scopes("phone", ["read"])
        api.register()
        self.assertEqual(self.app("GET", "/peers", token)[0], 200)
        code, out = self.app("POST", "/send", token, {"to": "api", "text": "hi"})
        self.assertEqual(code, 403)
        self.assertIn("converse", out["error"])
        self.set_scopes("phone", ["converse"])
        api.register()
        self.assertEqual(self.app("POST", "/send", token, {"to": "api", "text": "hi"})[0], 200)
        self.assertEqual(self.app("POST", f"/agents/{api.sid}/clear", token)[0], 403)
        self.assertEqual(self.app("POST", "/inbox", token, {"kind": "approval", "id": "s1", "action": "approve"})[0], 403)
        self.set_scopes("phone", ["manage"])
        api.register()
        self.assertEqual(self.app("POST", f"/agents/{api.sid}/clear", token)[0], 200)
        self.assertEqual(self.app("GET", "/nothing-here", token)[0], 404)
        audit = open(os.path.join(self.rig.home, "clients", "audit.jsonl")).read()
        self.assertIn('"code": 403', audit)

    def test_the_browser_is_the_owner_and_the_key_holds_none_of_your_scopes(self):
        self.rig.agent("api")
        # Owner: from your browser.
        self.rig.user("POST", "/api/config", {"night_guard": "22-8"})
        # The key, as an agent: refused, by the same checks.
        for path, body in (("/api/config", {"night_guard": ""}), ("/api/clean", {}), ("/api/web/send", {"to": "api", "text": "x"}),
                           ("/api/agents/reload", {}), ("/api/spaces/x/delete", {})):
            code, _ = self.rig.call("POST", path, body)
            self.assertEqual(code, 403, path)


if __name__ == "__main__":
    unittest.main()
