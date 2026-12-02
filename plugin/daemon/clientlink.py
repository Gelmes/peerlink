"""peerlink's paired clients: apps on this machine that act for you, such as a companion app on your phone.

A client asks to pair (POST /api/client/register, no credentials) with the scopes it wants, and gets a token and a
short code at once. The token does nothing until you approve the pairing in the web UI's Inbox, where the request
shows its name, code, scopes and where it came from. Granting owner also takes a yes on this machine's screen.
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
# Owner lasts this long after it was granted or last refreshed (POST /api/client/refresh); after that the app holds
# what's below owner until a refresh gets a yes on this machine's screen. A GUI keeps refreshing while it runs.
OWNER_TTL_S = 3600
# A refreshed token's old one still works this long, for calls already on their way.
OLD_TOKEN_GRACE_S = 60
# A page's origin an app may name at pairing, so a GUI served from it may call the daemon (CORS): scheme, host, port.
# An invite (Setup, Paired apps, Invite an app) pairs one app at once, with no Inbox approval: a one-use secret you
# hand to that app, from this machine's web UI. It runs out this soon, and never gives owner.
INVITE_TTL_S = 600
MAX_INVITES = 5
ORIGIN_RE = re.compile(r"^https?://(\[[0-9a-f:]+\]|[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?)(:[0-9]{1,5})?$")

# What a client may do, each scope including the ones before it (docs/design-client-scopes.md):
#   read      see agents, tasks, messages, the roster
#   converse  send in your name, answer the Inbox, notes on tasks
#   manage    run your agents: clear, reload, rename, move, end, schedules, approvals waiting in the Inbox
#   drive     reach into an agent's terminal: answer its prompts and question boxes, type at its prompt, press keys
#   owner     widen power or reach outside: pairing, channels, auto-approve, rules, deleting, settings, the key
SCOPES = ("read", "converse", "manage", "drive", "owner")
# What an invite may grant beside its scopes, each one an on-screen ask the app is spared:
#   push      hand over the push key while this machine has none (POST /api/client/push/key)
GRANTS = ("push",)
# What an app paired before scopes existed could already do, and what a pairing gets unless it asks for less.
DEFAULT_SCOPES = ("read", "converse", "manage")


def grant(scopes):
    """The scopes a client holds: the highest it was given, and every one below it."""
    known = [SCOPES.index(s) for s in (scopes if isinstance(scopes, (list, tuple, set, frozenset)) else []) if s in SCOPES]
    return frozenset(SCOPES[:max(known) + 1]) if known else frozenset()


OWNER = grant(["owner"])


def asked(scopes):
    """The scopes a pairing request asks for, highest last: a list or one scope name; none means DEFAULT_SCOPES.
    None when one of them isn't a scope."""
    if scopes in (None, "", []):
        scopes = DEFAULT_SCOPES
    if isinstance(scopes, str):
        scopes = [scopes]
    if not isinstance(scopes, (list, tuple)) or any(s not in SCOPES for s in scopes):
        return None
    return [s for s in SCOPES if s in grant(scopes)]


def describe(scopes):
    """What a set of scopes lets an app do, in words for the Inbox."""
    top = (asked(scopes) or ["read"])[-1]
    return {"read": "see your agents, tasks and messages",
            "converse": "see your agents, tasks and messages, answer your Inbox and send messages in your name",
            "manage": "see your agents, tasks and messages, answer and approve in your name, send messages, and run "
                      "your agents: clear, rename, move and schedule them",
            "drive": "everything manage can, and type into your agents' terminals as if at the keyboard: answer their "
                     "permission prompts and question boxes, send them prompts and commands as you, press keys",
            "owner": "do everything you do in the web UI, including pairing other apps, chat channels, auto-approve, "
                     "rules, deleting and the key"}[top]


