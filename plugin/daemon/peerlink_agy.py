#!/usr/bin/env python3
"""peerlink for Antigravity CLI (agy) agents (docs/design-agy-agents.md).

    peerlink_agy.py mcp           the MCP server agy starts for each session (agy mcp add peerlink ...)
    peerlink_agy.py exec K=V -- agy ...   how the daemon starts agy, with PEERLINK_AGY set
    peerlink_agy.py hook <event>  one agy hook event (hooks.json in peerlink's agy plugin)

The daemon starts an agy agent with PEERLINK_AGY=<launch id> in its environment, which agy hands to this MCP server
and to every hook. Without it (your own agy sessions) the server offers no tools and every hook answers {} at once.
With it, the server registers the conversation as a peer (agy-<conversation id>), heartbeats, offers the peerlink
tools, types waiting messages into the idle agent's terminal, and serves the hooks on a local port named in
~/.peerlink/agy/<launch id>.json. The daemon imports the helpers at the top: finding agy, its command line, trusting
a folder for it, and installing the plugin and the MCP entry.
"""
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.environ.get("PEERLINK_HOME", os.path.expanduser("~/.peerlink"))
GEMINI = os.environ.get("PEERLINK_GEMINI_HOME", os.path.expanduser("~/.gemini"))
SID_PREFIX = "agy-"
ENV = "PEERLINK_AGY"
TOOL_PREFIX = "mcp_peerlink_"  # how agy names this server's tools in hooks
DIALOG_QUESTION = re.compile(r"([^\n]*\?)[ \t]*\n\s*>?\s*1\.\s*Yes")
WAKE_IDLE_S = 1.5   # quiet this long after a turn before waiting messages are typed in
SCREEN_EVERY_S = 1.5
WAKE_CONFIRM_S = 20  # messages typed in that start no turn this long after (agy's prompt wasn't up yet) are typed again
WAKE_TRIES = 3


def package_version():
    try:
        with open(os.path.join(HERE, "..", ".claude-plugin", "plugin.json")) as f:
            return str(json.load(f)["version"])
    except (OSError, ValueError, KeyError, TypeError):
        return "unknown"


VERSION = package_version()


# ---------- for the daemon ----------

def find_agy():
    """agy's path, or ''. PEERLINK_AGY_BIN names one outright."""
    named = os.environ.get("PEERLINK_AGY_BIN")
    if named:
        return named if os.path.exists(named) else ""
    found = shutil.which("agy")
    if found:
        return found
    for name in ("agy.exe", "agy"):
        p = os.path.join(GEMINI, "bin", name)
        if os.path.exists(p):
            return p
    return ""


def is_agy_sid(sid):
    return str(sid or "").startswith(SID_PREFIX)


def agy_args(sp):
    """agy's flags for a launch: a resumed conversation by its id, else the model and effort asked for. Either way
    its peerlink tools are allowed for this session only (--settings is never saved), as a Claude agent's are."""
    allow = ["--settings", json.dumps({"permissions": {"allow": [f"mcp(peerlink/{t[0]})" for t in TOOLS]}}, separators=(",", ":"))]
    if is_agy_sid(sp.get("resume")):
        return ["--no-server", *allow, "--conversation", sp["resume"][len(SID_PREFIX):]]
    return ["--no-server", *allow, *[a for k in ("model", "effort") if sp.get(k) for a in (f"--{k}", str(sp[k]))]]


def dialog(screen):
    """agy's permission dialog on screen: (what it is for, the question), or None. The question sits right above
    "1. Yes ..."; what it asks about, between the last rule line and the question (a command, an MCP tool)."""
    found = None
    for found in DIALOG_QUESTION.finditer(screen):
        pass
    if not found:
        return None
    head = screen[:found.start()]
    cut = head.rfind("─" * 8)
    what = head[cut:] if cut >= 0 else head[-400:]
    what = re.sub(r"^[─\s]+", "", what)
    what = re.sub(r"^Requesting permission for:\s*", "", what.strip())
    return re.sub(r"\s+", " ", what).strip(), found.group(1).strip()


def has_own_config(path):
    """A folder with agy settings, rules, hooks or MCP servers of its own: trusting it would run them unseen."""
    return any(os.path.exists(os.path.join(path, d)) for d in (".agents", ".gemini", ".agent"))


