"""Slash commands for a paired app's command picker (step 5 of the app API): what you typed before (Claude Code's own
prompt history, ~/.claude/history.jsonl, arguments included) and what is available (built-ins, personal, project,
claude.ai and plugin skills and commands). Read-only. Shapes match the app's own (phone-companion server/commands.js):

    {recent: [{text, count, here}], available: [{name, desc, source}]}
"""
import json
import os
import re


def claude_dir():
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")


# Claude Code's built-in commands, with short descriptions.
BUILTIN = [
    ("clear", "Start a new conversation (clears context)"), ("compact", "Summarize the conversation to free context"),
    ("context", "Show what fills the context window"), ("resume", "Resume an earlier conversation"),
    ("rewind", "Go back to an earlier point"), ("model", "Change the model"), ("fast", "Toggle fast mode"),
    ("usage", "Plan usage and limits"), ("cost", "Tokens and cost of this session"),
    ("status", "Version, model, account, connections"), ("mcp", "Manage MCP servers (and log in to them)"),
    ("login", "Log in"), ("logout", "Log out"), ("config", "Settings"), ("permissions", "Allow / deny rules"),
    ("hooks", "Manage hooks"), ("agents", "Manage subagents"), ("plugin", "Manage plugins"),
    ("reload-plugins", "Reload plugins"), ("memory", "Edit memory files"), ("init", "Write a CLAUDE.md for this repo"),
    ("add-dir", "Add a working folder"), ("rename", "Rename this session"), ("export", "Export the conversation"),
    ("todos", "Show the todo list"), ("tasks", "Background tasks"), ("doctor", "Check the installation"),
    ("help", "Help"), ("exit", "Quit Claude Code"),
]


def _short(s):
    s = str(s or "")
    return s[:107] + "…" if len(s) > 110 else s


def frontmatter(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            head = f.read(4000)
    except OSError:
        return {}
    m = re.match(r"^---\r?\n([\s\S]*?)\r?\n---", head)
    out = {}
    for line in (m.group(1).splitlines() if m else []):
        kv = re.match(r"^(name|description):\s*(.*)$", line)
        if kv:
            out[kv.group(1)] = re.sub(r"^['\"]|['\"]$", "", kv.group(2)).strip()
    return out


def _scan(d, prefix, source, out):
    """Skills (<d>/skills/<name>/SKILL.md) and commands (<d>/commands/<name>.md) under a .claude folder."""
    try:
        names = sorted(os.listdir(os.path.join(d, "skills")))
    except OSError:
        names = []
    for n in names:
        f = os.path.join(d, "skills", n, "SKILL.md")
        if os.path.isfile(f):
            fm = frontmatter(f)
            out.append({"name": prefix + (fm.get("name") or n), "desc": _short(fm.get("description")), "source": source})
    try:
        names = sorted(os.listdir(os.path.join(d, "commands")))
    except OSError:
        names = []
    for n in names:
        f = os.path.join(d, "commands", n)
        if n.endswith(".md") and os.path.isfile(f):
            out.append({"name": prefix + n[:-3], "desc": _short(frontmatter(f).get("description")), "source": source})


def available(cwd):
    home, cdir = os.path.expanduser("~"), claude_dir()
    out = [{"name": n, "desc": d, "source": "built-in"} for n, d in BUILTIN]
    _scan(cdir, "", "personal", out)
    synced = os.path.join(cdir, "skills", "synced")
    try:
        groups = sorted(os.listdir(synced))
    except OSError:
        groups = []
    for g in groups:
        if g.startswith("."):
            continue
        try:
            names = sorted(os.listdir(os.path.join(synced, g)))
        except OSError:
            continue
        for n in names:
            f = os.path.join(synced, g, n, "SKILL.md")
            if os.path.isfile(f):
                fm = frontmatter(f)
                out.append({"name": f"anthropic-skills:{fm.get('name') or n}", "desc": _short(fm.get("description")), "source": "claude.ai"})
    if cwd:
        d = os.path.abspath(cwd)
        for _ in range(6):  # the project's folder and its parents: Claude Code reads .claude/ up the tree
            if os.path.normcase(d) != os.path.normcase(home):
                _scan(os.path.join(d, ".claude"), "", os.path.basename(d) or d, out)
            up = os.path.dirname(d)
            if up == d:
                break
            d = up
    try:
        with open(os.path.join(cdir, "plugins", "installed_plugins.json"), encoding="utf-8") as f:
            inst = json.load(f)
        for key, lst in (inst.get("plugins") or {}).items():
            plugin = key.split("@")[0]
            for p in (lst if isinstance(lst, list) else [lst]):
                if isinstance(p, dict) and p.get("installPath"):
                    _scan(p["installPath"], f"{plugin}:", f"plugin {plugin}", out)
    except (OSError, ValueError, AttributeError):
        pass
    seen, uniq = set(), []
    for c in out:
        if c["name"] not in seen:
            seen.add(c["name"])
            uniq.append(c)
    return uniq


def recent(cwd, limit=20, known=None):
    """Slash commands from Claude Code's prompt history, one per distinct text, those typed in this project first,
    then newest first."""
    try:
        with open(os.path.join(claude_dir(), "history.jsonl"), "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 2_000_000))
            lines = f.read().decode("utf-8", "replace").split("\n")
    except OSError:
        return []

    def norm(p):
        return str(p or "").replace("\\", "/").rstrip("/").lower()
    known = known if known is not None else {c["name"] for c in available(cwd)}
    here = norm(cwd)
    items = {}
    for line in lines:
        if '"display"' not in line or not re.search(r'"display":\s*"/', line):
            continue
        try:
            h = json.loads(line)
        except ValueError:
            continue
        text = str(h.get("display") or "").strip()
        m = re.match(r"^/([A-Za-z][\w:.-]*)(?: (.*))?$", text)
        if not m or len(text) > 200 or "\n" in text:
            continue
        # A prompt that only starts with "/" ("/can you ..."): an unknown name and a sentence after it.
        if m.group(1) not in known and len((m.group(2) or "").split()) > 2:
            continue
        it = items.setdefault(text, {"text": text, "count": 0, "ts": 0, "here": False})
        it["count"] += 1
        it["ts"] = max(it["ts"], h.get("timestamp") or 0)
        it["here"] = it["here"] or (bool(here) and norm(h.get("project")) == here)
    ranked = sorted(items.values(), key=lambda x: (not x["here"], -x["ts"]))[:limit]
    return [{"text": x["text"], "count": x["count"], "here": x["here"]} for x in ranked]


def commands_for(cwd):
    avail = available(cwd)
    return {"recent": recent(cwd, known={c["name"] for c in avail}), "available": avail}
