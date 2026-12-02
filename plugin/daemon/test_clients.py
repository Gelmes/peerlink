"""Paired apps (clientlink.py): an app on this machine pairs once, you approve it in the browser, and it then acts for
you through /api/client/* with its own token. Each test runs the real daemon (rig.py).
Run: python3 -m unittest discover -s plugin/daemon"""
import json
import http.client
import os
import sys
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from rig import Rig  # noqa: E402


class ClientTest(unittest.TestCase):
    def setUp(self):
        self.rig = Rig()
        self.rig.__enter__()
        self.addCleanup(self.rig.__exit__, None, None, None)

    def app(self, method, path, token=None, body=None, headers=None):
        h = {"Host": f"127.0.0.1:{self.rig.port}", "Content-Type": "application/json", **(headers or {})}
        if token:
            h["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(f"http://127.0.0.1:{self.rig.port}/api/client{path}", method=method, headers=h,
                                     data=None if body is None else json.dumps(body).encode())
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read() or b"{}")

    def pair(self, name="phone"):
        code, out = self.app("POST", "/register", body={"name": name})
        self.assertEqual(code, 200, out)
        item = next(i for i in self.rig.user("GET", "/api/inbox")["items"] if i["id"] == out["id"])
        self.assertIn(out["code"], item["title"])
        self.rig.user("POST", "/api/inbox", {"kind": "approval", "id": out["id"], "action": "approve"})
        return out["token"]

    def feed(self, token, after=""):
        code, out = self.app("GET", "/messages" + (f"?after={after}" if after else ""), token)
        self.assertEqual(code, 200, out)
        return out

    def audit(self):
        with open(os.path.join(self.rig.home, "clients", "audit.jsonl")) as f:
            return [json.loads(x) for x in f]

    def test_a_token_works_only_after_you_approve_the_pairing_in_the_browser(self):
        code, out = self.app("POST", "/register", body={"name": "phone"})
        self.assertEqual(code, 200, out)
        token = out["token"]
        me = self.app("GET", "/me", token)[1]
        self.assertEqual({k: me.get(k) for k in ("name", "status", "code")}, {"name": "phone", "status": "pending", "code": out["code"]})
        # The machine it paired with, so an app on several machines can label each.
        health = self.rig.call("GET", "/api/health")[1]
        self.assertEqual((me["host"], me["version"]), (health["host"], health["version"]))
        self.assertEqual(self.app("GET", "/inbox", token)[0], 403)
        # An agent with the key can't approve it: the Inbox is answered from the browser.
        self.assertEqual(self.rig.call("POST", "/api/inbox", {"kind": "approval", "id": out["id"], "action": "approve"})[0], 403)
        self.rig.user("POST", "/api/inbox", {"kind": "approval", "id": out["id"], "action": "approve"})
        self.assertEqual(self.app("GET", "/me", token)[1]["status"], "active")
        self.assertEqual(self.app("GET", "/inbox", token)[0], 200)
        # The token itself is never kept, nor written to the audit log.
        with open(os.path.join(self.rig.home, "clients.json")) as f:
            self.assertNotIn(token, f.read())
        with open(os.path.join(self.rig.home, "clients", "audit.jsonl")) as f:
            self.assertNotIn(token, f.read())

    def test_without_a_known_token_nothing_is_served(self):
        self.assertEqual(self.app("GET", "/inbox")[0], 401)
        self.assertEqual(self.app("GET", "/inbox", "plc_nope")[0], 401)
        # The key isn't a client token either.
        self.assertEqual(self.app("GET", "/inbox", self.rig.key)[0], 401)

    def test_a_paired_app_cannot_approve_another_pairing_and_does_not_see_it(self):
        token = self.pair("phone")
        _, other = self.app("POST", "/register", body={"name": "tablet"})
        _, inbox = self.app("GET", "/inbox", token)
        self.assertNotIn(other["id"], [i["id"] for i in inbox["items"]])
        code, out = self.app("POST", "/inbox", token, {"kind": "approval", "id": other["id"], "action": "approve"})
        self.assertEqual(code, 403, out)
        self.assertEqual(self.app("GET", "/me", other["token"])[1]["status"], "pending")

    def test_every_message_to_you_comes_with_whether_it_needs_an_answer(self):
        token = self.pair()
        a = self.rig.agent("builder")
        fyi = a.send(to="user", text="Build finished.")["id"]
        ask = a.send(to="user", text="Ship it?", expects_reply=True, options=["Ship", "Hold"])["id"]
        task = a.send(to="user", text="Plug in the board", kind="task")
        out = self.feed(token)
        by = {m["id"]: m for m in out["messages"]}
        self.assertEqual((by[fyi]["kind"], by[fyi]["needs_answer"], by[fyi]["state"]), ("info", False, "unread"))
        self.assertEqual((by[ask]["kind"], by[ask]["needs_answer"], by[ask]["state"]), ("question", True, "open"))
        self.assertEqual(by[ask]["options"], ["Ship", "Hold"])
        self.assertEqual((by[task["id"]]["kind"], by[task["id"]]["task"], by[task["id"]]["needs_answer"]), ("task", task["task"], True))
        self.assertEqual(set(out["waiting"]), {ask, task["id"]})
        # Only what came after a cursor
        later = a.send(to="user", text="One more thing.")["id"]
        self.assertEqual([m["id"] for m in self.feed(token, after=out["cursor"])["messages"]], [later])

        # Answering the question in your name: it reaches the agent and the feed shows it answered.
        code, res = self.app("POST", "/inbox", token, {"kind": "question", "id": ask, "action": "reply", "text": "Ship"})
        self.assertEqual(code, 200, res)
        got = a.expect("Ship")
        self.assertEqual(got["from_name"].split(" (")[1], "phone)")
        m = next(x for x in self.feed(token)["messages"] if x["id"] == ask)
        self.assertEqual((m["needs_answer"], m["state"], m["answer"]), (False, "answered", res["id"]))

        # An FYI read, then dismissed
        self.assertEqual(self.app("POST", f"/messages/{fyi}/read", token)[0], 200)
        self.assertEqual(next(x for x in self.feed(token)["messages"] if x["id"] == fyi)["state"], "read")
        self.assertEqual(self.app("POST", f"/messages/{fyi}/dismiss", token)[0], 200)
        self.assertEqual(next(x for x in self.feed(token)["messages"] if x["id"] == fyi)["state"], "dismissed")

        # The task, done from the app
        self.assertEqual(self.app("POST", "/inbox", token, {"kind": "task", "id": task["task"], "action": "done", "text": "plugged"})[0], 200)
        m = next(x for x in self.feed(token)["messages"] if x["id"] == task["id"])
        self.assertEqual((m["needs_answer"], m["state"]), (False, "done"))

        calls = [e.get("call") for e in self.audit() if e.get("client") == "phone"]
        self.assertIn(f"inbox question {ask} reply", calls)
        self.assertIn(f"message {fyi} read", calls)
        self.assertFalse(any("Ship" in json.dumps(e) for e in self.audit()), "no message text in the audit log")

    def test_an_app_sends_in_your_name_and_approves_what_waits_on_you(self):
        token = self.pair()
        a = self.rig.agent("builder")
        code, out = self.app("POST", "/send", token, {"to": "builder", "text": "hello from the phone"})
        self.assertEqual(code, 200, out)
        self.assertEqual(a.expect("hello from the phone")["from_name"], f"{self.app('GET', '/inbox', token)[1]['user']} (phone)")
        code, rule = a.call("POST", "/api/rules", {"space": "*", "text": "Commit daily"})
        self.assertEqual(code, 200, rule)
        rid = rule.get("rule", rule).get("id")
        code, res = self.app("POST", "/inbox", token, {"kind": "approval", "id": rid, "action": "approve"})
        self.assertEqual(code, 200, res)

    def test_an_app_edits_an_agent_as_the_agents_page_does(self):
        token = self.pair()
        a = self.rig.agent("builder")
        b = self.rig.agent("tester")
        peer = lambda n: next(p for p in self.app("GET", "/peers", token)[1]["peers"] if p["name"] == n)
        # Rename, role and mute; auto-approve stays in the browser.
        code, out = self.app("POST", f"/agents/{a.sid}/config", token, {"nickname": "Bob", "role": "Builds things", "muted": True})
        self.assertEqual(code, 200, out)
        self.assertEqual((peer("Bob")["role"], out["sessions"][a.sid]["muted"]), ("Builds things", True))
        self.assertEqual(self.app("POST", f"/agents/{a.sid}/config", token, {"auto_approve": True})[0], 400)
        # A space, by agent id too; then the spaces list has it, and its lead once set.
        aid = peer("Bob")["agent"]
        code, out = self.app("POST", f"/agents/{aid}/space", token, {"space": "crew"})
        self.assertEqual((code, out.get("space")), (200, "crew"), out)
        self.assertEqual(self.app("POST", f"/agents/{b.sid}/space", token, {"space": "crew"})[0], 200)
        code, out = self.app("POST", "/spaces/crew/lead", token, {"id": b.sid})
        self.assertEqual(code, 200, out)
        crew = next(x for x in self.app("GET", "/spaces", token)[1]["spaces"] if x["name"] == "crew")
        self.assertEqual((crew["agents"], crew["lead"]["name"]), (2, "tester"))
        self.assertEqual(self.app("POST", "/spaces/crew/lead", token, {"id": ""})[0], 200)
        self.assertIsNone(next(x for x in self.app("GET", "/spaces", token)[1]["spaces"] if x["name"] == "crew")["lead"])
        # Back to the folder's space, and clear.
        self.assertEqual(self.app("POST", f"/agents/{a.sid}/space", token, {"space": ""})[0], 200)
        code, out = self.app("POST", f"/agents/{a.sid}/clear", token, {})
        self.assertEqual(code, 200, out)
        self.assertEqual(self.app("POST", "/agents/nobody/clear", token, {})[0], 404)
        calls = [e["call"] for e in self.audit() if e.get("call")]
        for c in (f"agent {a.sid} config muted,nickname,role", f"agent {aid} space crew", f"space crew lead {b.sid}",
                  "space crew lead cleared", f"agent {a.sid} clear"):
            self.assertIn(c, calls)

    def test_an_app_switched_off_or_removed_stops_at_once(self):
        token = self.pair()
        # The key may switch one off, never on.
        self.assertEqual(self.rig.call("PUT", "/api/clients/phone", {"enabled": False})[0], 200)
        self.assertEqual(self.app("GET", "/inbox", token)[0], 403)
        self.assertEqual(self.app("GET", "/me", token)[1]["status"], "off")
        self.assertEqual(self.rig.call("PUT", "/api/clients/phone", {"enabled": True})[0], 403)
        self.rig.user("PUT", "/api/clients/phone", {"enabled": True})
        self.assertEqual(self.app("GET", "/inbox", token)[0], 200)
        self.rig.user("DELETE", "/api/clients/phone")
        self.assertEqual(self.app("GET", "/inbox", token)[0], 401)
        self.assertEqual([e["admin"] for e in self.audit() if e.get("admin")], ["register", "approve", "off", "on", "remove"])

    def test_an_app_reaches_the_daemon_through_a_tunnel_on_another_local_port(self):
        # An SSH forward 7900 -> the daemon arrives from 127.0.0.1 with Host 127.0.0.1:7900.
        tunnel = {"Host": "127.0.0.1:7900"}
        code, out = self.app("POST", "/register", body={"name": "laptop"}, headers=tunnel)
        self.assertEqual(code, 200, out)
        self.assertEqual(self.app("GET", "/me", out["token"], headers={"Host": "localhost:7900"})[1]["status"], "pending")
        # A page that rebinds its DNS to 127.0.0.1 sends its own name, and is still refused.
        self.assertEqual(self.app("POST", "/register", body={"name": "evil"}, headers={"Host": "evil.example:7900"})[0], 403)
        self.assertEqual(self.app("POST", "/register", body={"name": "evil"}, headers={"Host": "127.0.0.1.evil.example"})[0], 403)

    def test_another_machine_reaches_client_routes_only_from_a_network_you_listed(self):
        # The setting is yours: an agent's key can't open it, and what isn't a network is refused.
        self.assertEqual(self.rig.call("POST", "/api/config", {"client_remote_nets": "0.0.0.0/0"})[0], 403)
        self.assertEqual(self.rig.call("POST", "/api/config", {"client_remote_nets": "100.64.0.0/10, nope"}, user=True)[0], 400)
        token = self.pair("phone")
        # Another machine, as the daemon sees it: a caller whose address isn't 127.0.0.1. Coming from 127.0.0.2 keeps
        # the rig on 127.0.0.1 (no firewall prompt); a system that can't use that address (macOS) skips.
        ip = "127.0.0.2"

        def remote(path, tok=token):
            conn = http.client.HTTPConnection("127.0.0.1", self.rig.port, timeout=10, source_address=(ip, 0))
            try:
                conn.request("GET", path, headers={"Host": f"tower.example:{self.rig.port}",
                                                   **({"Authorization": f"Bearer {tok}"} if tok else {})})
            except OSError:
                self.skipTest(f"can't connect from {ip} here")
            r = conn.getresponse()
            try:
                return r.status, json.loads(r.read() or b"{}")
            finally:
                conn.close()

        self.assertEqual(remote("/api/client/me")[0], 403)  # not listed yet
        self.rig.user("POST", "/api/config", {"client_remote_nets": f"{ip}/32"})
        code, me = remote("/api/client/me")
        self.assertEqual((code, me.get("status")), (200, "active"), me)
        self.assertEqual(remote("/api/client/inbox")[0], 200)
        self.assertEqual(remote("/api/client/inbox", "plc_nope")[0], 401)
        # Only the client routes: the rest of the API, and the health check, stay this machine's.
        self.assertEqual(remote("/api/health", None)[0], 403)
        self.assertEqual(remote("/api/config", None)[0], 403)

    def test_pairings_survive_a_restart(self):
        token = self.pair()
        self.rig.restart()
        self.assertEqual(self.app("GET", "/me", token)[1]["status"], "active")

    def test_the_stream_sends_each_new_message_and_each_change(self):
        token = self.pair()
        a = self.rig.agent("builder")
        req = urllib.request.Request(f"http://127.0.0.1:{self.rig.port}/api/client/stream", headers={
            "Host": f"127.0.0.1:{self.rig.port}", "Authorization": f"Bearer {token}"})
        r = urllib.request.urlopen(req, timeout=10)
        self.addCleanup(r.close)

        def next_event(kind):
            ev = {}
            while True:
                line = r.readline().decode().rstrip("\n")
                if line.startswith(("event:", "id:", "data:")):
                    k, _, v = line.partition(": ")
                    ev[k.rstrip(":")] = v
                elif not line and ev:
                    if ev.get("event") == kind:
                        return ev["id"] if "id" in ev else None, json.loads(ev["data"])
                    ev = {}

        next_event("inbox")  # the Inbox as it is, first
        ask = a.send(to="user", text="Ready?", expects_reply=True)["id"]
        eid, m = next_event("message")
        self.assertEqual((eid, m["id"], m["needs_answer"]), (ask, ask, True))
        self.rig.user("POST", "/api/inbox", {"kind": "question", "id": ask, "action": "reply", "text": "yes"})
        _, m = next_event("update")
        self.assertEqual((m["id"], m["state"]), (ask, "answered"))

    def test_a_pairing_asks_for_scopes_and_the_inbox_shows_them_and_where_it_came_from(self):
        self.assertEqual(self.app("POST", "/register", body={"name": "x", "scopes": ["root"]})[0], 400)
        code, out = self.app("POST", "/register", body={"name": "viewer", "scopes": ["read"]})
        self.assertEqual((code, out["scopes"]), (200, ["read"]), out)
        self.assertEqual(self.app("GET", "/me", out["token"])[1]["scopes"], ["read"])
        item = next(i for i in self.rig.user("GET", "/api/inbox")["items"] if i["id"] == out["id"])
        self.assertEqual((item["scopes"], item["local"], item["code"]), (["read"], True, out["code"]))
        self.assertIn("read access", item["title"])
        self.assertIn("from this machine", item["text"])
        # You may give less than it asked for, never more.
        code, err = self.rig.call("POST", "/api/inbox", {"kind": "approval", "id": out["id"], "action": "approve",
                                                         "scopes": ["manage"]}, user=True)
        self.assertEqual(code, 400, err)
        self.rig.user("POST", "/api/inbox", {"kind": "approval", "id": out["id"], "action": "approve"})
        self.assertEqual(self.app("GET", "/me", out["token"])[1]["scopes"], ["read"])
        self.assertEqual(self.app("GET", "/inbox", out["token"])[0], 200)
        code, err = self.app("POST", "/send", out["token"], {"to": "nobody", "text": "hi"})
        self.assertEqual(code, 403, err)
        # Asking for nothing in particular gets what an app could always do; narrowed at approval.
        _, dflt = self.app("POST", "/register", body={"name": "phone"})
        self.assertEqual(dflt["scopes"], ["read", "converse", "manage"])
        self.rig.user("POST", "/api/inbox", {"kind": "approval", "id": dflt["id"], "action": "approve", "scopes": ["converse"]})
        self.assertEqual(self.app("GET", "/me", dflt["token"])[1]["scopes"], ["read", "converse"])
        self.assertEqual([e.get("scopes") for e in self.audit() if e.get("admin") == "approve"], [["read"], ["read", "converse"]])

    def test_less_access_is_free_more_is_yours(self):
        token = self.pair("phone")
        # The key may narrow (it only takes authority away) but not widen.
        code, out = self.rig.call("PUT", "/api/clients/phone", {"scopes": ["read"]})
        self.assertEqual(code, 200, out)
        self.assertEqual(self.app("GET", "/me", token)[1]["scopes"], ["read"])
        self.assertEqual(self.rig.call("PUT", "/api/clients/phone", {"scopes": ["manage"]})[0], 403)
        code, out = self.rig.call("PUT", "/api/clients/phone", {"scopes": ["manage"]}, user=True)
        self.assertEqual(code, 200, out)
        self.assertEqual(self.app("GET", "/me", token)[1]["scopes"], ["read", "converse", "manage"])