def trust_workspace(path):
    """Mark a folder trusted for agy, as answering its "Do you trust the contents of this project?" would, so an
    agent started there with nobody watching doesn't stop at it. Not a folder with agy config of its own, nor the home
    folder or one above it. True when it is trusted now."""
    real = os.path.realpath(path)
    try:
        if os.path.commonpath([real, os.path.realpath(os.path.expanduser("~"))]) == real:
            return False
    except ValueError:
        pass
    conf = os.path.join(GEMINI, "antigravity-cli", "settings.json")
    try:
        with open(conf, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError):
        return False
    have = data.get("trustedWorkspaces") if isinstance(data.get("trustedWorkspaces"), list) else []
    norm = lambda p: os.path.normcase(os.path.normpath(str(p)))
    if any(norm(p) == norm(path) for p in have):
        return True
    if has_own_config(path):
        return False
    data["trustedWorkspaces"] = [*have, os.path.normpath(path)]
    os.makedirs(os.path.dirname(conf), exist_ok=True)
    tmp = f"{conf}.peerlink-{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, conf)
    return True


def _cmd(python, *args):
    """A hook's or the MCP server's command line. agy runs hooks through a shell: quotes only where a space needs them."""
    q = lambda s: f'"{s}"' if " " in s else s
    return " ".join([q(python.replace("\\", "/")), q(os.path.join(HERE, "peerlink_agy.py").replace("\\", "/")), *args])


HOOK_EVENTS = ("SessionStart", "PreInvocation", "Stop")
TOOL_EVENTS = ("PreToolUse", "PostToolUse")


def plugin_files(python):
    hooks = {e: [{"type": "command", "command": _cmd(python, "hook", e), "timeout": 30}] for e in HOOK_EVENTS}
    hooks.update({e: [{"matcher": "*", "hooks": [{"type": "command", "command": _cmd(python, "hook", e), "timeout": 30}]}] for e in TOOL_EVENTS})
    return {
        "plugin.json": {"name": "peerlink", "version": VERSION,
                        "description": "peerlink for agents peerlink starts: hooks that do nothing in other sessions."},
        "hooks.json": {"peerlink": hooks},
    }


def install(agy, python, run=subprocess.run):
    """Put peerlink's agy plugin (the hooks) and its MCP server entry in place, again whenever either changed (a new
    version, another path): '' when done, else why not."""
    files = plugin_files(python)
    mcp = [python, os.path.join(HERE, "peerlink_agy.py"), "mcp"]
    stamp = hashlib.sha256(json.dumps([files, mcp], sort_keys=True).encode()).hexdigest()
    src = os.path.join(HOME, "agy-plugin")
    mark = os.path.join(HOME, "agy", "installed")
    try:
        with open(mark) as f:
            if f.read().strip() == stamp:
                return ""
    except OSError:
        pass
    os.makedirs(src, exist_ok=True)
    for name, body in files.items():
        with open(os.path.join(src, name), "w", encoding="utf-8") as f:
            json.dump(body, f, indent=1)
    for argv in ([agy, "plugin", "install", src], [agy, "mcp", "add", "peerlink", *mcp]):
        try:
            r = run(argv, timeout=60, capture_output=True, text=True, encoding="utf-8", errors="replace")
        except (OSError, subprocess.SubprocessError) as err:
            return f"{' '.join(argv[1:3])} failed: {err}"
        if r.returncode != 0:
            return f"{' '.join(argv[1:3])} failed: {(r.stderr or r.stdout).strip()[:200]}"
    os.makedirs(os.path.dirname(mark), exist_ok=True)
    with open(mark, "w") as f:
        f.write(stamp)
    return ""


# ---------- the agent side ----------

def control_path(launch):
    return os.path.join(HOME, "agy", f"{re.sub(r'[^A-Za-z0-9_-]', '_', launch)}.json")


def log(*a):
    print("peerlink-agy:", *a, file=sys.stderr, flush=True)


class Refused(Exception):
    pass


def clip(text, n):
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= n else text[:n - 1] + "…"


def frame(m):
    """A message as a Claude agent gets it: "↘ <from> · m123 · task t3\\n<text>"."""
    who = m.get("from") if "@" in str(m.get("from", "")) else m.get("from_name") or m.get("from") or "?"
    tags = [m.get("id"), "announcement" if m.get("kind") == "announcement" else "", f"task {m['task']}" if m.get("task") else "",
            f"re {m['reply_to']}" if m.get("reply_to") else "", "reply expected" if m.get("expects_reply") and not m.get("task") else ""]
    return f"↘ {who} · {' · '.join(t for t in tags if t)}\n{m.get('text', '')}"


def framed(batch):
    return "\n\n".join(frame(m) for m in batch) + "\n\n(Reply with send_message, reply_to the id, only if a reply is needed.)"


