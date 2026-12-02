"""Live terminals for paired apps (step 4 of the app API): a ticket, then a WebSocket bridged to `hc attach` in a
pseudo-terminal (termpty.py, websock.py). A fake hc's attach prints its history line and echoes what it's typed.
Run: python3 -m unittest discover -s plugin/daemon -p test_terms.py"""
import base64
import json
import os
import socket
import stat
import struct
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from rig import Rig  # noqa: E402
import termpty  # noqa: E402
import test_clients  # noqa: E402

FAKE_HC = r'''
import json, os, sys
d = os.environ["FAKE_HC_DIR"]
args = sys.argv[1:]
with open(os.path.join(d, "calls.log"), "a", encoding="utf-8") as f:
    f.write(json.dumps(args) + "\n")
if args[:1] == ["ls"]:
    print(json.dumps({"terminals": [{"address": "t9", "agent": "claude-code", "cwd": "/x", "state": "live", "status": "idle", "where": "Center / builder"},
                                    {"address": "t5", "agent": "", "cwd": "/y", "state": "live", "status": "idle", "where": "Center / shell"}]}))
    sys.exit(0)
if args[:1] == ["attach"]:
    sys.stdout.write("HISTORY " + args[-1] + "\n")
    sys.stdout.flush()
    for line in sys.stdin:
        sys.stdout.write("GOT:" + line.strip() + "\n")
        sys.stdout.flush()
    sys.exit(0)
sys.exit(1)
'''