class InviteTest(unittest.TestCase):
    """An invite you make in the web UI pairs one app at once, from this machine or another, with no Inbox step."""

    setUp = ClientTest.setUp
    app = ClientTest.app

    def invite(self, scopes=("manage",)):
        return self.rig.user("POST", "/api/clients/invites", {"scopes": list(scopes)})

    def remote(self, method, path, token=None, body=None, ip="127.0.0.2"):
        # Another machine, as the daemon sees it: a caller whose address isn't 127.0.0.1 (see ClientTest).
        conn = http.client.HTTPConnection("127.0.0.1", self.rig.port, timeout=10, source_address=(ip, 0))
        try:
            conn.request(method, path, body=None if body is None else json.dumps(body),
                         headers={"Host": f"tower.example:{self.rig.port}", "Content-Type": "application/json",
                                  **({"Authorization": f"Bearer {token}"} if token else {})})
        except OSError:
            self.skipTest(f"can't connect from {ip} here")
        r = conn.getresponse()
        try:
            raw = r.read() or b"{}"
            return r.status, json.loads(raw) if r.getheader("Content-Type", "").startswith("application/json") else raw.decode()
        finally:
            conn.close()

    def test_an_invite_pairs_an_app_at_once_and_only_once(self):
        inv = self.invite(["converse"])
        self.assertTrue(inv["invite"].startswith("pli_"))
        self.assertEqual((inv["scopes"], inv["port"]), (["read", "converse"], self.rig.port))
        self.assertIn("listening", inv)
        self.assertEqual([i["id"] for i in self.rig.user("GET", "/api/clients")["invites"]], [inv["id"]])
        # It asks for more than the invite gives, and gets what the invite gives.
        code, out = self.app("POST", "/register", body={"name": "phone", "invite": inv["invite"], "scopes": ["manage"]})
        self.assertEqual((code, out["status"], out["scopes"]), (200, "active", ["read", "converse"]), out)
        self.assertEqual(self.app("GET", "/inbox", out["token"])[0], 200)
        self.assertEqual(self.rig.user("GET", "/api/inbox")["items"], [])  # nothing waited for you
        # Used up: a second app with it is turned away, and the invite is gone from the list.
        self.assertEqual(self.app("POST", "/register", body={"name": "other", "invite": inv["invite"]})[0], 403)
        self.assertEqual(self.rig.user("GET", "/api/clients")["invites"], [])
        # Neither secret is kept.
        with open(os.path.join(self.rig.home, "clients.json")) as f:
            kept = f.read()
        self.assertNotIn(inv["invite"], kept)
        self.assertNotIn(out["token"], kept)

    def test_only_you_make_an_invite_and_it_never_gives_owner(self):
        self.assertEqual(self.rig.call("POST", "/api/clients/invites", {"scopes": ["read"]})[0], 403)  # an agent's key
        self.assertEqual(self.rig.call("POST", "/api/clients/invites", {"scopes": ["owner"]}, user=True)[0], 400)
        # An app below owner can't make one either.
        inv = self.invite(["manage"])
        tok = self.app("POST", "/register", body={"name": "phone", "invite": inv["invite"]})[1]["token"]
        h = {"Host": f"127.0.0.1:{self.rig.port}", "Authorization": f"Bearer {tok}", "Content-Type": "application/json"}
        conn = http.client.HTTPConnection("127.0.0.1", self.rig.port, timeout=10)
        conn.request("POST", "/api/clients/invites", body="{}", headers=h)
        self.assertEqual(conn.getresponse().status, 403)
        conn.close()

    def test_an_invite_link_opened_in_a_browser_says_where_it_goes_and_pairs_nothing(self):
        inv = self.invite()
        # A phone's camera opens what it scans, from another machine: a page, not the API.
        code, _ = self.remote("GET", f"/pair?invite={inv['invite']}&host=tower")
        self.assertEqual(code, 200)
        conn = http.client.HTTPConnection("127.0.0.1", self.rig.port, timeout=10)
        conn.request("GET", f"/pair?invite={inv['invite']}&host=<b>x</b>", headers={"Host": f"127.0.0.1:{self.rig.port}"})
        r = conn.getresponse()
        page = r.read().decode()
        conn.close()
        self.assertEqual(r.status, 200)
        self.assertIn(inv["invite"], page)
        self.assertNotIn("<b>x</b>", page.split("Pair an app", 1)[1].split("value=", 1)[1])  # shown back escaped
        self.assertEqual([i["id"] for i in self.rig.user("GET", "/api/clients")["invites"]], [inv["id"]])  # still open
        conn = http.client.HTTPConnection("127.0.0.1", self.rig.port, timeout=10)
        conn.request("GET", "/pair?invite=nope", headers={"Host": f"127.0.0.1:{self.rig.port}"})
        self.assertEqual(conn.getresponse().status, 404)
        conn.close()

    def test_a_revoked_invite_pairs_nothing(self):
        inv = self.invite()
        self.rig.user("DELETE", f"/api/clients/invites/{inv['id']}")
        self.assertEqual(self.app("POST", "/register", body={"name": "phone", "invite": inv["invite"]})[0], 403)
        self.assertEqual(self.app("POST", "/register", body={"name": "phone", "invite": "pli_nope"})[0], 403)

    def test_another_machine_pairs_by_invite_and_calls_only_from_where_it_paired(self):
        # Without an invite or a listed network, another machine can't even ask to pair.
        self.assertEqual(self.remote("POST", "/api/client/register", body={"name": "laptop"})[0], 403)
        self.assertEqual(self.rig.user("GET", "/api/clients")["pending"], [])
        inv = self.invite()
        code, out = self.remote("POST", "/api/client/register", body={"name": "laptop", "invite": inv["invite"]})
        self.assertEqual((code, out.get("status")), (200, "active"), out)
        token = out["token"]
        self.assertEqual(self.remote("GET", "/api/client/me", token)[1]["status"], "active")
        self.assertEqual(self.remote("GET", "/api/client/inbox", token)[0], 200)
        self.assertEqual(self.rig.user("GET", "/api/clients")["clients"][0]["ip"], "127.0.0.2")
        # The same token from another address is refused, and the rest of the API stays this machine's.
        self.assertEqual(self.remote("GET", "/api/client/inbox", token, ip="127.0.0.3")[0], 403)
        self.assertEqual(self.remote("GET", "/api/health")[0], 403)
        self.assertEqual(self.remote("GET", "/api/config", token)[0], 403)
        # Its token refreshes from where it paired, and the new one keeps working there.
        code, ref = self.remote("POST", "/api/client/refresh", token)
        self.assertEqual(code, 200, ref)
        self.assertEqual(self.remote("GET", "/api/client/me", ref["token"])[1]["status"], "active")
        # Switched off, it's shut out.
        self.rig.user("PUT", "/api/clients/laptop", {"enabled": False})
        self.assertEqual(self.remote("GET", "/api/client/me", ref["token"])[0], 403)