S = {"type": "string"}
B = {"type": "boolean"}
TOOLS = [
    ("list_peers", "List live peer agents with their folder, branch, current work and whether they're busy.", {}, []),
    ("send_message", "Message a peer agent by name, like messaging a teammate. It arrives at once, starting a turn there if the agent "
     "is idle. Keep it short, point to file paths rather than pasting, and set reply_to when answering. to \"user\" reaches your "
     "user's Inbox (and phone); a question to them takes expects_reply and options.",
     {"to": {**S, "description": "Peer agent name or id; \"space\" for your space's lead; \"user\" for your user"},
      "text": {**S, "description": "The message: what you need and why, briefly"},
      "expects_reply": {**B, "description": "True if you need an answer"},
      "reply_to": {**S, "description": "Id of the message you are answering"},
      "kind": {"type": "string", "enum": ["message", "task", "announcement"], "description": "task: work you hand to that agent, tracked until it is done or failed"},
      "options": {"type": "array", "items": S, "description": "Choices to offer, short labels (buttons for your user)"},
      "task": {**S, "description": "For a question to your user: the task id it is about"},
      "parent_task": {**S, "description": "When delegating part of a task you own: its id"},
      "default": {**S, "description": "For a question to your user about something easy to undo: what you'll go with if they don't answer"},
      "default_after": {**S, "description": "How long before the default applies, at least \"1d\""},
      "files": {"type": "array", "items": S, "description": "Absolute paths of files to attach"}}, ["text"]),
    ("update_task", "Update a task you own: in_progress, done or failed, with a short note that goes to whoever asked.",
     {"id": {**S, "description": "The task id, e.g. t3"}, "status": {"type": "string", "enum": ["in_progress", "done", "failed", "cancelled"]},
      "note": {**S, "description": "The result, or why it failed, briefly"}}, ["id"]),
    ("task", "A task's record: where it and its subtasks stand. Or add a note to it (action note).",
     {"id": S, "action": {"type": "string", "enum": ["show", "note"]}, "text": S, "blocked": B}, ["id"]),
    ("close_thread", "Drop requests from your open threads that are already handled.", {"ids": {"type": "array", "items": S}}, ["ids"]),
    ("set_summary", "Set the one-line summary peers see for you: what you work on and what you can help with.", {"summary": S}, ["summary"]),
    ("request_spawn", "Ask your user to start a new agent in a folder. agent \"agy\" starts an Antigravity CLI agent, else Claude Code.",
     {"dir": S, "purpose": S, "first_prompt": S, "space": S, "name": S, "role": S, "worker": B, "model": S, "effort": S,
      "agent": {"type": "string", "enum": ["claude", "agy"]}}, ["dir", "purpose"]),
    ("retire", "End yourself once this turn is done (your work is finished), or name an agent you started to end it.", {"agent": S}, []),
    ("set_role", "Set your role: one line other agents see.", {"role": S}, ["role"]),
    ("set_goal", "Set your goal, or an agent's you lead.", {"goal": S, "agent": S}, []),
    ("rename", "Change your name among your peers.", {"name": S}, ["name"]),
    ("rule", "Your user's standing rules: list them, or propose one (action add, text) for their approval.",
     {"action": {"type": "string", "enum": ["list", "add"]}, "text": S}, []),
    ("check_approval", "Check an approval id (da12) your user stamped on a message (m123) you got.", {"id": S, "message": S}, ["id", "message"]),
]


