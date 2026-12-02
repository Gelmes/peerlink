"""The https proxy's listener (proxy_port, for Tailscale serve): everything arriving on it is another machine's,
whatever its Host says, and an app there is known by the address the proxy forwards.
Run: python3 -m unittest discover -s plugin/daemon -p test_proxy.py"""
import http.client
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from rig import Rig, free_port  # noqa: E402


class ProxyTest(unittest.TestCase):
    def setUp(self):
        self.proxy = free_port()
        self.rig = Rig(config={"proxy_port": self.proxy})
        self.rig.__enter__()
        self.addCleanup(self.rig.__exit__, None, None, None)

    def via(self, method, path, body=None, token=None, fwd="100.64.0.7", host=None, origin=None):
        """A request as Tailscale serve passes it on: from 127.0.0.1, with the phone's address forwarded."""
        conn = http.client.HTTPConnection("127.0.0.1", self.proxy, timeout=10)
        h = {"Host": host or "pc.tail1234.ts.net:7899", "Content-Type": "application/json",
             **({"X-Forwarded-For": fwd} if fwd else {}), **({"Authorization": f"Bearer {token}"} if token else {}),
             **({"Origin": origin} if origin else {})}
        conn.request(method, path, body=None if body is None else json.dumps(body), headers=h)
        r = conn.getresponse()
        try:
            raw = r.read() or b"{}"
            out = json.loads(raw) if r.getheader("Content-Type", "").startswith("application/json") else raw.decode()
            return r.status, out, dict(r.getheaders())
        finally:
            conn.close()

    def invite(self):
        return self.rig.user("POST", "/api/clients/invites", {"scopes": ["manage"]})["invite"]

    def test_through_the_proxy_nothing_is_local_even_with_a_loopback_host(self):
        for host in (None, f"127.0.0.1:{self.rig.port}"):
            code, out, _ = self.via("POST", "/api/client/register", {"name": "phone"}, host=host)
            self.assertEqual(code, 403, out)  # another machine pairs only by invite
            self.assertEqual(self.via("GET", "/api/health", host=host)[0], 403)
            self.assertEqual(self.via("GET", "/api/config", host=host)[0], 403)
        self.assertEqual(self.rig.user("GET", "/api/clients")["pending"], [])

    def test_an_invite_pairs_through_it_and_the_app_is_held_to_its_forwarded_address(self):
        code, out, _ = self.via("POST", "/api/client/register", {"name": "phone", "invite": self.invite()})
        self.assertEqual((code, out.get("status")), (200, "active"), out)
        token = out["token"]
        self.assertEqual(self.via("GET", "/api/client/me", token=token)[1]["status"], "active")
        self.assertEqual(self.rig.user("GET", "/api/clients")["clients"][0]["ip"], "100.64.0.7")
        self.assertEqual(self.via("GET", "/api/client/inbox", token=token, fwd="100.64.0.9")[0], 403)
        self.assertEqual(self.via("GET", "/api/client/inbox", token=token, fwd=None)[0], 403)

    def test_a_page_elsewhere_pairs_by_invite_and_then_reads_with_its_token(self):
        origin = "https://pc.tail1234.ts.net"
        code, _, h = self.via("OPTIONS", "/api/client/register", origin=origin)
        self.assertEqual((code, h.get("Access-Control-Allow-Origin")), (204, origin))
        code, out, h = self.via("POST", "/api/client/register", {"name": "phone", "invite": self.invite(), "origin": origin}, origin=origin)
        self.assertEqual((code, h.get("Access-Control-Allow-Origin")), (200, origin), out)
        self.assertNotIn("Access-Control-Allow-Credentials", h)
        code, _, h = self.via("OPTIONS", "/api/client/inbox", origin=origin)
        self.assertEqual((code, h.get("Access-Control-Allow-Origin")), (204, origin))
        code, _, h = self.via("GET", "/api/client/inbox", token=out["token"], origin=origin)
        self.assertEqual((code, h.get("Access-Control-Allow-Origin")), (200, origin))
        # Another page gets no answer it can read.
        self.assertEqual(self.via("OPTIONS", "/api/client/inbox", origin="https://evil.example")[0], 403)
        # On the daemon's own port, a pairing from a page elsewhere is still refused its answer.
        conn = http.client.HTTPConnection("127.0.0.1", self.rig.port, timeout=10)
        conn.request("OPTIONS", "/api/client/register", headers={"Host": f"127.0.0.1:{self.rig.port}", "Origin": "https://evil.example"})
        self.assertEqual(conn.getresponse().status, 403)
        conn.close()

    def test_an_invite_link_opened_through_it_shows_its_https_address(self):
        # Where invites point is yours: an agent's key doesn't move it.
        self.assertEqual(self.rig.call("POST", "/api/config", {"serve_https_url": "https://evil.example"})[0], 403)
        self.assertEqual(self.rig.call("POST", "/api/config", {"proxy_port": 1234})[0], 403)
        inv = self.invite()
        self.rig.user("POST", "/api/config", {"serve_https_url": "https://pc.tail1234.ts.net:7899"})
        code, page, _ = self.via("GET", f"/pair?invite={inv}&host=pc")
        self.assertEqual(code, 200)
        self.assertIn("https://pc.tail1234.ts.net:7899/pair?invite=", page)


if __name__ == "__main__":
    unittest.main()