class StartTest(unittest.TestCase):
    """You start an agent yourself, from the web UI or an app with manage: it starts at once, in the space you name.
    An app's start waits for Allow on this machine's screen (yes here, standing in for you)."""
    answer = "yes"

    def setUp(self):
        self.rig = Rig(env={"PEERLINK_TEST_ANSWER": self.answer})
        self.rig.__enter__()
        self.addCleanup(self.rig.__exit__, None, None, None)

    app = ClientTest.app
    remote = InviteTest.remote

    def paired(self, scopes):
        inv = self.rig.user("POST", "/api/clients/invites", {"scopes": scopes})
        return self.app("POST", "/register", body={"name": f"app-{scopes[0]}", "invite": inv["invite"]})[1]["token"]

    def launched(self):
        path = os.path.join(self.rig.home, "launched.jsonl")
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return [json.loads(x) for x in f if x.strip()]

    def test_an_app_with_manage_starts_an_agent_in_a_space_and_its_first_prompt_comes_from_you(self):
        from rig import Agent
        token = self.paired(["manage"])
        folder = self.rig.folder("lab")
        code, out = self.app("POST", "/agents/start", token, {"dir": folder, "name": "lab", "space": "bench", "role": "Bench work",
                                                             "first_prompt": "Check the bench.", "model": "sonnet"})
        self.assertEqual((code, out.get("status")), (200, "started"), out)
        self.assertEqual([(x["dir"], x["args"]) for x in self.launched()], [(folder, ["--model", "sonnet"])])
        # A second tap while it hasn't joined yet starts nothing more.
        self.assertEqual(self.app("POST", "/agents/start", token, {"dir": folder})[0], 409)
        agent = Agent(self.rig, "lab", folder)
        agent.register()
        self.rig.agents.append(agent)
        msg = agent.expect("Check the bench.")
        self.assertEqual(msg["from"], "user")
        peers = self.rig.call("GET", "/api/peers", user=True)[1]["peers"]
        mine = next(p for p in peers if p["id"] == agent.sid)
        self.assertEqual((mine.get("space"), mine.get("name")), ("bench", "lab"))

    def test_without_a_first_prompt_it_just_starts_and_the_main_route_does_the_same(self):
        folder = self.rig.folder("quiet")
        out = self.rig.user("POST", "/api/agents/start", {"dir": folder})
        self.assertEqual(out["status"], "started", out)
        self.assertEqual(len(self.launched()), 1)

    def test_only_you_and_apps_with_manage_start_one(self):
        folder = self.rig.folder("lab")
        # An agent holding the key asks with request_spawn instead.
        self.assertEqual(self.rig.call("POST", "/api/agents/start", {"dir": folder})[0], 403)
        reader = self.paired(["converse"])
        self.assertEqual(self.app("POST", "/agents/start", reader, {"dir": folder})[0], 403)
        self.assertEqual(self.app("POST", "/agents/start", self.paired(["manage"]), {"dir": folder + "-missing"})[0], 400)
        self.assertEqual(self.app("POST", "/agents/start", self.paired(["read"]), {"dir": folder})[0], 403)
        self.assertEqual(self.launched(), [])

    def test_the_folder_list_names_where_agents_ran_and_the_projects_beside_them(self):
        a = self.rig.agent("alpha")
        beside = self.rig.folder("beta")
        token = self.paired(["read"])
        code, out = self.app("GET", "/agents/folders", token)
        self.assertEqual(code, 200, out)
        dirs = {f["dir"]: f for f in out["folders"]}
        self.assertEqual(dirs[a.cwd]["running"], 1)
        self.assertIn(beside, dirs)
        self.assertEqual(self.rig.user("GET", "/api/agents/folders")["folders"][0]["dir"], a.cwd)

    def test_an_app_on_another_machine_starts_one_through_its_client_routes(self):
        inv = self.rig.user("POST", "/api/clients/invites", {"scopes": ["manage"]})
        code, out = self.remote("POST", "/api/client/register", body={"name": "laptop", "invite": inv["invite"]})
        self.assertEqual(code, 200, out)
        folder = self.rig.folder("remote-lab")
        code, out = self.remote("POST", "/api/client/agents/start", out["token"], {"dir": folder})
        self.assertEqual((code, out.get("status")), (200, "started"), out)