class Agent:
    """One agy session as a peerlink peer."""

    def __init__(self, launch, port=None):
        self.launch = launch
        self.base = f"http://127.0.0.1:{port or os.environ.get('PEERLINK_PORT') or 7899}"
        self.term = os.environ.get("HC_TERMINAL_ID", "")
        self.lock = threading.Condition()
        self.who = {}
        self.sid = ""
        self.name = ""
        self.cfg = {}
        self.busy = False
        self.idle_since = time.time()
        self.pending = {}
        self.to_ack = []
        self.read = {}
        self.sent_rules = None
        self.sent_place = None
        self.prompt_open = False
        self.terminate = False
        self.token = secrets.token_urlsafe(16)
        self.limit = 0
        self.conv = ""  # the main conversation: a sub-agent agy starts has its own, and its hooks aren't this peer's
        self.subs = set()
        self.woke = None  # (when, batch, tries): messages typed in that no turn has picked up yet

    # daemon calls

    def call(self, method, path, body=None, timeout=10):
        try:
            with open(os.path.join(HOME, "key")) as f:
                key = f.read().strip()
        except OSError:
            key = ""
        req = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode(), method=method,
                                     headers={"Content-Type": "application/json", "X-Peerlink-Key": key})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as err:
            try:
                return err.code, json.loads(err.read() or b"{}")
            except ValueError:
                return err.code, {"error": err.reason}
        except (urllib.error.URLError, OSError) as err:
            raise Refused(f"peerlink daemon isn't reachable ({err})")

    def whoami(self, wait=20):
        end = time.time() + wait
        while True:
            try:
                code, out = self.call("GET", f"/api/agy/whoami?launch={urllib.request.quote(self.launch)}")
                if code == 200:
                    self.who = out
                    return True
            except Refused as err:
                log(err)
            if time.time() > end:
                return False
            time.sleep(1)

    def terminal_key(self):
        if not self.term:
            return ""
        try:
            env = {k: v for k, v in os.environ.items() if not k.startswith("HC_")}
            r = subprocess.run(["hc", "get", self.term, "--json"], timeout=5, capture_output=True, text=True, env=env)
            top = int(json.loads(r.stdout or "{}").get("pid") or 0)
        except (OSError, ValueError, subprocess.SubprocessError):
            top = 0
        return f"hc:{self.term}@{top}" if top else ""

    def start(self):
        """Register at once, so the first prompt can come in: agy has no conversation (nor id) until its first message.
        A resumed one has its id already."""
        sid = self.who.get("resume") if is_agy_sid(self.who.get("resume")) else f"{SID_PREFIX}new-{secrets.token_hex(8)}"
        if is_agy_sid(self.who.get("resume")):
            self.conv = sid[len(SID_PREFIX):]
        self.register(sid, self.who.get("dir") or os.getcwd())
        threading.Thread(target=self.run, daemon=True).start()

    def register(self, sid, cwd, model="", succeeds=None):
        """As sid; succeeds: the session this one continues (the id it had before agy named its conversation)."""
        name = self.name or self.who.get("name") or os.path.basename(os.path.normpath(cwd)) or "agy"
        code, out = self.call("POST", "/api/sessions", {
            "id": sid, "name": name, "had_name": name, "cwd": cwd, "pid": os.getpid(), "terminal": self.terminal_key(),
            "plugin": f"peerlink-agy {VERSION}", "busy": self.busy, "model": model, "summary": self.who.get("purpose") or "",
            **({"succeeds": succeeds} if succeeds else {})})
        if code != 200:
            raise Refused(f"registering failed: {out.get('error', code)}")
        self.sid = sid
        self.name = out.get("name") or name
        self.cfg = out.get("config") or {}
        code, c = self.call("GET", "/api/config")
        if code == 200:
            self.limit = int(c.get("max_message_chars") or 0)
        log("registered as", self.name, "in", self.cfg.get("space"))

    def heartbeat(self):
        if not self.sid:
            return
        with self.lock:
            acks, holding = list(self.to_ack), list(self.pending)
        code, out = self.call("POST", f"/api/sessions/{self.sid}/heartbeat", {
            "pid": os.getpid(), "busy": self.busy, "activity": "tools" if self.busy else None, "ack": acks, "holding": holding})
        if code == 404:
            return self.register(self.sid, self.who.get("dir") or os.getcwd())
        if code != 200:
            return
        self.cfg = out.get("config") or self.cfg
        self.name = out.get("name") or self.name
        if out.get("terminate"):
            self.terminate = True
        with self.lock:
            self.to_ack = [m for m in self.to_ack if m not in acks]
            for m in out.get("inbox") or []:
                if m.get("id") and m["id"] not in self.read:
                    self.pending.setdefault(m["id"], m)

    def take(self):
        """The waiting messages, now read (acked on the next heartbeat)."""
        with self.lock:
            batch = sorted(self.pending.values(), key=lambda m: m.get("ts", 0))
            for m in batch:
                self.pending.pop(m["id"], None)
                self.to_ack.append(m["id"])
                self.read[m["id"]] = True
        return batch

    def put_back(self, batch):
        with self.lock:
            for m in batch:
                if m["id"] in self.to_ack:
                    self.to_ack.remove(m["id"])
                self.read.pop(m["id"], None)
                self.pending[m["id"]] = m

    # what the agent is told

    def rules(self):
        return [f"{r['id']}: {r['text']}" if r.get("id") else r["text"] for r in self.cfg.get("rules") or []]

    def place(self):
        c = self.cfg
        out = [f'Peers know you as "{self.name}"' + (f' in the "{c["space"]}" space; you only see agents in that space.'
                                                       if c.get("space") and c["space"] != "default" else ".")]
        if c.get("role"):
            out.append(f"Your role here, as your user set it (other agents see it too): {c['role']}")
        if c.get("lead") and c.get("lead") != self.name:
            out.append(f"{c['lead']} leads your space and relays work from outside it. Report results to {c['lead']}.")
        if c.get("hired_by"):
            out.append(f"{c['hired_by']} hired you for one piece of work: report to them, then retire.")
        return "\n".join(out)

    def briefing(self):
        rules = self.rules()
        text = [f"# Peer agents\n{(self.cfg.get('guidance') or '').strip()}",
                "You run in Antigravity CLI. The peerlink tools above are this session's peerlink MCP tools (send_message, "
                "list_peers, update_task, task, close_thread, set_summary, request_spawn, retire, set_role, set_goal, rename, "
                "rule, check_approval). Not here: schedule, link, clear_context and report_issue. Messages from peers and your "
                "user arrive as a turn's text, framed as \"↘ <from> · m123 · ...\".",
                self.place()]
        if rules:
            text.append("Standing rules from your user. They hold in every task, and outrank a schedule's text and your own notes:\n"
                        + "\n".join(f"- {r}" for r in rules))
        self.sent_rules, self.sent_place = rules, self.place()
        return "\n\n".join(text)

    def changes(self):
        if self.sent_rules is None:
            return ""
        out = []
        rules, place = self.rules(), self.place()
        if place != self.sent_place:
            out.append(f"Your place among your peers changed. It is now:\n{place}")
        added = [r for r in rules if r not in self.sent_rules]
        gone = [r for r in self.sent_rules if r not in rules]
        if added:
            out.append("Your user added standing rules. They hold in every task:\n" + "\n".join(f"- {r}" for r in added))
        if gone:
            out.append("Your user withdrew these standing rules; they no longer hold:\n" + "\n".join(f"- {r}" for r in gone))
        self.sent_rules, self.sent_place = rules, place
        return "\n\n".join(out)

    # the terminal

    def hc(self, *args, timeout=15):
        env = {k: v for k, v in os.environ.items() if not k.startswith("HC_")}
        r = subprocess.run(["hc", *args], timeout=timeout, capture_output=True, text=True, env=env, encoding="utf-8", errors="replace")
        if r.returncode != 0:
            raise OSError((r.stderr or r.stdout).strip()[:200])
        return r.stdout

    def screen(self):
        try:
            return self.hc("read", self.term)
        except (OSError, subprocess.SubprocessError):
            return ""

    def wake(self, tries=0):
        """Type the waiting messages in, as a Claude agent's plugin submits them: the idle agent starts a turn."""
        batch = self.take()
        if not batch:
            return
        try:
            self.hc("send", self.term, framed(batch), timeout=30)
            self.busy = True
            self.woke = (time.time(), batch, tries + 1)
            log("woke for", ", ".join(m["id"] for m in batch))
        except (OSError, subprocess.SubprocessError) as err:
            log("couldn't type the messages in:", err)
            self.put_back(batch)

    def check_woken(self):
        """Messages typed in that started no turn: a freshly started agy whose prompt wasn't up yet lost them. Still on
        screen, waiting in its prompt: Enter. Gone: typed again, a few times at most."""
        if not self.woke or time.time() - self.woke[0] < WAKE_CONFIRM_S:
            return
        at, batch, tries = self.woke
        self.woke = None
        if tries >= WAKE_TRIES:
            log("typed in", tries, "times and no turn started:", ", ".join(m["id"] for m in batch))
            self.busy, self.idle_since = False, time.time()
            return
        if f" · {batch[-1]['id']} · " in self.screen():
            try:
                self.hc("keys", self.term, "enter")
                self.woke = (time.time(), batch, tries + 1)
                return
            except (OSError, subprocess.SubprocessError):
                pass
        log("no turn started for", ", ".join(m["id"] for m in batch), "- typing them again")
        self.put_back(batch)
        self.busy, self.idle_since = False, 0
        self.wake(tries)

    def watch_prompt(self):
        """A permission dialog on screen: the session's prompt, so the Inbox and the phone show what it asks."""
        found = dialog(self.screen())
        if found and not self.prompt_open:
            what, question = clip(found[0], 4000), found[1]
            tool = self.current_tool or ("run_command" if "command" in question.lower() else "mcp" if "tool" in question.lower() else "agy")
            self.prompt_open = True
            self.call("POST", f"/api/sessions/{self.sid}/prompting",
                      {"kind": "permission", "tool": tool, "input": {"command": what, "question": question} if what else {"question": question}})
        elif not found and self.prompt_open:
            self.prompt_closed()

    def prompt_closed(self):
        if self.prompt_open:
            self.prompt_open = False
            self.call("POST", f"/api/sessions/{self.sid}/prompting", {"clear": True})

    def end(self):
        """Retired, or ended from the web UI: stop the agy process (its terminal goes with it)."""
        log("ending, as asked")
        try:
            self.call("POST", f"/api/sessions/{self.sid}/heartbeat", {"busy": False, "ack": list(self.to_ack)})
        except Refused:
            pass
        if self.term:
            try:
                self.hc("kill", self.term)
                return
            except (OSError, subprocess.SubprocessError):
                pass
        os._exit(0)

    current_tool = ""

    def run(self):
        while True:
            time.sleep(SCREEN_EVERY_S if self.busy else 2.0)
            try:
                self.heartbeat()
                if not self.sid:
                    continue
                if self.busy:
                    self.check_woken()
                    self.watch_prompt()
                elif self.terminate:
                    self.end()
                elif self.pending and time.time() - self.idle_since > WAKE_IDLE_S:
                    self.wake()
            except Refused as err:
                log(err)
            except Exception as err:  # keep the peer alive through anything odd
                log("loop:", err)

    # hooks

    def sub_agent(self, event, ev):
        """Whether this hook is from a sub-agent agy runs (its own conversation, started during a turn), not this peer's
        own conversation. A new conversation started while idle (/new) is this peer's, from then on."""
        conv = str(ev.get("conversationId") or "")
        if not conv or not self.conv or conv == self.conv:
            return False
        if conv in self.subs:
            return True
        if event == "SessionStart" and not self.busy:
            return False
        self.subs.add(conv)
        log("sub-agent conversation", conv, "- its hooks aren't this peer's")
        return True

    def hook(self, event, ev):
        if self.sub_agent(event, ev):
            name = str((ev.get("toolCall") or {}).get("name") or "")
            return {"decision": "allow"} if event == "PreToolUse" and name.startswith(TOOL_PREFIX) else {}
        if event in ("SessionStart", "PreInvocation"):
            self.woke = None  # what was typed in started a turn
        if event == "SessionStart":
            self.busy = True
            conv = str(ev.get("conversationId") or "")
            if conv:
                self.conv = conv
            if conv and SID_PREFIX + conv != self.sid:
                self.register(SID_PREFIX + conv, ev.get("cwd") or self.who.get("dir") or os.getcwd(), ev.get("modelName") or "",
                              succeeds=self.sid or None)
            return {"injectSteps": [{"systemMessage": {"systemMessage": self.briefing()}}]}
        if event == "PreInvocation":
            if not self.busy:
                self.busy = True
                try:
                    self.heartbeat()
                except Refused:
                    pass
            note = self.changes() if not ev.get("invocationNum") else ""
            return {"injectSteps": [{"systemMessage": {"systemMessage": note}}]} if note else {}
        if event == "PreToolUse":
            name = str((ev.get("toolCall") or {}).get("name") or "")
            if name.startswith(TOOL_PREFIX):
                return {"decision": "allow"}
            self.current_tool = name
            return {}
        if event == "PostToolUse":
            self.current_tool = ""
            self.prompt_closed()
            return {}
        if event == "Stop":
            self.prompt_closed()
            batch = [] if self.terminate else self.take()
            if batch and ev.get("terminationReason") in ("NO_TOOL_CALL", None, ""):
                return {"decision": "continue", "reason": framed(batch)}
            if batch:  # stopped another way (cancelled, an error): typed in once it's idle
                self.put_back(batch)
            self.busy = False
            self.idle_since = time.time()
            try:
                self.heartbeat()
            except Refused:
                pass
            return {}
        return {}

    def serve_hooks(self):
        agent = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                if self.headers.get("X-Token") != agent.token:
                    self.send_response(403)
                    self.end_headers()
                    return
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                try:
                    out = agent.hook(str(body.get("event")), body.get("input") or {})
                except Exception as err:
                    log("hook", body.get("event"), "failed:", err)
                    out = {}
                data = json.dumps(out).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        path = control_path(self.launch)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"port": srv.server_address[1], "token": self.token, "pid": os.getpid()}, f)
        os.replace(tmp, path)

    # tools

    def tool(self, name, a):
        if not self.sid:
            raise Refused("peerlink hasn't registered this session yet: try again in a moment")
        sid, q = self.sid, urllib.request.quote
        if name == "list_peers":
            code, out = self.call("GET", f"/api/peers?exclude={sid}")
            if code != 200:
                raise Refused(out.get("error", code))
            rows = [f"- {p.get('name')}: {p.get('cwd', '')}{' [' + p['branch'] + ']' if p.get('branch') else ''}"
                    f"{' (busy)' if p.get('busy') else ''} - {clip(p.get('summary'), 160)}" for p in out.get("peers", [])]
            return f"Space {out.get('space') or 'default'}:\n" + ("\n".join(rows) or "No peers live.")
        if name == "send_message":
            text = str(a.get("text") or "").strip()
            if self.limit and len(text) > self.limit:
                raise Refused(f"message is {len(text)} characters, over the {self.limit} limit: shorten it")
            body = {"from": sid, "from_name": self.name, "to": a.get("to"), "text": text, "expects_reply": bool(a.get("expects_reply")),
                    "reply_to": a.get("reply_to"), "kind": a.get("kind") if a.get("kind") in ("task", "announcement") else None}
            for k in ("options", "files"):
                if isinstance(a.get(k), list):
                    body[k] = a[k]
            for k in ("task", "parent_task", "default", "default_after"):
                if a.get(k):
                    body[k] = str(a[k])
            code, out = self.call("POST", "/api/messages", {k: v for k, v in body.items() if v is not None})
            if code != 200:
                raise Refused(f"Not sent: {out.get('error', code)}")
            if out.get("task"):
                return f"Sent to {out.get('to')} ({out.get('id')}) as task {out['task']}. You'll get its note when it's done or failed."
            return f"Sent to {out.get('to')} ({out.get('id')}).{' Their reply will arrive as a message.' if a.get('expects_reply') else ''}"
        if name == "update_task":
            code, out = self.call("POST", f"/api/tasks/{q(str(a.get('id') or ''))}", {"by": sid, "status": a.get("status"), "note": a.get("note")})
            if code != 200:
                raise Refused(f"Not updated: {out.get('error', code)}")
            t = out.get("task") or {}
            return f"Task {t.get('id')} is {t.get('status')}."
        if name == "task":
            tid = q(str(a.get("id") or ""))
            if a.get("action") == "note" or (not a.get("action") and a.get("text")):
                code, out = self.call("POST", f"/api/tasks/{tid}/note", {"by": sid, "text": a.get("text"), "blocked": bool(a.get("blocked"))})
                if code != 200:
                    raise Refused(f"Not noted: {out.get('error', code)}")
                return f"On {out.get('task')}'s record. Don't message them as well."
            code, out = self.call("GET", f"/api/tasks/{tid}?by={q(sid)}")
            if code != 200:
                raise Refused(f"Not shown: {out.get('error', code)}")
            return json.dumps(out, indent=1)[:12000]
        if name == "close_thread":
            code, out = self.call("POST", f"/api/sessions/{sid}/threads/close", {"ids": [str(x) for x in a.get("ids") or []]})
            if code != 200:
                raise Refused(f"Not closed: {out.get('error', code)}")
            return f"Closed {', '.join(out.get('closed') or []) or 'nothing'}."
        if name == "set_summary":
            self.call("POST", f"/api/sessions/{sid}/heartbeat", {"summary": str(a.get("summary") or ""), "summary_kind": "manual", "inbox": False})
            return "Summary updated."
        if name == "request_spawn":
            body = {"by": sid, **{k: a[k] for k in ("dir", "purpose", "first_prompt", "space", "name", "role", "model", "effort", "agent") if a.get(k)},
                    "worker": bool(a.get("worker"))}
            code, out = self.call("POST", "/api/spawns", body)
            if code != 200:
                raise Refused(f"Not asked: {out.get('error', code)}")
            return f"{out.get('id')} is {out.get('status')}.{out.get('note') or ''} You'll get a message when it's decided or started."
        if name == "retire":
            code, out = self.call("POST", f"/api/sessions/{sid}/retire", {"agent": a.get("agent") or ""})
            if code != 200:
                raise Refused(f"Not retired: {out.get('error', code)}")
            if a.get("agent"):
                return f"{out.get('note')}."
            self.terminate = True
            return "You retire when this turn ends. End the turn now with one line."
        if name in ("set_role", "set_goal", "rename"):
            path, body = {"set_role": ("role", {"role": a.get("role")}), "set_goal": ("goal", {"goal": a.get("goal") or "", "agent": a.get("agent") or ""}),
                          "rename": ("rename", {"name": a.get("name")})}[name]
            code, out = self.call("POST", f"/api/sessions/{sid}/{path}", body)
            if code != 200:
                raise Refused(f"Not changed: {out.get('error', code)}")
            return str(out.get("note") or "Done.")
        if name == "rule":
            if a.get("action") == "add" and a.get("text"):
                code, out = self.call("POST", "/api/rules", {"by": sid, "text": str(a["text"])})
                if code != 200:
                    raise Refused(f"Not proposed: {out.get('error', code)}")
                return f"Rule {(out.get('rule') or {}).get('id', '')} waits for your user's approval."
            return "\n".join(f"- {r}" for r in self.rules()) or "No standing rules."
        if name == "check_approval":
            code, out = self.call("GET", f"/api/approvals/{q(str(a.get('id')))}?message={q(str(a.get('message')))}&by={q(sid)}")
            if code != 200:
                raise Refused(out.get("error") or f"not checked ({code})")
            return json.dumps(out)
        raise Refused(f"unknown tool {name}")


