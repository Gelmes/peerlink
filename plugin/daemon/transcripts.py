"""A running agent's Claude Code transcript as chat items, for a paired app's chat view (step 3a of the app API).

Claude Code writes each session to <config dir>/projects/<cwd with every non-alphanumeric as '-'>/<session id>.jsonl,
one JSON record per line. A Tail follows one file by its byte offset and turns records into items:

    {id, role: "user"|"assistant", kind: "text", text, ts, source?}
    {id, role: "assistant", kind: "tool", name, input, summary, ts, result?: {text, isError, truncated}}

A tool's result comes in a later record and patches its item (same id). Each item remembers the offset of the record
that added it and of the one that last changed it, so "everything after offset X" includes tools that finished after X.
"""
import glob
import json
import os
import re
import threading
import time

MAX_TEXT = 20000    # characters of a text item kept
MAX_RESULT = 4000   # of a tool's output
MAX_INPUT = 20000   # of a tool's input (Edit and Write bodies), as JSON
KEEP_S = 900        # a Tail nobody read for this long is dropped


def claude_dir():
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")


def transcript_path(cwd, sid):
    """Where Claude Code keeps session sid started in cwd, or "" when it isn't there."""
    if not re.match(r"^[A-Za-z0-9-]{8,80}$", sid or ""):
        return ""
    base = os.path.join(claude_dir(), "projects")
    if cwd:
        p = os.path.join(base, re.sub(r"[^A-Za-z0-9]", "-", cwd), sid + ".jsonl")
        if os.path.isfile(p):
            return p
    # A long folder name is shortened with a hash, and an agent can move: look in every project folder.
    found = glob.glob(os.path.join(glob.escape(base), "*", sid + ".jsonl"))
    return found[0] if found else ""


def _clip(s, n):
    s = str(s or "")
    return (s[:n], True) if len(s) > n else (s, False)


def _strip_reminders(s):
    return re.sub(r"<system-reminder>[\s\S]*?</system-reminder>", "", s).strip()


def user_source(rec, text):
    """Where a user-role text came from, so an app can style it."""
    if rec.get("isCompactSummary"):
        return "compact"
    if re.match(r"^<hc from=", text):
        return "peer"
    if re.match(r"^<command-(name|message)>", text) or text.startswith("<local-command-stdout>"):
        return "command"
    kind = (rec.get("origin") or {}).get("kind") if isinstance(rec.get("origin"), dict) else None
    if kind and kind != "human":
        return str(kind)
    if "The peerlink plugin sent a message:" in text[:200]:
        return "peerlink"
    return "human"


def clean_user_text(text):
    t = _strip_reminders(text)
    m = re.match(r"^<hc from=\"([^\"]+)\">([\s\S]*?)</hc>$", t)
    if m:
        t = m.group(2).strip()
    m = re.search(r"<command-name>([^<]*)</command-name>(?:[\s\S]*?<command-args>([^<]*)</command-args>)?", t)
    if m:
        t = f"{m.group(1)} {m.group(2) or ''}".strip()
    t = re.sub(r"</?local-command-stdout>", "", t).strip()
    m = re.match(r"^<task-notification>[\s\S]*?<summary>([\s\S]*?)</summary>", t)
    if m:
        t = f"⚙ {m.group(1).strip()}"
    # A message the plugin delivers carries instructions meant for Claude: keep the message.
    t = re.sub(r"\n*\(Reply with send_message[\s\S]*$", "", t)
    t = re.sub(r"^The peerlink plugin sent a message:\n", "", t).strip()
    return t


def result_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text", "") if c.get("type") == "text" else "[image]" if c.get("type") == "image" else ""
                         for c in content if isinstance(c, dict))
    return ""


def slim_input(name, inp):
    """What a chat view draws of a tool's input."""
    inp = inp if isinstance(inp, dict) else {}
    keep = {"Edit": ("file_path", "old_string", "new_string", "replace_all"), "MultiEdit": ("file_path", "edits"),
            "Write": ("file_path", "content"), "Bash": ("command", "description"), "PowerShell": ("command", "description")}
    out = {k: inp[k] for k in keep[name] if k in inp} if name in keep else inp
    if len(json.dumps(out)) > MAX_INPUT:
        return {"_truncated": True, **{k: inp[k] for k in ("file_path", "command", "description") if k in inp}}
    return out