class StartRefusedTest(StartTest):
    """No on screen: an app starts nothing, and your browser, never asked, still does."""
    answer = "no"

    def test_an_app_starts_nothing_without_allow_on_screen(self):
        folder = self.rig.folder("lab")
        token = self.paired(["manage"])
        for code, out in (self.app("POST", "/agents/start", token, {"dir": folder}),
                          self.app_main("POST", "/api/agents/start", token, {"dir": folder})):
            self.assertEqual((code, out.get("step_up")), (403, True), out)
        self.assertEqual(self.launched(), [])
        self.assertEqual(self.rig.user("POST", "/api/agents/start", {"dir": folder})["status"], "started")

    def app_main(self, method, path, token, body):
        conn = http.client.HTTPConnection("127.0.0.1", self.rig.port, timeout=10)
        conn.request(method, path, body=json.dumps(body), headers={"Host": f"127.0.0.1:{self.rig.port}", "Content-Type": "application/json",
                                                                   "Authorization": f"Bearer {token}"})
        r = conn.getresponse()
        try:
            return r.status, json.loads(r.read() or b"{}")
        finally:
            conn.close()

    def test_switched_off_in_settings_an_app_starts_one_without_asking(self):
        folder = self.rig.folder("lab")
        token = self.paired(["manage"])
        # Only you switch it off: not an agent's key, nor an app below owner.
        self.assertEqual(self.rig.call("POST", "/api/config", {"app_start_asks": False})[0], 403)
        self.assertEqual(self.app_main("POST", "/api/config", token, {"app_start_asks": False})[0], 403)
        self.assertIs(self.app("GET", "/me", token)[1]["app_start_asks"], True)
        self.rig.user("POST", "/api/config", {"app_start_asks": False})
        self.assertIs(self.app("GET", "/me", token)[1]["app_start_asks"], False)
        code, out = self.app("POST", "/agents/start", token, {"dir": folder})
        self.assertEqual((code, out.get("status")), (200, "started"), out)

    # The yes-only cases of StartTest don't hold here.
    test_an_app_with_manage_starts_an_agent_in_a_space_and_its_first_prompt_comes_from_you = None
    test_an_app_on_another_machine_starts_one_through_its_client_routes = None