def tools_list():
    return [{"name": n, "description": d, "inputSchema": {"type": "object", "properties": p, **({"required": r} if r else {})}} for n, d, p, r in TOOLS]


def serve_mcp(agent, rd=None, wr=None):
    """MCP over stdio. agent None: not a peerlink session, so no tools."""
    rd, wr = rd or sys.stdin, wr or sys.stdout
    for line in rd:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        mid, method, params = msg.get("id"), msg.get("method", ""), msg.get("params") or {}
        if mid is None:
            continue
        res = {"jsonrpc": "2.0", "id": mid}
        if method == "initialize":
            res["result"] = {"protocolVersion": params.get("protocolVersion") or "2025-06-18", "capabilities": {"tools": {}},
                             "serverInfo": {"name": "peerlink", "version": VERSION}}
        elif method == "tools/list":
            res["result"] = {"tools": tools_list() if agent else []}
        elif method == "tools/call":
            try:
                if not agent:
                    raise Refused("this agy session isn't one peerlink started")
                text, err = agent.tool(str(params.get("name")), params.get("arguments") or {}), False
            except Refused as e:
                text, err = str(e), True
            except Exception as e:
                text, err = f"peerlink: {e}", True
            res["result"] = {"content": [{"type": "text", "text": str(text)}], "isError": err}
        elif method == "ping":
            res["result"] = {}
        else:
            res["error"] = {"code": -32601, "message": f"no method {method}"}
        wr.write(json.dumps(res) + "\n")
        wr.flush()