def origin_of(value):
    """(origin, None) for an origin an app may name at pairing, ("", None) for none, or (None, why not)."""
    if value in (None, ""):
        return "", None
    o = str(value).strip().lower().rstrip("/")
    if not ORIGIN_RE.match(o):
        return None, "origin is a page's scheme, host and port, like http://localhost:5173"
    return o, None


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
        self.data = {"clients": {}, "pending": [], "invites": []}
        self.load()

    # State

    def load(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
        except (OSError, ValueError):
            return
        if isinstance(d, dict):
            self.data = {"clients": dict(d.get("clients") or {}), "pending": list(d.get("pending") or []),
                         "invites": list(d.get("invites") or []),
                         **{k: d[k] for k in ("next", "next_invite") if isinstance(d.get(k), int)}}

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

    def register(self, name, ip="", scopes=None, local=False, origin=None, invite=None):
        """(code, body): a pairing request for `scopes` (asked()). The token is returned once, here, and works only
        after you approve. `local` says the request came from this machine, where agents run too. `origin`: the page
        a GUI is served from, which may then call the daemon from a browser (CORS) with this app's token. With an
        `invite` you made in the web UI, the app is paired at once (redeem())."""
        name = str(name or "").strip().lower()
        if not NAME_RE.match(name):
            return 400, {"error": "name is 1-31 characters: a-z first, then a-z, 0-9 or -"}
        want = asked(scopes)
        if want is None:
            return 400, {"error": f"scopes are some of {', '.join(SCOPES)}"}
        origin, why = origin_of(origin)
        if why:
            return 400, {"error": why}
        if invite not in (None, ""):
            return self.redeem(name, str(invite), want, ip, local, origin)
        with self.mu:
            pending = self._live_pending()
            if len(pending) >= MAX_PENDING:
                return 429, {"error": f"{len(pending)} pairing requests are already waiting; approve or dismiss them in the web UI first"}
            token = "plc_" + secrets.token_urlsafe(32)
            code = "".join(secrets.choice(CODE_CHARS) for _ in range(6))
            n = max([int(p["id"][2:]) for p in self.data["pending"] if p["id"][2:].isdigit()] + [self.data.get("next", 0)]) + 1
            self.data["next"] = n
            req = {"id": f"pc{n}", "name": name, "code": code, "token_sha256": _sha(token), "created": time.time(), "ip": ip,
                   "scopes": want, "local": bool(local), **({"origin": origin} if origin else {})}
            self.data["pending"] = pending + [req]
            self.save()
        self.audit(admin="register", client=name, code=code, id=req["id"], scopes=want)
        self.log("clients", "pairing request from", name, "code", code, "for", "+".join(want))
        return 200, {"token": token, "code": code, "id": req["id"], "status": "pending", "scopes": want,
                     **({"origin": origin} if origin else {}),
                     "note": "approve the pairing in the peerlink web UI's Inbox; check the code matches"
                             + ("; owner also takes a yes on that machine's screen" if "owner" in want else "")}

    # Invites

    def _live_invites(self, now=None):
        now = now or time.time()
        return [i for i in self.data.get("invites", []) if now - i["created"] < INVITE_TTL_S]

    def invite(self, scopes, via, grants=None):
        """(code, body): a one-use invite that pairs one app with `scopes` (read, converse, manage or drive; never owner) for
        INVITE_TTL_S, and `grants` (GRANTS) on top. The secret is returned once, here; only its hash is kept."""
        if grants is not None and (not isinstance(grants, list) or any(g not in GRANTS for g in grants)):
            return 400, {"error": f"grants are some of {', '.join(GRANTS)}"}
        grants = sorted(set(grants or []))
        want = asked(scopes)
        if want is None:
            return 400, {"error": f"scopes are some of {', '.join(SCOPES)}"}
        if "owner" in want:
            return 400, {"error": "an invite gives read, converse, manage or drive; owner is granted only in the Inbox, "
                                  "with a yes on this machine's screen"}
        with self.mu:
            live = self._live_invites()
            if len(live) >= MAX_INVITES:
                return 429, {"error": f"{len(live)} invites are already open; revoke one or let it run out first"}
            secret = "pli_" + secrets.token_urlsafe(24)
            n = self.data.get("next_invite", 0) + 1
            inv = {"id": f"iv{n}", "sha256": _sha(secret), "created": time.time(), "scopes": want, **({"grants": grants} if grants else {})}
            self.data["next_invite"], self.data["invites"] = n, live + [inv]
            self.save()
        self.audit(admin="invite", id=inv["id"], scopes=want, grants=grants, via=via)
        self.log("clients", "invite", inv["id"], "for", "+".join(want + grants), "via", via)
        return 200, {"invite": secret, "id": inv["id"], "scopes": want, "grants": grants, "expires": int(inv["created"] + INVITE_TTL_S)}

    def revoke_invite(self, iid, via):
        with self.mu:
            live = self._live_invites()
            if not any(i["id"] == iid for i in live):
                return 404, {"error": f"no open invite {iid}"}
            self.data["invites"] = [i for i in live if i["id"] != iid]
            self.save()
        self.audit(admin="revoke-invite", id=iid, via=via)
        return 200, self.view()

    def redeem(self, name, secret, want, ip, local, origin):
        """Pair `name` at once with an open invite, used up here. It gets what it asked for, never more than the
        invite gives. One paired from another machine is held to the address it paired from (pinned_ip_ok())."""
        h = _sha(secret)
        with self.mu:
            live = self._live_invites()
            inv = next((i for i in live if hmac.compare_digest(i["sha256"], h)), None)
            if inv is None:
                return 403, {"error": "that invite has run out or was already used: make a new one in the peerlink "
                                      "web UI (Setup, Controls, Paired apps)"}
            give = [s for s in want if s in inv["scopes"]] or inv["scopes"][:1]
            token = "plc_" + secrets.token_urlsafe(32)
            old = self.data["clients"].get(name)
            self.data["invites"] = [i for i in live if i is not inv]
            self.data["clients"][name] = {"token_sha256": _sha(token), "enabled": True, "paired": time.time(),
                                          "last_used": 0, "scopes": give, "invite": inv["id"],
                                          **({"grants": list(inv["grants"])} if inv.get("grants") else {}),
                                          **({"ip": str(ip)} if ip and not local else {}),
                                          **({"origin": origin} if origin else {})}
            self.save()
        self.audit(admin="redeem", client=name, id=inv["id"], scopes=give, ip=ip, replaced=bool(old))
        self.log("clients", "invite", inv["id"], "paired", name, "from", ip or "local", "for", "+".join(give))
        return 200, {"token": token, "status": "active", "name": name, "scopes": give, "grants": list(inv.get("grants") or []),
                     **({"origin": origin} if origin else {})}

    def pinned_ip_ok(self, ip, token=None):
        """Whether an app paired by invite from another machine calls from the address it paired from: any such
        switched-on app (token None, so the call reaches the handler), or the one holding `token`."""
        ip = str(ip or "")
        if not ip:
            return False
        now = time.time()
        with self.mu:
            if token is None:
                return any(c.get("ip") == ip and c.get("enabled", True) for c in self.data["clients"].values())
            h = _sha(token)
            return any(c.get("ip") == ip and (hmac.compare_digest(c["token_sha256"], h)
                                              or bool(c.get("old_sha256")) and c.get("old_until", 0) > now
                                              and hmac.compare_digest(c["old_sha256"], h))
                       for c in self.data["clients"].values())

    @staticmethod
    def _shown(p):
        return {**{k: p[k] for k in ("id", "name", "code", "created")}, "scopes": asked(p.get("scopes")),
                "ip": p.get("ip", ""), "local": bool(p.get("local")), "origin": p.get("origin", "")}

    def pending(self):
        with self.mu:
            return [self._shown(p) for p in self._live_pending()]

    def request(self, pid):
        """A pending pairing request as pending() shows it, or None."""
        return next((p for p in self.pending() if p["id"] == pid), None)

    def is_pending(self, pid):
        return any(p["id"] == pid for p in self.pending())

    def decide(self, pid, approve, via, scopes=None, confirmed=False):
        """Your answer to a pairing request, from an owner. `scopes` may narrow what it asked for, never widen it.
        Owner is granted only when `confirmed`: you said yes on this machine's screen."""
        with self.mu:
            req = next((p for p in self._live_pending() if p["id"] == pid), None)
            if req is None:
                return 404, {"error": f"no pairing request {pid}"}
            want = asked(req.get("scopes"))
            if approve and scopes not in (None, "", []):
                give = asked(scopes)
                if give is None or not set(give) <= set(want):
                    return 400, {"error": f"{req['name']} asked for {', '.join(want)}; approve that or less"}
                want = give
            if approve and "owner" in want and not confirmed:
                return 409, {"error": "owner is granted only with a yes on this machine's screen", "confirm": True}
            self.data["pending"] = [p for p in self.data["pending"] if p is not req]
            if approve:
                old = self.data["clients"].get(req["name"])
                self.data["clients"][req["name"]] = {"token_sha256": req["token_sha256"], "enabled": True,
                                                     "paired": time.time(), "last_used": 0, "code": req["code"],
                                                     "scopes": want, **({"origin": req["origin"]} if req.get("origin") else {}),
                                                     **({"owner_until": time.time() + OWNER_TTL_S} if "owner" in want else {})}
            self.save()
        what = "approve" if approve else "deny"
        self.audit(admin=what, client=req["name"], code=req["code"], id=pid, via=via, replaced=bool(approve and old),
                   **({"scopes": want} if approve else {}))
        self.log("clients", "pairing", pid, req["name"], what + "d", "via", via, *(["for", "+".join(want)] if approve else []))
        return 200, {"id": pid, "client": req["name"], "status": "approved" if approve else "denied",
                     **({"scopes": want} if approve else {})}

    # Who's calling

    def who(self, token):
        """(name, record) for a bearer token: record None when unknown; a pending or switched-off client is named so
        it can be told why. Constant-time over every stored hash."""
        if not token:
            return None, None
        h = _sha(token)
        found, now = None, time.time()
        with self.mu:
            for name, c in self.data["clients"].items():
                if hmac.compare_digest(c["token_sha256"], h):
                    found = (name, c)
                elif c.get("old_sha256") and c.get("old_until", 0) > now and hmac.compare_digest(c["old_sha256"], h):
                    found = (name, c)
            if found:
                return found[0], dict(found[1])
            for p in self._live_pending():
                if hmac.compare_digest(p["token_sha256"], h):
                    return p["name"], {"pending": True, "code": p["code"], "id": p["id"], "scopes": asked(p.get("scopes"))}
        return None, None

    @staticmethod
    def granted(rec):
        """The scopes a client was given, highest last, owner even once it has run out; one paired before scopes
        existed keeps what it could do then."""
        return [s for s in SCOPES if s in grant(rec.get("scopes") if "scopes" in rec else DEFAULT_SCOPES)]

    @staticmethod
    def scopes_of(rec, now=None):
        """What a client may do now, highest last. Owner counts only until owner_until (OWNER_TTL_S after it was
        granted or refreshed); after that, what's below it."""
        have = Clients.granted(rec)
        if "owner" in have and rec.get("owner_until", 0) <= (now or time.time()):
            have.remove("owner")
        return have

    def refresh(self, token, confirmed=False):
        """(code, body): a new token for the client holding `token`; the old one keeps working OLD_TOKEN_GRACE_S more.
        An owner app's owner runs OWNER_TTL_S from now. Once it has run out it comes back only when `confirmed` (a yes
        on this machine's screen): 409 with confirm until then."""
        h, now = _sha(token or ""), time.time()
        with self.mu:
            name = next((n for n, c in self.data["clients"].items() if hmac.compare_digest(c["token_sha256"], h)), None)
            if name is None:
                old = any(c.get("old_sha256") and hmac.compare_digest(c["old_sha256"], h) for c in self.data["clients"].values())
                return (409, {"error": "this token was already refreshed: use the new one"}) if old else \
                    (401, {"error": "unknown token: pair first with POST /api/client/register"})
            c = self.data["clients"][name]
            if not c.get("enabled", True):
                return 403, {"error": "this app is switched off in the peerlink web UI (Setup, Controls)"}
            owner = "owner" in self.granted(c)
            lapsed = owner and c.get("owner_until", 0) <= now
            if lapsed and not confirmed:
                return 409, {"error": "owner ran out; it comes back with a yes on this machine's screen", "confirm": True,
                             "client": name}
            new = "plc_" + secrets.token_urlsafe(32)
            c["old_sha256"], c["old_until"], c["token_sha256"] = c["token_sha256"], now + OLD_TOKEN_GRACE_S, _sha(new)
            if owner:
                c["owner_until"] = now + OWNER_TTL_S
            self.save()
            out = {"token": new, "scopes": self.scopes_of(c, now), **({"owner_until": int(c["owner_until"])} if owner else {})}
        self.audit(admin="refresh", client=name, **({"owner_again": True} if lapsed else {}))
        return 200, out

    def origin_of_token(self, token):
        """The page origin the switched-on app holding `token` named at pairing, or ""."""
        name, rec = self.who(token)
        return rec.get("origin", "") if rec and not rec.get("pending") and rec.get("enabled", True) else ""

    def origin_allowed(self, origin):
        """Whether a switched-on paired app named this page origin at pairing: a browser there may ask (CORS preflight)."""
        o = str(origin or "").lower()
        with self.mu:
            return bool(o) and any(c.get("origin") == o and c.get("enabled", True) for c in self.data["clients"].values())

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
                                 "last_used": c.get("last_used", 0), "scopes": self.scopes_of(c),
                                 "granted": self.granted(c), "origin": c.get("origin", ""), "ip": c.get("ip", ""),
                                 **({"owner_until": int(c.get("owner_until", 0))} if "owner" in self.granted(c) else {})}
                                for n, c in sorted(self.data["clients"].items())],
                    "pending": [self._shown(p) for p in self._live_pending()],
                    "invites": [{"id": i["id"], "scopes": i["scopes"], "created": i["created"],
                                 "expires": int(i["created"] + INVITE_TTL_S)} for i in self._live_invites()]}

    def set_enabled(self, name, on, via):
        with self.mu:
            c = self.data["clients"].get(name)
            if c is None:
                return 404, {"error": f"no paired client '{name}'"}
            c["enabled"] = bool(on)
            self.save()
        self.audit(admin="on" if on else "off", client=name, via=via)
        return 200, self.view()

    def scopes_named(self, name, switched_on=True):
        """The scopes of the paired client `name` (only while switched on, unless switched_on is False); [] for none."""
        with self.mu:
            c = self.data["clients"].get(name)
            return self.scopes_of(c) if c and (c.get("enabled", True) or not switched_on) else []

    def set_scopes(self, name, scopes, via, confirmed=False):
        """Change what a paired client may do. Narrowing is free; owner is granted only when `confirmed` on screen."""
        give = asked(scopes) if scopes not in (None, "", []) else None
        if give is None:
            return 400, {"error": f"scopes are some of {', '.join(SCOPES)}"}
        with self.mu:
            c = self.data["clients"].get(name)
            if c is None:
                return 404, {"error": f"no paired client '{name}'"}
            had = self.scopes_of(c)
            if "owner" in give and "owner" not in had and not confirmed:
                return 409, {"error": "owner is granted only with a yes on this machine's screen", "confirm": True}
            c["scopes"] = give
            if "owner" in give and "owner" not in had:
                c["owner_until"] = time.time() + OWNER_TTL_S
            self.save()
        self.audit(admin="scopes", client=name, scopes=give, had=had, via=via)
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
            self.data = {"clients": {}, "pending": [], "invites": []}
            self.save()