class Tail:
    """One transcript file, read as it grows. Call read() under self.lock."""

    def __init__(self, path, summarize):
        self.path, self.summarize = path, summarize
        self.lock = threading.Lock()
        self.reset()
        self.used = time.time()

    def reset(self):
        self.offset, self.partial, self.items, self.tools = 0, b"", [], {}

    def read(self):
        """Reads what was added since last time; returns False when the file can't be read."""
        try:
            with open(self.path, "rb") as f:
                size = os.fstat(f.fileno()).st_size
                if size < self.offset:
                    self.reset()  # rewritten
                if size == self.offset:
                    return True
                f.seek(self.offset)
                data = f.read(size - self.offset)
        except OSError:
            return False
        start = self.offset - len(self.partial)
        data, self.partial = self.partial + data, b""
        pos = 0
        while True:
            nl = data.find(b"\n", pos)
            if nl < 0:
                self.partial = data[pos:]
                break
            line = data[pos:nl]
            at = start + pos
            pos = nl + 1
            if line.strip():
                try:
                    rec = json.loads(line.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    self.push(rec, at)
        self.offset = size
        return True

    @property
    def end(self):
        """The offset of the last whole line read: a cursor never points into a half-written record."""
        return self.offset - len(self.partial)

    def push(self, rec, at):
        if rec.get("isSidechain") or rec.get("isMeta"):
            return
        ts = rec.get("timestamp")
        msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
        content = msg.get("content")
        uuid = str(rec.get("uuid") or f"o{at}")

        def add(item):
            item["_at"] = item["_ch"] = at
            self.items.append(item)

        if rec.get("type") == "user":
            if isinstance(content, str):
                text = clean_user_text(content)
                if text:
                    add({"id": uuid, "role": "user", "kind": "text", "text": _clip(text, MAX_TEXT)[0], "ts": ts,
                         "source": user_source(rec, content)})
            elif isinstance(content, list):
                for i, c in enumerate(content):
                    if not isinstance(c, dict):
                        continue
                    if c.get("type") == "tool_result":
                        item = self.tools.get(c.get("tool_use_id"))
                        if item is not None:
                            text, cut = _clip(result_text(c.get("content")), MAX_RESULT)
                            item["result"] = {"text": text, "truncated": cut, "isError": bool(c.get("is_error"))}
                            item["_ch"] = at
                    elif c.get("type") == "text":
                        text = clean_user_text(str(c.get("text") or ""))
                        if text:
                            add({"id": f"{uuid}:{i}", "role": "user", "kind": "text", "text": _clip(text, MAX_TEXT)[0],
                                 "ts": ts, "source": user_source(rec, str(c.get("text") or ""))})
        elif rec.get("type") == "assistant" and isinstance(content, list):
            for i, c in enumerate(content):
                if not isinstance(c, dict):
                    continue
                if c.get("type") == "text" and str(c.get("text") or "").strip():
                    add({"id": f"{uuid}:{i}", "role": "assistant", "kind": "text",
                         "text": _clip(str(c["text"]).strip(), MAX_TEXT)[0], "ts": ts})
                elif c.get("type") == "tool_use" and c.get("id"):
                    name = str(c.get("name") or "")
                    item = {"id": str(c["id"]), "role": "assistant", "kind": "tool", "name": name,
                            "input": slim_input(name, c.get("input")), "summary": self.summarize(name, c.get("input")), "ts": ts}
                    self.tools[item["id"]] = item
                    add(item)

    def since(self, after, limit):
        """(items added or changed at or after offset `after`, in order, at most `limit` of the latest; whether
        older ones were left out)."""
        out = [x for x in self.items if x["_ch"] >= after] if after else self.items
        gap = len(out) > limit
        out = out[-limit:]
        return [{k: v for k, v in x.items() if not k.startswith("_")} for x in out], gap


class Transcripts:
    """Every Tail this daemon follows, by session id."""

    def __init__(self, summarize):
        self.summarize = summarize
        self.tails = {}
        self.lock = threading.Lock()

    def tail(self, sid, cwd):
        """The Tail for session sid, read up to now, or None when its transcript isn't found."""
        now = time.time()
        with self.lock:
            for k in [k for k, t in self.tails.items() if now - t.used > KEEP_S and k != sid]:
                self.tails.pop(k)
            t = self.tails.get(sid)
        if t is None:
            path = transcript_path(cwd, sid)
            if not path:
                return None
            t = Tail(path, self.summarize)
            with self.lock:
                t = self.tails.setdefault(sid, t)
        t.used = now
        with t.lock:
            if not t.read():
                with self.lock:
                    self.tails.pop(sid, None)
                return None
        return t

    def page(self, sid, cwd, cursor, limit=200):
        """{items, cursor, sid, reset?, gap?} for session sid after `cursor` ("<sid>.<offset>", or "" for the latest
        `limit`). A cursor from another session (after /clear or a resume) gives the latest of this one, with reset."""
        t = self.tail(sid, cwd)
        csid, _, off = str(cursor or "").rpartition(".")
        after = int(off) if off.isdigit() and csid == sid else 0
        reset = bool(cursor) and csid != sid
        if t is None:
            return {"items": [], "cursor": f"{sid}.0", "sid": sid, **({"reset": True} if reset else {})}
        with t.lock:
            items, gap = t.since(after, limit)
            end = t.end
        return {"items": items, "cursor": f"{sid}.{end}", "sid": sid,
                **({"reset": True} if reset else {}), **({"gap": True} if gap else {})}