class Client:
    """A WebSocket client, enough to talk to the daemon: masked frames out, whole frames in."""

    def __init__(self, port, path, headers=None):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=10)
        key = base64.b64encode(os.urandom(16)).decode()
        extra = "".join(f"{k}: {v}\r\n" for k, v in (headers or {}).items())
        self.sock.sendall((f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                           f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n{extra}\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(1)
            if not chunk:
                break
            head += chunk
        self.status = int(head.split(b" ")[1]) if head else 0
        self.buf = b""

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise EOFError
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def frame(self):
        b1, b2 = self._read(2)
        n = b2 & 0x7F
        if n == 126:
            n = struct.unpack(">H", self._read(2))[0]
        elif n == 127:
            n = struct.unpack(">Q", self._read(8))[0]
        return b1 & 0x0F, self._read(n)

    def send(self, obj):
        data = json.dumps(obj).encode()
        mask = os.urandom(4)
        n = len(data)
        head = bytes([0x81, 0x80 | n]) if n < 126 else bytes([0x81, 0x80 | 126]) + struct.pack(">H", n)
        self.sock.sendall(head + mask + bytes(b ^ mask[i & 3] for i, b in enumerate(data)))

    def until(self, text, timeout=10):
        """Reads output until `text` shows; everything read."""
        seen, end = b"", time.time() + timeout
        self.sock.settimeout(timeout)
        while time.time() < end:
            op, data = self.frame()
            if op == 2:
                seen += data
                if text.encode() in seen:
                    return seen
            elif op == 8:
                break
        raise AssertionError(f"{text!r} never showed; got {seen[-500:]!r}")

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


@unittest.skipUnless(termpty.available(), "no pseudo-terminal here")
class PtyTest(unittest.TestCase):
    def test_a_program_runs_in_a_terminal_of_the_size_asked(self):
        code = "import shutil,sys; c,r = shutil.get_terminal_size(); print('SIZE', c, r); print('IN', sys.stdin.readline().strip())"
        p = termpty.Pty([sys.executable, "-c", code], cols=91, rows=33)
        out = b""
        while b"SIZE" not in out:
            out += p.read()
        p.write(b"typed\r")
        while True:
            d = p.read()
            if not d:
                break
            out += d
        self.assertIn(b"SIZE 91 33", out)
        self.assertIn(b"IN typed", out)
        self.assertEqual(p.exit_code, 0)
        p.close()


@unittest.skipUnless(termpty.available(), "no pseudo-terminal here")
class LiveTerminalTest(unittest.TestCase):
    app = test_clients.ClientTest.app

    def setUp(self, terminals=True):
        self.hc = tempfile.mkdtemp(prefix="peerlink-fake-hc-")
        script = os.path.join(self.hc, "fake_hc.py")
        with open(script, "w", encoding="utf-8") as f:
            f.write(FAKE_HC)
        if os.name == "nt":
            with open(os.path.join(self.hc, "hc.cmd"), "w") as f:
                f.write(f'@"{sys.executable}" "{script}" %*\n')
        else:
            exe = os.path.join(self.hc, "hc")
            with open(exe, "w") as f:
                f.write(f"#!{sys.executable}\n" + FAKE_HC)
            os.chmod(exe, os.stat(exe).st_mode | stat.S_IEXEC)
        self.rig = Rig(config={"use_herdr": False, "app_terminals": terminals},
                       env={"PATH": self.hc + os.pathsep + os.environ.get("PATH", ""), "FAKE_HC_DIR": self.hc})
        self.rig.__enter__()
        self.addCleanup(self.rig.__exit__, None, None, None)
        self.sid = "11111111-2222-3333-4444-555555555555"
        self.rig.call("POST", "/api/sessions", {"id": self.sid, "name": "builder", "cwd": self.rig.folder("builder"),
                                                "plugin": "rig", "terminal": "hc:t9@123"})

    def paired(self, scope, origin=None):
        inv = self.rig.user("POST", "/api/clients/invites", {"scopes": [scope]})
        body = {"name": f"app-{scope}", "invite": inv["invite"], "scopes": [scope], **({"origin": origin} if origin else {})}
        code, out = self.app("POST", "/register", body=body)
        self.assertEqual(code, 200, out)
        return out["token"]

    def calls(self):
        with open(os.path.join(self.hc, "calls.log"), encoding="utf-8") as f:
            return [json.loads(x) for x in f if x.strip()]

    def connect(self, path, headers=None):
        c = Client(self.rig.port, path, headers)
        self.addCleanup(c.close)
        return c

    def test_drive_types_into_the_terminal_and_a_ticket_works_once(self):
        drive = self.paired("drive")
        code, t = self.app("POST", f"/sessions/{self.sid}/term/ticket", drive, {"mode": "drive"})
        self.assertEqual(code, 200, t)
        self.assertTrue(t["path"].endswith(f"/sessions/{self.sid}/term"), t)
        c = self.connect(f"{t['path']}?ticket={t['ticket']}&cols=90&rows=30")
        self.assertEqual(c.status, 101)
        op, ready = c.frame()
        self.assertEqual((op, json.loads(ready)["t"], json.loads(ready)["mode"], json.loads(ready)["cols"]), (1, "ready", "drive", 90))
        c.until("HISTORY t9")
        c.send({"t": "in", "d": "hello\r"})
        c.until("GOT:hello")
        attach = next(x for x in self.calls() if x[:1] == ["attach"])
        self.assertEqual(attach, ["attach", "--history", "3000", "t9"])
        # The ticket is spent.
        again = self.connect(f"{t['path']}?ticket={t['ticket']}")
        self.assertEqual(again.status, 401)

    def test_observe_never_types_and_read_alone_cannot_drive(self):
        read = self.paired("read")
        self.assertEqual(self.app("POST", f"/sessions/{self.sid}/term/ticket", read, {"mode": "drive"})[0], 403)
        code, t = self.app("POST", f"/sessions/{self.sid}/term/ticket", read, {"mode": "observe"})
        self.assertEqual(code, 200, t)
        c = self.connect(f"{t['path']}?ticket={t['ticket']}")
        self.assertEqual(c.status, 101)
        c.until("HISTORY t9")
        c.send({"t": "in", "d": "nope\r"})
        time.sleep(1)
        self.assertIn("--observe", next(x for x in self.calls() if x[:1] == ["attach"]))
        c.sock.settimeout(1)
        with self.assertRaises((socket.timeout, OSError)):
            c.until("GOT:nope", timeout=1)

    def test_a_page_from_another_origin_is_refused_and_shells_are_listed(self):
        drive = self.paired("drive", origin="https://phone.example.com")
        t = self.app("POST", f"/sessions/{self.sid}/term/ticket", drive, {"mode": "drive"})[1]
        self.assertEqual(self.connect(f"{t['path']}?ticket={t['ticket']}", {"Origin": "https://evil.example.com"}).status, 403)
        t = self.app("POST", f"/sessions/{self.sid}/term/ticket", drive, {"mode": "drive"})[1]
        self.assertEqual(self.connect(f"{t['path']}?ticket={t['ticket']}", {"Origin": "https://phone.example.com"}).status, 101)
        code, out = self.app("GET", "/terminals", drive)
        self.assertEqual(code, 200, out)
        rows = {r["id"]: r for r in out["terminals"]}
        self.assertEqual((rows["t9"]["kind"], rows["t9"]["agent"][:1], rows["t5"]["kind"], rows["t5"]["name"]), ("claude", "a", "shell", "Center / shell"))
        code, t = self.app("POST", "/terminals/t5/term/ticket", drive, {"mode": "drive"})
        self.assertEqual((code, t["path"]), (200, "/api/client/terminals/t5/term"), t)
        self.assertEqual(self.app("POST", "/terminals/t77/term/ticket", drive, {"mode": "drive"})[0], 409)


class TerminalsOffTest(LiveTerminalTest):
    def setUp(self):
        super().setUp(terminals=False)

    def test_drive_types_into_the_terminal_and_a_ticket_works_once(self):
        drive = self.paired("drive")
        code, out = self.app("POST", f"/sessions/{self.sid}/term/ticket", drive, {"mode": "drive"})
        self.assertEqual((code, out.get("setting")), (403, "app_terminals"), out)
        self.assertEqual(self.app("GET", "/terminals", drive)[1].get("setting"), "app_terminals")
        self.assertEqual(self.connect(f"/api/client/sessions/{self.sid}/term?ticket=x").status, 403)
        # Only your browser turns it on: not an agent with the key.
        self.assertEqual(self.rig.call("POST", "/api/config", {"app_terminals": True})[0], 403)
        self.assertEqual(self.app("POST", f"/sessions/{self.sid}/term/ticket", drive, {"mode": "drive"})[0], 403)

    test_observe_never_types_and_read_alone_cannot_drive = None
    test_a_page_from_another_origin_is_refused_and_shells_are_listed = None


if __name__ == "__main__":
    unittest.main()
