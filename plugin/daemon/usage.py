"""Claude Code token usage for a paired app (step 5 of the app API), from the transcripts in ~/.claude/projects: every
assistant line carries message.usage. Read-only. A port of phone-companion's server/usage.js, with the same shapes:

    {now, last5h, today, week, days: [{date, start, total, out, cr}]}

where last5h, today and week are {in, out, cw, cr, total, models: [{name, in, out, cw, cr, total}], projects: [...]}.

Files are scanned from where the last scan stopped, into hourly buckets kept for 35 days. Offsets and buckets are kept
in a cache file, so a restart doesn't read hundreds of MB again. A scan holds its own lock, never the daemon's.
"""
import json
import os
import threading
import time
from datetime import datetime, timezone

KEEP_S = 35 * 86400
CHUNK = 4 << 20
FRESH_S = 30

_lock = threading.Lock()
_state = {"path": "", "cache": None, "last_scan": 0.0}


def claude_dir():
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")


def _load(path):
    if _state["path"] != path or _state["cache"] is None:
        try:
            with open(path, encoding="utf-8") as f:
                cache = json.load(f)
            if not isinstance(cache.get("files"), dict) or not isinstance(cache.get("hours"), dict):
                raise ValueError
        except (OSError, ValueError):
            cache = {"files": {}, "hours": {}}
        _state.update(path=path, cache=cache, last_scan=0.0)
    return _state["cache"]


def _save(path, cache):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache, f)
    os.replace(tmp, path)


def _walk(root):
    out = []
    for d, _, names in os.walk(root):
        out += [os.path.join(d, n) for n in names if n.endswith(".jsonl")]
    return out


def _add4(arr, v):
    for i in range(4):
        arr[i] += v[i]


def _hour_key(ts):
    return datetime.fromtimestamp(int(ts // 3600) * 3600, timezone.utc).strftime("%Y-%m-%dT%H:00:00.000Z")


def _parse_ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _folder_name(cwd):
    return cwd.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1] or cwd


def _record(cache, rec, now):
    msg = rec.get("message") or {}
    u = msg.get("usage") if isinstance(msg, dict) else None
    if not isinstance(u, dict) or rec.get("type") != "assistant":
        return
    ts = _parse_ts(rec.get("timestamp"))
    if not ts or now - ts > KEEP_S:
        return
    v = [int(u.get(k) or 0) for k in ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")]
    if not any(v):
        return
    b = cache["hours"].setdefault(_hour_key(ts), {"in": 0, "out": 0, "cw": 0, "cr": 0, "models": {}, "projects": {}})
    b["in"] += v[0]
    b["out"] += v[1]
    b["cw"] += v[2]
    b["cr"] += v[3]
    model = str(msg.get("model") or "unknown")
    if model == "<synthetic>":
        return
    model = model[len("claude-"):] if model.startswith("claude-") else model
    _add4(b["models"].setdefault(model, [0, 0, 0, 0]), v)
    cwd = rec.get("cwd")
    _add4(b["projects"].setdefault(_folder_name(cwd) if cwd else "unknown", [0, 0, 0, 0]), v)


def _scan_file(cache, path, now):
    """Read what's new in one transcript. A reply is split over several lines that repeat its message id and usage:
    each id counts once (they're adjacent)."""
    try:
        st = os.stat(path)
    except OSError:
        return
    f = cache["files"].setdefault(path, {"off": 0, "lastId": None})
    if st.st_size < f["off"]:  # rewritten: start over
        f.update(off=0, lastId=None)
    if st.st_size == f["off"]:
        return
    if f["off"] == 0 and now - st.st_mtime > KEEP_S:  # old file: skip it
        f["off"] = st.st_size
        return
    with open(path, "rb") as fh:
        fh.seek(f["off"])
        pos, carry = f["off"], b""
        while pos < st.st_size:
            buf = fh.read(min(CHUNK, st.st_size - pos))
            if not buf:
                break
            pos += len(buf)
            lines = (carry + buf).split(b"\n")
            carry = lines.pop()  # a partial last line: next time
            for line in lines:
                if b'"usage"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                mid = (rec.get("message") or {}).get("id") if isinstance(rec.get("message"), dict) else None
                if mid and mid == f["lastId"]:
                    continue
                if mid:
                    f["lastId"] = mid
                _record(cache, rec, now)
        f["off"] = pos - len(carry)


def scan(cache_path, now=None):
    """Bring the cache up to date. Called with _lock held."""
    now = time.time() if now is None else now
    cache = _load(cache_path)
    files = _walk(os.path.join(claude_dir(), "projects"))
    for p in files:
        _scan_file(cache, p, now)
    live = set(files)
    for k in [k for k in cache["files"] if k not in live]:
        del cache["files"][k]
    cutoff = now - KEEP_S
    for h in [h for h in cache["hours"] if _parse_ts(h) < cutoff]:
        del cache["hours"][h]
    try:
        _save(cache_path, cache)
    except OSError:
        pass
    _state["last_scan"] = time.time()


def _total(o):
    return o["in"] + o["out"] + o["cw"]  # tokens that count toward work; cache reads are shown apart


def _sum(cache, start, end=float("inf")):
    out = {"in": 0, "out": 0, "cw": 0, "cr": 0, "models": {}, "projects": {}}
    for h, b in cache["hours"].items():
        t = _parse_ts(h)
        if t < start or t >= end:
            continue
        for k in ("in", "out", "cw", "cr"):
            out[k] += b[k]
        for key in ("models", "projects"):
            for name, v in b[key].items():
                _add4(out[key].setdefault(name, [0, 0, 0, 0]), v)

    def rank(o):
        rows = [{"name": n, "in": v[0], "out": v[1], "cw": v[2], "cr": v[3], "total": v[0] + v[1] + v[2]} for n, v in o.items()]
        return sorted(rows, key=lambda r: -r["total"])
    return {"in": out["in"], "out": out["out"], "cw": out["cw"], "cr": out["cr"], "total": _total(out),
            "models": rank(out["models"]), "projects": rank(out["projects"])}


def _local_midnight(now):
    d = datetime.fromtimestamp(now)
    return d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def summary(cache_path, now=None):
    """The app's usage view. Scans first when the last scan is older than 30 s. Times are ms, as the app's own."""
    with _lock:
        cache = _load(cache_path)
        if time.time() - _state["last_scan"] > FRESH_S:
            scan(cache_path, now)
        now = time.time() if now is None else now
        today0 = _local_midnight(now)
        days = []
        for i in range(6, -1, -1):
            start = today0 - i * 86400  # DST moves it an hour twice a year: fine for bars
            s = _sum(cache, start, start + 86400)
            days.append({"date": datetime.fromtimestamp(start, timezone.utc).strftime("%Y-%m-%d"), "start": int(start * 1000),
                         "total": s["total"], "out": s["out"], "cr": s["cr"]})
        return {"now": int(now * 1000), "last5h": _sum(cache, now - 5 * 3600), "today": _sum(cache, today0),
                "week": _sum(cache, today0 - 6 * 86400), "days": days}