class OwnerRig(unittest.TestCase):
    """A rig whose on-screen questions get a canned answer, standing in for you."""

    def rig_answering(self, answer):
        rig = Rig(env={"PEERLINK_TEST_ANSWER": answer})
        rig.__enter__()
        self.addCleanup(rig.__exit__, None, None, None)
        self.rig = rig
        return rig

    app = ClientTest.app

    def status(self, token, want, timeout=5):
        end = time.time() + timeout
        while True:
            me = self.app("GET", "/me", token)[1]
            if me["status"] == want or time.time() > end:
                return me
            time.sleep(0.1)

    def register(self, name, scopes):
        code, out = self.app("POST", "/register", body={"name": name, "scopes": scopes})
        self.assertEqual(code, 200, out)
        return out



class OwnerPairingTest(OwnerRig):
    """Owner is granted only with a yes on this machine's screen."""

    def test_owner_takes_effect_only_after_allow_on_screen(self):
        rig = self.rig_answering("no")
        out = self.register("gui", ["owner"])
        code, r = rig.call("POST", "/api/inbox", {"kind": "approval", "id": out["id"], "action": "approve"}, user=True)
        self.assertEqual((code, r.get("asked")), (202, True), r)
        time.sleep(1)
        self.assertEqual(self.app("GET", "/me", out["token"])[1]["status"], "pending")
        # Granting owner later to a paired app asks the same way, and a no leaves it as it was.
        token = ClientTest.pair(self, "phone")
        code, r = rig.call("PUT", "/api/clients/phone", {"scopes": ["owner"]}, user=True)
        self.assertEqual(code, 202, r)
        time.sleep(1)
        self.assertEqual(self.app("GET", "/me", token)[1]["scopes"], ["read", "converse", "manage"])

    def test_an_owner_app_pairs_others_and_owner_still_asks_on_screen(self):
        rig = self.rig_answering("yes")
        gui = self.register("gui", ["owner"])
        self.assertEqual(rig.call("POST", "/api/inbox", {"kind": "approval", "id": gui["id"], "action": "approve"}, user=True)[0], 202)
        me = self.status(gui["token"], "active")
        self.assertEqual(me["scopes"], ["read", "converse", "manage", "drive", "owner"])
        # An owner app sees pairing requests and answers them; a manage one doesn't (see the test above).
        phone = self.register("phone", ["manage"])
        items = self.app("GET", "/inbox", gui["token"])[1]["items"]
        self.assertIn(phone["id"], [i["id"] for i in items])
        code, r = self.app("POST", "/inbox", gui["token"], {"kind": "approval", "id": phone["id"], "action": "approve"})
        self.assertEqual(code, 200, r)
        self.assertEqual(self.app("GET", "/me", phone["token"])[1]["status"], "active")
        # Owner for another app, even from an owner app, still asks on screen.
        other = self.register("other", ["owner"])
        code, r = self.app("POST", "/inbox", gui["token"], {"kind": "approval", "id": other["id"], "action": "approve"})
        self.assertEqual(code, 202, r)
        self.assertEqual(self.status(other["token"], "active")["status"], "active")