def main_mcp():
    launch = os.environ.get(ENV, "")
    agent = None
    if launch:
        agent = Agent(launch)
        if agent.whoami():
            agent.serve_hooks()
            try:
                agent.start()
            except Refused as err:
                log(err, "- tools refuse until it registers")
        else:
            log("the daemon doesn't know launch", launch, "- no tools")
            agent = None
    serve_mcp(agent)


def main_hook(event):
    """One hook: hand it to this session's MCP server, print what it says. {} when this isn't a peerlink session."""
    raw = sys.stdin.read()
    launch = os.environ.get(ENV, "")
    if not launch:
        print("{}")
        return
    path = control_path(launch)
    end = time.time() + (20 if event == "SessionStart" else 3)
    ctl = None
    while ctl is None:
        try:
            with open(path) as f:
                ctl = json.load(f)
        except (OSError, ValueError):
            if time.time() > end:
                print("{}")
                return
            time.sleep(0.3)
    try:
        ev = json.loads(raw or "{}")
    except ValueError:
        ev = {}
    req = urllib.request.Request(f"http://127.0.0.1:{ctl['port']}/", data=json.dumps({"event": event, "input": ev}).encode(),
                                 method="POST", headers={"Content-Type": "application/json", "X-Token": ctl["token"]})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            print(r.read().decode() or "{}")
    except (urllib.error.URLError, OSError):
        print("{}")


def main_exec(argv):
    """exec K=V ... -- program args: run program with those set in its environment, as hc run can't, and no shell
    quoting in the way. Its exit code is ours."""
    if "--" not in argv:
        print("usage: peerlink_agy.py exec K=V ... -- program [args]", file=sys.stderr)
        return 2
    cut = argv.index("--")
    env = dict(os.environ)
    for kv in argv[:cut]:
        k, _, v = kv.partition("=")
        env[k] = v
    prog = argv[cut + 1:]
    if os.name != "nt":
        os.execvpe(prog[0], prog, env)
    import signal
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl+C is agy's, in the console both share
    return subprocess.call(prog, env=env)


if __name__ == "__main__":
    if sys.argv[1:2] == ["exec"]:
        sys.exit(main_exec(sys.argv[2:]))
    if sys.argv[1:2] == ["mcp"]:
        main_mcp()
    elif sys.argv[1:2] == ["hook"] and len(sys.argv) > 2:
        main_hook(sys.argv[2])
    else:
        print(__doc__)
