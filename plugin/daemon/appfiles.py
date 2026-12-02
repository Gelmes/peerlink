"""Read-only files for a paired app (step 5 of the app API): open a file an agent attached or named, or browse a
folder. A port of phone-companion's server/files.js, with the same shapes:

    view: {path, kind: "dir", up, entries: [{name, dir, size, mtime}], more}
          {path, kind: "text"|"markdown"|"image"|"pdf"|"binary", up, size, mtime, text?, truncated?}
    raw:  (bytes, content type, file name)

Only inside the roots it's given (the folders you list, else the folders your agents run in), and never a secret: a
deny-list of key, credential and token files and folders. Paths are resolved through symlinks before either check, so a
link can't lead out. mtime is in ms, as the app's own.
"""
import os
import re

TEXT_MAX = 1 << 20  # text shown inline: the first 1 MB
RAW_MAX = 20 << 20  # a download is read into memory whole
LIST_MAX = 2000

DENY_DIRS = (".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker", ".peerlink", ".config/gh", ".password-store")
DENY_FILES = [re.compile(p, re.I) for p in (
    r"^\.env(\..*)?$", r"\.(pem|key|p12|pfx|kdbx|ppk|keystore|jks)$", r"^id_(rsa|dsa|ecdsa|ed25519)(\.pub)?$",
    r"^\.?credentials(\.json)?$", r"^\.netrc$", r"^_netrc$", r"^\.git-credentials$", r"^\.npmrc$", r"^\.pypirc$",
    r"^\.pgpass$", r"^secrets?\.(json|ya?ml|toml)$")]

IMAGE = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp",
         ".svg": "image/svg+xml", ".bmp": "image/bmp"}
OTHER = {".pdf": "application/pdf", ".json": "application/json", ".html": "text/plain; charset=utf-8",
         ".htm": "text/plain; charset=utf-8"}
# Never let an SVG or HTML file run as a page on the daemon's origin.
RAW_HEADERS = {"Content-Security-Policy": "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; sandbox",
               "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-cache"}


class FileError(Exception):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status = status


def _real(p):
    return os.path.normcase(os.path.realpath(p))


def _inside(path, root):
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def denied(real, home, deny_abs=()):
    """Whether a resolved path is a secret, or inside a folder of them."""
    low = os.path.normcase(real)
    if any(_inside(low, os.path.normcase(d)) for d in deny_abs):
        return True
    parts = [s.lower() for s in low.replace("\\", "/").split("/") if s]
    joined = "/" + "/".join(parts) + "/"
    if any("/" + d + "/" in joined for d in DENY_DIRS):
        return True
    return any(r.search(os.path.basename(real)) for r in DENY_FILES)


def resolve(p, base, roots, home, deny_abs=()):
    """A path, absolute or relative to base (an agent's folder) or a root, to its real absolute path inside one of the
    roots, or FileError."""
    if not isinstance(p, str) or not p.strip():
        raise FileError(400, "no path")
    q = p.strip().strip("\"'`")
    if q == "~" or q.startswith(("~/", "~\\")):
        q = home + q[1:]
    if os.name == "nt" and re.match(r"^/[a-zA-Z]/", q):  # /c/Users/... (Git Bash)
        q = q[1] + ":" + q[2:]
    tries = [q] if os.path.isabs(q) else list(dict.fromkeys(os.path.join(r, q) for r in [base or ""] + list(roots) if r))
    real = next((os.path.realpath(t) for t in tries if os.path.exists(t)), None)
    if not real:
        raise FileError(404, "not found")
    real_roots = [_real(r) for r in roots if r and os.path.isdir(r)]
    if not any(_inside(os.path.normcase(real), r) for r in real_roots):
        raise FileError(403, "outside the folders apps may read (Settings › Files for apps)")
    if denied(real, home, deny_abs):
        raise FileError(403, "this file is on the deny-list (secrets)")
    return real


def _kind(path, head):
    ext = os.path.splitext(path)[1].lower()
    if ext in IMAGE:
        return "image"
    if ext == ".pdf":
        return "pdf"
    if b"\0" in head[:8000]:
        return "binary"
    return "markdown" if ext in (".md", ".markdown") else "text"


def view(p, base, roots, home, deny_abs=()):
    real = resolve(p, base, roots, home, deny_abs)
    parent = os.path.dirname(real)
    real_roots = [_real(r) for r in roots if r and os.path.isdir(r)]
    up = parent if parent != real and any(_inside(os.path.normcase(parent), r) for r in real_roots) else None
    if os.path.isdir(real):
        try:
            names = os.listdir(real)
        except OSError:
            raise FileError(403, "can't list that folder")
        names = [n for n in names if not denied(os.path.join(real, n), home, deny_abs)]
        entries = []
        for n in names[:LIST_MAX]:
            full = os.path.join(real, n)
            try:
                st = os.stat(full)
                isdir = os.path.isdir(full)
                entries.append({"name": n, "dir": isdir, "size": None if isdir else st.st_size, "mtime": int(st.st_mtime * 1000)})
            except OSError:
                entries.append({"name": n, "dir": False, "size": None, "mtime": None})
        entries.sort(key=lambda e: (not e["dir"], _natural(e["name"])))
        return {"path": real, "kind": "dir", "up": up, "entries": entries, "more": max(0, len(names) - LIST_MAX)}
    st = os.stat(real)
    with open(real, "rb") as f:
        head = f.read(TEXT_MAX)
    kind = _kind(real, head)
    out = {"path": real, "kind": kind, "up": up, "size": st.st_size, "mtime": int(st.st_mtime * 1000)}
    if kind in ("text", "markdown"):
        out["text"] = head.decode("utf-8", "replace").replace("\r\n", "\n")
        out["truncated"] = st.st_size > TEXT_MAX
    return out


def raw(p, base, roots, home, deny_abs=()):
    """(bytes, content type, headers) for the file itself: images inline, anything else as a download."""
    real = resolve(p, base, roots, home, deny_abs)
    if not os.path.isfile(real):
        raise FileError(400, "not a file")
    if os.path.getsize(real) > RAW_MAX:
        raise FileError(413, "file too large")
    ext = os.path.splitext(real)[1].lower()
    with open(real, "rb") as f:
        data = f.read()
    name = re.sub(r'["\\\r\n]', "_", os.path.basename(real))
    inline = ext in IMAGE or ext == ".pdf"
    return data, IMAGE.get(ext) or OTHER.get(ext) or "application/octet-stream", \
        {**RAW_HEADERS, "Content-Disposition": f'{"inline" if inline else "attachment"}; filename="{name}"'}


def _natural(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]
