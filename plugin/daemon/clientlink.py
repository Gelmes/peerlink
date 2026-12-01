"""peerlink's paired clients: apps on this machine that act for you, such as a companion app on your phone.

A client asks to pair (POST /api/client/register, no credentials) and gets a token and a short code at once. The
token does nothing until you approve the pairing in the web UI's Inbox, where the request shows its name and code.
After that it calls /api/client/* with `Authorization: Bearer <token>`, and can do what you do in the web UI:
read the Inbox, agents, tasks and every message to you, answer questions, approve or deny requests, send
messages and add task notes, all in your name.

**What's kept.** ~/.peerlink/clients.json holds each client's name, the sha256 of its token (never the token), its
own on/off switch and when it was paired and last used; pending requests expire after a day. Every write a client
makes, and every change to who is paired, is a line in ~/.peerlink/clients/audit.jsonl (time, client, what, result;
never a token or message text).
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time

NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,30}$")
PENDING_TTL_S = 86400
MAX_PENDING = 3
AUDIT_MAX = 5 * 1024 * 1024
CODE_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I

# What a client may do, each scope including the ones before it (docs/design-client-scopes.md):
#   read      see agents, tasks, messages, the roster
#   converse  send in your name, answer the Inbox, notes on tasks
#   manage    run your agents: clear, reload, rename, move, end, schedules, approvals waiting in the Inbox
#   owner     widen power or reach outside: pairing, channels, auto-approve, rules, deleting, settings, the key
SCOPES = ("read", "converse", "manage", "owner")
# What an app paired before scopes existed could already do, and what a pairing gets unless it asks for less.
DEFAULT_SCOPES = ("read", "converse", "manage")


def grant(scopes):
    """The scopes a client holds: the highest it was given, and every one below it."""
    known = [SCOPES.index(s) for s in (scopes if isinstance(scopes, (list, tuple, set, frozenset)) else []) if s in SCOPES]
    return frozenset(SCOPES[:max(known) + 1]) if known else frozenset()


OWNER = grant(["owner"])


def _sha(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


class Clients:
    """The registry, kept in home/clients.json. Its own lock: callers may hold the daemon's lock or not."""

    def __init__(self, home, log=print):
        self.home, self.log = home, log
        self.path = os.path.join(home, "clients.json")
        self.mu = threading.Lock()
        self.data = {"clients": {}, "pending": []}
        self.load()

    # State

    def load(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
        except (OSError, ValueError):
            return
        if isinstance(d, dict):
            self.data = {"clients": dict(d.get("clients") or {}), "pending": list(d.get("pending") or [])}

    def save(self):
        tmp = self.path + ".tmp"
        os.makedirs(self.home, mode=0o700, exist_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(self.data, f, indent=1)
        os.replace(tmp, self.path)

    def audit(self, **entry):
        """One line in home/clients/audit.jsonl. Never a token, a token's hash or message text."""
        entry = {"ts": _iso(time.time()), **entry}
        d = os.path.join(self.home, "clients")
        path = os.path.join(d, "audit.jsonl")
        try:
            os.makedirs(d, mode=0o700, exist_ok=True)
            if os.path.exists(path) and os.path.getsize(path) > AUDIT_MAX:
                os.replace(path, path + ".1")
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a") as f:
                f.write(json.dumps(entry) + "\n")
        except OSError as err:
            self.log("clients", "audit write failed:", err)

    def _live_pending(self, now=None):
        now = now or time.time()
        return [p for p in self.data["pending"] if now - p["created"] < PENDING_TTL_S]

    # Pairing

    def register(self, name, ip=""):
        """(code, body): a pairing request. The token is returned once, here, and works only after you approve."""
        name = str(name or "").strip().lower()
        if not NAME_RE.match(name):
            return 400, {"error": "name is 1-31 characters: a-z first, then a-z, 0-9 or -"}
        with self.mu:
            pending = self._live_pending()
            if len(pending) >= MAX_PENDING:
                return 429, {"error": f"{len(pending)} pairing requests are already waiting; approve or dismiss them in the web UI first"}
            token = "plc_" + secrets.token_urlsafe(32)
            code = "".join(secrets.choice(CODE_CHARS) for _ in range(6))
            n = max([int(p["id"][2:]) for p in self.data["pending"] if p["id"][2:].isdigit()] + [self.data.get("next", 0)]) + 1
            self.data["next"] = n
            req = {"id": f"pc{n}", "name": name, "code": code, "token_sha256": _sha(token), "created": time.time(), "ip": ip}
            self.data["pending"] = pending + [req]
            self.save()
        self.audit(admin="register", client=name, code=code, id=req["id"])
        self.log("clients", "pairing request from", name, "code", code)
        return 200, {"token": token, "code": code, "id": req["id"], "status": "pending",
                     "note": "approve the pairing in the peerlink web UI's Inbox; check the code matches"}

    def pending(self):
        with self.mu:
            return [{k: p[k] for k in ("id", "name", "code", "created")} for p in self._live_pending()]

    def is_pending(self, pid):
        return any(p["id"] == pid for p in self.pending())

    def decide(self, pid, approve, via):
        """Your answer to a pairing request. Only your browser calls this."""
        with self.mu:
            req = next((p for p in self._live_pending() if p["id"] == pid), None)
            if req is None:
                return 404, {"error": f"no pairing request {pid}"}
            self.data["pending"] = [p for p in self.data["pending"] if p is not req]
            if approve:
                old = self.data["clients"].get(req["name"])
                self.data["clients"][req["name"]] = {"token_sha256": req["token_sha256"], "enabled": True,
                                                     "paired": time.time(), "last_used": 0, "code": req["code"],
                                                     "scopes": list(DEFAULT_SCOPES)}
            self.save()
        what = "approve" if approve else "deny"
        self.audit(admin=what, client=req["name"], code=req["code"], id=pid, via=via, replaced=bool(approve and old))
        self.log("clients", "pairing", pid, req["name"], what + "d", "via", via)
        return 200, {"id": pid, "client": req["name"], "status": "approved" if approve else "denied"}

    # Who's calling

    def who(self, token):
        """(name, record) for a bearer token: record None when unknown; a pending or switched-off client is named so
        it can be told why. Constant-time over every stored hash."""
        if not token:
            return None, None
        h = _sha(token)
        found = None
        with self.mu:
            for name, c in self.data["clients"].items():
                if hmac.compare_digest(c["token_sha256"], h):
                    found = (name, c)
            if found:
                return found[0], dict(found[1])
            for p in self._live_pending():
                if hmac.compare_digest(p["token_sha256"], h):
                    return p["name"], {"pending": True, "code": p["code"], "id": p["id"]}
        return None, None

    @staticmethod
    def scopes_of(rec):
        """A client's scopes, highest last; one paired before scopes existed keeps what it could do then."""
        return [s for s in SCOPES if s in grant(rec.get("scopes") if "scopes" in rec else DEFAULT_SCOPES)]

    def used(self, name):
        with self.mu:
            c = self.data["clients"].get(name)
            if c and time.time() - c.get("last_used", 0) > 60:
                c["last_used"] = time.time()
                self.save()

    # Yours to change

    def view(self):
        with self.mu:
            return {"clients": [{"name": n, "enabled": c.get("enabled", True), "paired": c.get("paired", 0),
                                 "last_used": c.get("last_used", 0), "scopes": self.scopes_of(c)}
                                for n, c in sorted(self.data["clients"].items())],
                    "pending": [{k: p[k] for k in ("id", "name", "code", "created")} for p in self._live_pending()]}

    def set_enabled(self, name, on, via):
        with self.mu:
            c = self.data["clients"].get(name)
            if c is None:
                return 404, {"error": f"no paired client '{name}'"}
            c["enabled"] = bool(on)
            self.save()
        self.audit(admin="on" if on else "off", client=name, via=via)
        return 200, self.view()

    def remove(self, name, via):
        with self.mu:
            if self.data["clients"].pop(name, None) is None:
                return 404, {"error": f"no paired client '{name}'"}
            self.save()
        self.audit(admin="remove", client=name, via=via)
        return 200, self.view()

    def clear(self):
        """Start clean: every pairing goes."""
        with self.mu:
            self.data = {"clients": {}, "pending": []}
            self.save()