class StepUpTest(OwnerRig):
    """A paired owner app calls the web UI's own routes; its riskiest writes ask on this machine's screen first."""

    def main(self, method, path, token, body=None):
        h = {"Host": f"127.0.0.1:{self.rig.port}", "Content-Type": "application/json", "Authorization": f"Bearer {token}"}
        req = urllib.request.Request(f"http://127.0.0.1:{self.rig.port}{path}", method=method, headers=h,
                                     data=None if body is None else json.dumps(body).encode())
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read() or b"{}")

    def owner_app(self):
        rig = self.rig_answering("yes")
        gui = self.register("gui", ["owner"])
        rig.call("POST", "/api/inbox", {"kind": "approval", "id": gui["id"], "action": "approve"}, user=True)
        self.assertEqual(self.status(gui["token"], "active")["status"], "active")
        return rig, gui["token"]

    def key_file(self):
        with open(os.path.join(self.rig.home, "key")) as f:
            return f.read().strip()

    def test_a_yes_on_screen_lets_an_owner_app_through(self):
        rig, token = self.owner_app()
        code, out = self.main("PUT", "/api/config", token, {"auto_approve_all": True})
        self.assertEqual(code, 200, out)
        self.assertTrue(self.main("GET", "/api/config", token)[1]["auto_approve_all"])
        old = self.key_file()
        self.assertEqual(self.main("POST", "/api/key/rotate", token)[0], 200)
        self.assertNotEqual(self.key_file(), old)
        self.assertIn("yes", [e.get("step_up") for e in self.audit()])

    audit = ClientTest.audit

    def test_a_no_on_screen_stops_the_riskiest_writes_and_nothing_else(self):
        rig, token = self.owner_app()
        rig.env["PEERLINK_TEST_ANSWER"] = "no"
        rig.crash()
        old = self.key_file()
        code, out = self.main("POST", "/api/key/rotate", token)
        self.assertEqual((code, out.get("step_up")), (403, True), out)
        self.assertEqual(self.key_file(), old)
        self.assertEqual(self.main("PUT", "/api/config", token, {"auto_approve_all": True})[0], 403)
        self.assertEqual(self.main("POST", "/api/discord/setup", token, {"token": "x"})[0], 403)
        self.assertFalse(self.main("GET", "/api/config", token)[1]["auto_approve_all"])
        # Taking away, and an owner's ordinary writes, never ask.
        self.assertEqual(self.main("PUT", "/api/config", token, {"auto_approve_all": False})[0], 200)
        self.assertEqual(self.main("PUT", "/api/config", token, {"inbox_enabled": True})[0], 200)
        # Your browser is never asked: you signed it in on screen.
        self.assertEqual(rig.call("PUT", "/api/config", {"auto_approve_all": True}, user=True)[0], 200)

    def paired_at(self, rig, name, scopes):
        out = self.register(name, scopes)
        rig.call("POST", "/api/inbox", {"kind": "approval", "id": out["id"], "action": "approve"}, user=True)
        self.assertEqual(self.status(out["token"], "active")["scopes"], scopes)
        return out["token"]

    def test_each_scope_reaches_the_main_routes_at_its_level_and_no_higher(self):
        rig = self.rig_answering("yes")
        alex = rig.agent("alex")
        read = self.paired_at(rig, "viewer", ["read"])
        talk = self.paired_at(rig, "chat", ["read", "converse"])
        run = self.paired_at(rig, "phone", ["read", "converse", "manage"])
        self.assertEqual((self.app("GET", "/me", read)[1]["api"], rig.call("GET", "/api/health")[1]["api"]), (1, 1))
        for token in (read, talk, run):
            for path in ("/api/snapshot", "/api/inbox", "/api/feed", "/api/tasks", "/api/schedules"):
                code, out = self.main("GET", path, token)
                self.assertEqual(code, 200, (path, out))
        # One level up is refused, and the refusal names the scope it needs.
        code, out = self.main("POST", "/api/web/send", read, {"to": alex.sid, "text": "hi"})
        self.assertEqual(code, 403, out)
        self.assertIn("converse", out["error"])
        self.assertEqual(self.main("POST", "/api/web/send", talk, {"to": alex.sid, "text": "hi"})[0], 200)
        self.assertEqual(self.main("POST", "/api/feed/read", talk, {"ids": []})[0], 200)
        code, out = self.main("POST", "/api/sessions/%s/clear" % alex.sid, talk)
        self.assertEqual(code, 403, out)
        self.assertIn("manage", out["error"])
        self.assertEqual(self.main("POST", "/api/sessions/%s/clear" % alex.sid, run)[0], 200)
        self.assertEqual(self.main("POST", "/api/sessions/%s/config" % alex.sid, run, {"nickname": "al"})[0], 200)
        # Auto-approve stays an owner's, on the same route.
        self.assertEqual(self.main("POST", "/api/sessions/%s/config" % alex.sid, run, {"auto_approve": True})[0], 403)
        # A schedule, but not its gate: that's a command run as you.
        sched = {"folder": alex.cwd, "prompt": "check in", "at": "in 1d"}
        self.assertEqual(self.main("POST", "/api/schedules", talk, sched)[0], 403)
        code, out = self.main("POST", "/api/schedules", run, sched)
        self.assertEqual(code, 200, out)
        self.assertEqual(self.main("POST", "/api/schedules", run, {**sched, "gate": "true"})[0], 403)
        # Owner routes, and every route that would take the app for an agent holding the key, stay shut below owner.
        for method, path, body in (("GET", "/api/config", None), ("PUT", "/api/config", {"inbox_enabled": True}),
                                   ("POST", "/api/key/rotate", None), ("GET", "/api/clients", None),
                                   ("POST", "/api/agents/x/delete", None), ("POST", "/api/rules", {"text": "x"}),
                                   ("POST", "/api/sessions", {"id": "s-fake", "cwd": "/tmp"}),
                                   ("POST", "/api/messages", {"from": alex.sid, "to": alex.sid, "text": "x"}),
                                   ("POST", "/api/spawns", {"cwd": "/tmp"}), ("POST", "/api/restart", None),
                                   ("POST", "/api/shutdown", {"version": "99.0.0"}), ("POST", "/api/discord/setup", {"token": "x"})):
            code, out = self.main(method, path, run, body)
            self.assertEqual(code, 403, (method, path, out))
        self.assertEqual(rig.call("GET", "/api/health")[0], 200)
        refused = [e for e in self.audit() if e.get("client") == "phone" and e.get("code") == 403]
        self.assertIn("POST shutdown", [e["call"] for e in refused])

    def test_below_owner_an_app_neither_sees_nor_answers_a_pairing(self):
        rig = self.rig_answering("yes")
        run = self.paired_at(rig, "phone", ["read", "converse", "manage"])
        other = self.register("other", ["read"])
        items = self.main("GET", "/api/inbox", run)[1]["items"]
        self.assertNotIn(other["id"], [i["id"] for i in items])
        for path in ("/api/inbox", "/api/decide"):
            body = {"kind": "approval", "id": other["id"], "action": "approve", "approve": True}
            self.assertEqual(self.main("POST", path, run, body)[0], 403)
        self.assertEqual(self.app("GET", "/me", other["token"])[1]["status"], "pending")

    def test_an_app_switched_off_is_shut_out_of_the_main_routes_too(self):
        rig = self.rig_answering("yes")
        run = self.paired_at(rig, "phone", ["read"])
        self.assertEqual(self.main("GET", "/api/inbox", run)[0], 200)
        rig.call("PUT", "/api/clients/phone", {"enabled": False})
        self.assertEqual(self.main("GET", "/api/inbox", run)[0], 403)
        self.assertEqual(self.main("GET", "/api/inbox", "plc_nope")[0], 403)



