"""A read-only look at an agent's git repo for a paired app's diff view (step 5 of the app API): uncommitted changes
(staged, unstaged, new files) and recent commits, as per-file patches. Only fixed, read-only git commands run, with no
external diff tool, pager or hooks. Shapes match the app's own (phone-companion server/diff.js):

    {root, branch, files: [{path, from?, status: A|M|D|R, source: staged|unstaged|new|commit, binary, add, del,
                            lines, truncated, tooBig?}], moreUntracked}
    {root, branch, commits: [{sha, full, subject, author, ts, add, del, files}]}
    {root, branch, commit: {sha, subject, author, ts, body}, files: [...]}
"""
import os
import re
import shutil
import subprocess

MAX_FILE_LINES = 4000       # per file; the rest is cut, with the full count in `truncated`
MAX_UNTRACKED = 30          # new files shown with their content
MAX_UNTRACKED_BYTES = 256 * 1024
MAX_OUTPUT = 16 << 20


class GitError(Exception):
    def __init__(self, msg, status=409):
        super().__init__(msg)
        self.status = status


def git(cwd, *args):
    exe = shutil.which("git")
    if not exe:
        raise GitError("git isn't installed here")
    env = {**os.environ, "GIT_PAGER": "cat", "GIT_EXTERNAL_DIFF": "", "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"}
    try:
        r = subprocess.run([exe, "-C", cwd, "-c", "core.quotepath=off", "-c", "core.fsmonitor=false", *args],
                           capture_output=True, timeout=15, env=env)
    except subprocess.TimeoutExpired:
        raise GitError("git took too long")
    except OSError as err:
        raise GitError(str(err))
    if r.returncode != 0:
        raise GitError((r.stderr.decode("utf-8", "replace").strip() or f"git exited with {r.returncode}")[:300])
    if len(r.stdout) > MAX_OUTPUT:
        return r.stdout[:MAX_OUTPUT].decode("utf-8", "replace")
    return r.stdout.decode("utf-8", "replace")


def parse_patch(text, source):
    """`git diff` / `git show` output as one entry per file."""
    files = []
    for chunk in re.split(r"^(?=diff --git )", str(text).replace("\r", ""), flags=re.M):
        if not chunk.startswith("diff --git "):
            continue
        lines = chunk.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        m = re.match(r"^diff --git a/(.*) b/(.*)$", lines[0])
        frm, to = (m.group(1), m.group(2)) if m else ("", "")
        status, binary, i = "M", False, 1
        while i < len(lines) and not lines[i].startswith("@@"):
            ln = lines[i]
            if ln.startswith("new file"):
                status = "A"
            elif ln.startswith("deleted file"):
                status = "D"
            elif ln.startswith("rename from "):
                frm, status = ln[12:], "R"
            elif ln.startswith("rename to "):
                to = ln[10:]
            elif ln.startswith("Binary files"):
                binary = True
            elif ln.startswith("--- a/"):
                frm = ln[6:]
            elif ln.startswith("+++ b/"):
                to = ln[6:]
            i += 1
        body = lines[i:]
        add = sum(1 for ln in body if ln[:1] == "+")
        dele = sum(1 for ln in body if ln[:1] == "-")
        cut = len(body) > MAX_FILE_LINES
        f = {"path": frm if status == "D" else to, "status": status, "source": source, "binary": binary, "add": add, "del": dele,
             "lines": body[:MAX_FILE_LINES] if cut else body, "truncated": len(body) if cut else 0}
        if status == "R":
            f["from"] = frm
        files.append(f)
    return files


def untracked_file(root, rel):
    """A new file as an all-added patch; None when it isn't a file inside the repo."""
    path = os.path.realpath(os.path.join(root, rel))
    if not path.startswith(os.path.realpath(root) + os.sep) or not os.path.isfile(path):
        return None
    size = os.path.getsize(path)
    base = {"path": rel, "status": "A", "source": "new", "binary": False, "add": 0, "del": 0, "lines": [], "truncated": 0}
    if size > MAX_UNTRACKED_BYTES:
        return {**base, "tooBig": size}
    with open(path, "rb") as fh:
        data = fh.read()
    if b"\0" in data:
        return {**base, "binary": True}
    text = data.decode("utf-8", "replace").replace("\r", "")
    if text.endswith("\n"):
        text = text[:-1]
    body = [] if text == "" else ["+" + ln for ln in text.split("\n")]
    cut = len(body) > MAX_FILE_LINES
    return {**base, "add": len(body), "lines": [f"@@ -0,0 +1,{len(body)} @@", *(body[:MAX_FILE_LINES] if cut else body)],
            "truncated": len(body) if cut else 0}


def repo_info(cwd):
    if not cwd or not os.path.isdir(cwd):
        raise GitError("the agent's folder isn't here")
    try:
        root = git(cwd, "rev-parse", "--show-toplevel").strip()
    except GitError:
        raise GitError("the agent's folder isn't in a git repo")
    try:
        branch = git(root, "rev-parse", "--abbrev-ref", "HEAD").strip()
    except GitError:
        branch = ""
    return os.path.normpath(root), branch


def working_tree(cwd):
    root, branch = repo_info(cwd)
    staged = git(root, "diff", "--cached", "--no-color", "--no-ext-diff", "--no-textconv", "-M", "-U3")
    unstaged = git(root, "diff", "--no-color", "--no-ext-diff", "--no-textconv", "-M", "-U3")
    status = git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    untracked = [e[3:] for e in status.split("\0") if e.startswith("?? ")]
    files = parse_patch(staged, "staged") + parse_patch(unstaged, "unstaged")
    for rel in untracked[:MAX_UNTRACKED]:
        f = untracked_file(root, rel)
        if f:
            files.append(f)
    return {"root": root, "branch": branch, "files": files, "moreUntracked": max(0, len(untracked) - MAX_UNTRACKED)}


def commits(cwd, n=15):
    root, branch = repo_info(cwd)
    try:
        out = git(root, "log", f"-{max(1, min(100, int(n)))}", "--format=%h%x1f%H%x1f%s%x1f%an%x1f%ct", "--shortstat")
    except GitError:
        out = ""  # a repo with no commits yet
    items = []
    for line in out.replace("\r", "").split("\n"):
        if "\x1f" in line:
            sha, full, subject, author, ct = (line.split("\x1f") + [""] * 5)[:5]
            items.append({"sha": sha, "full": full, "subject": subject, "author": author, "ts": int(ct or 0), "add": 0, "del": 0, "files": 0})
        elif line.strip() and items:
            m = re.search(r"(\d+) files? changed(?:, (\d+) insertions?\(\+\))?(?:, (\d+) deletions?\(-\))?", line)
            if m:
                items[-1].update(files=int(m.group(1)), add=int(m.group(2) or 0), **{"del": int(m.group(3) or 0)})
    return {"root": root, "branch": branch, "commits": items}


def commit(cwd, sha):
    if not re.match(r"^[0-9a-fA-F]{4,40}$", str(sha or "")):
        raise GitError("bad commit id", 400)
    root, branch = repo_info(cwd)
    meta = (git(root, "show", "-s", "--format=%h%x1f%s%x1f%an%x1f%ct%x1f%b", sha).split("\x1f") + [""] * 5)[:5]
    patch = git(root, "show", "--no-color", "--no-ext-diff", "--no-textconv", "-M", "-U3", "--format=", sha)
    return {"root": root, "branch": branch,
            "commit": {"sha": meta[0], "subject": meta[1], "author": meta[2], "ts": int(meta[3].strip() or 0), "body": meta[4].strip()},
            "files": parse_patch(patch, "commit")}