class GuiOutsideTest(OwnerRig):
    """Step 5: a GUI of your own, outside the daemon (docs/design-client-scopes.md)."""

    main = StepUpTest.main
    audit = ClientTest.audit
    paired_at = StepUpTest.paired_at

    def raw(self, method, path, headers):
        conn = http.client.HTTPConnection("127.0.0.1", self.rig.port, timeout=10)
        conn.request(method, path, headers={"Host": f"127.0.0.1:{self.rig.port}", **headers})
        r = conn.getresponse()
        r.read()
        conn.close()
        return r.status, r.headers

    def owner_rig(self, answer, ttl):
        rig = Rig(env={"PEERLINK_TEST_ANSWER": answer, "PEERLINK_TEST_OWNER_TTL_S": str(ttl)})
        rig.__enter__()
        self.addCleanup(rig.__exit__, None, None, None)
        self.rig = rig
        return rig

    def owner(self, rig, name="gui", origin=None):
        code, out = self.app("POST", "/register", body={"name": name, "scopes": ["owner"], **({"origin": origin} if origin else {})})
        self.assertEqual(code, 200, out)
        rig.call("POST", "/api/inbox", {"kind": "approval", "id": out["id"], "action": "approve"}, user=True)
        self.assertEqual(self.status(out["token"], "active")["status"], "active")
        return out["token"]

    def test_owner_lasts_its_hour_then_comes_back_only_with_allow_on_screen(self):
        rig = self.owner_rig("yes", 3)
        token = self.owner(rig)
        me = self.app("GET", "/me", token)[1]
        self.assertIn("owner", me["scopes"])
        self.assertGreater(me["owner_until"], time.time())
        self.assertEqual(self.main("GET", "/api/config", token)[0], 200)
        time.sleep(3.5)
        # Run out: what's below owner still works, owner doesn't.
        me = self.app("GET", "/me", token)[1]
        self.assertEqual((me["scopes"], me["granted"][-1]), (["read", "converse", "manage", "drive"], "owner"))
        self.assertEqual(self.main("GET", "/api/config", token)[0], 403)
        self.assertEqual(self.main("GET", "/api/inbox", token)[0], 200)
        # A refresh asks on screen; on yes, a new token with owner again, and the old one works a minute more.
        code, out = self.app("POST", "/refresh", token)
        self.assertEqual(code, 200, out)
        self.assertNotEqual(out["token"], token)
        self.assertIn("owner", out["scopes"])
        self.assertEqual(self.main("GET", "/api/config", out["token"])[0], 200)
        self.assertEqual(self.main("GET", "/api/inbox", token)[0], 200)
        self.assertEqual(self.app("POST", "/refresh", token)[0], 409)
        self.assertIn("yes", [e.get("step_up") for e in self.audit() if e.get("call") == "refresh owner"])

    def test_a_no_on_screen_leaves_a_run_out_owner_below_owner(self):
        rig = self.owner_rig("yes", 2)
        token = self.owner(rig)
        rig.env["PEERLINK_TEST_ANSWER"] = "no"
        rig.crash()
        time.sleep(2.5)
        code, out = self.app("POST", "/refresh", token)
        self.assertEqual((code, out.get("step_up")), (403, True), out)
        self.assertEqual(self.main("GET", "/api/config", token)[0], 403)
        self.assertEqual(self.main("GET", "/api/inbox", token)[0], 200)

    def test_owner_given_from_setup_also_runs_out(self):
        rig = self.owner_rig("yes", 2)
        token = ClientTest.pair(self, "phone")
        code, out = rig.call("PUT", "/api/clients/phone", {"scopes": ["owner"]}, user=True)
        self.assertEqual(code, 202, out)
        self.assertIn("owner", self.status_scopes(token, "owner"))
        time.sleep(2.5)
        self.assertNotIn("owner", self.app("GET", "/me", token)[1]["scopes"])

    def status_scopes(self, token, want, timeout=5):
        end = time.time() + timeout
        while True:
            scopes = self.app("GET", "/me", token)[1]["scopes"]
            if want in scopes or time.time() > end:
                return scopes
            time.sleep(0.1)

    def test_any_app_may_refresh_its_token(self):
        token = self.paired_at(self.owner_rig("yes", 3600), "phone", ["read", "converse", "manage"])
        code, out = self.app("POST", "/refresh", token)
        self.assertEqual(code, 200, out)
        self.assertEqual((out["scopes"], "owner_until" in out), (["read", "converse", "manage"], False))
        self.assertEqual(self.app("GET", "/me", out["token"])[0], 200)
        self.assertEqual(self.app("POST", "/refresh", "plc_nope")[0], 401)

    def test_only_the_page_an_app_named_may_call_with_its_token(self):
        rig = self.owner_rig("yes", 3600)
        self.assertEqual(self.app("POST", "/register", body={"name": "bad", "origin": "http://x/path"})[0], 400)
        gui = "http://localhost:5173"
        ask = {"Origin": gui, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "authorization"}
        self.assertEqual(self.raw("OPTIONS", "/api/inbox", ask)[0], 403)  # nobody named it yet
        token = self.owner(rig, origin=gui)
        item_origin = self.app("GET", "/me", token)[1]["origin"]
        self.assertEqual(item_origin, gui)
        code, h = self.raw("OPTIONS", "/api/inbox", ask)
        self.assertEqual((code, h["Access-Control-Allow-Origin"]), (204, gui))
        self.assertIn("Authorization", h["Access-Control-Allow-Headers"])
        self.assertIsNone(h["Access-Control-Allow-Credentials"])
        self.assertEqual(self.raw("OPTIONS", "/api/inbox", {**ask, "Origin": "http://evil.example"})[0], 403)
        auth = {"Authorization": f"Bearer {token}"}
        for path in ("/api/inbox", "/api/client/me"):
            code, h = self.raw("GET", path, {**auth, "Origin": gui})
            self.assertEqual((code, h["Access-Control-Allow-Origin"]), (200, gui), path)
            self.assertIsNone(self.raw("GET", path, {**auth, "Origin": "http://evil.example"})[1]["Access-Control-Allow-Origin"])
        # Another app's token from that page gets no CORS: the origin is the app's own.
        other = self.paired_at(rig, "phone", ["read"])
        self.assertIsNone(self.raw("GET", "/api/inbox", {"Authorization": f"Bearer {other}", "Origin": gui})[1]["Access-Control-Allow-Origin"])
        # Switched off, its page can't even ask.
        rig.call("PUT", "/api/clients/gui", {"enabled": False})
        self.assertEqual(self.raw("OPTIONS", "/api/inbox", ask)[0], 403)

    def test_the_web_ui_can_be_switched_off_by_an_owner_and_back_on_by_anyone(self):
        rig = self.owner_rig("yes", 3600)
        token = self.owner(rig)
        self.assertEqual(rig.call("PUT", "/api/config", {"serve_ui": False})[0], 403)  # the key can't
        self.assertEqual(rig.call("GET", "/api/inbox", user=True)[0], 200)
        self.assertEqual(self.main("PUT", "/api/config", token, {"serve_ui": False})[0], 200)
        self.assertEqual(self.raw("GET", "/", {})[0], 404)
        self.assertEqual(rig.call("GET", "/api/inbox", user=True)[0], 401)  # the browser's sign-in no longer counts
        self.assertEqual(rig.call("POST", "/api/web/link", {})[0], 409)
        # The API is still there for the GUI and for agents.
        self.assertEqual(self.main("GET", "/api/inbox", token)[0], 200)
        self.assertEqual(rig.call("GET", "/api/peers")[0], 200)
        self.assertEqual(rig.call("PUT", "/api/config", {"serve_ui": True})[0], 200)
        self.assertEqual(rig.call("GET", "/api/inbox", user=True)[0], 200)
        self.assertEqual(self.raw("GET", "/", {"Cookie": rig.cookie})[0], 200)


if __name__ == "__main__":
    unittest.main()
