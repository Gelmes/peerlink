"""The daemon's log keeps what earlier daemons wrote. Run: python3 -m unittest discover -s plugin/daemon -k daemon_log"""
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.environ.setdefault("PEERLINK_HOME", tempfile.mkdtemp(prefix="peerlink-log-test-"))

import peerlinkd as d  # noqa: E402


class DaemonLog(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(prefix="peerlink-log-"), "daemon.log")
        patch = unittest.mock.patch.object(d, "LOG_PATH", self.path)
        patch.start()
        self.addCleanup(patch.stop)

    def daemon(self, code):
        """A process started as detach() starts the daemon, its output in the log."""
        out = d.open_log()
        try:
            return subprocess.Popen([sys.executable, "-X", "utf8", "-c", code], stdin=subprocess.PIPE, stdout=out, stderr=out,
                                    close_fds=True, **d.DETACHED)
        finally:
            os.close(out)

    def lines(self):
        with open(self.path) as f:
            return f.read().splitlines()

    def test_each_daemon_adds_to_the_end(self):
        for n in ("first", "second", "third"):
            p = self.daemon(f"print('{n}')")
            p.communicate(timeout=30)
        self.assertEqual(self.lines(), ["first", "second", "third"])

    def test_after_the_log_is_emptied_the_running_daemon_writes_from_the_start(self):
        p = self.daemon("print('before', flush=True); input(); print('after', flush=True)")
        for _ in range(300):
            if os.path.getsize(self.path):
                break
            d.time.sleep(0.05)
        os.truncate(self.path, 0)
        p.communicate(b"\n", timeout=30)
        self.assertEqual(self.lines(), ["after"])


if __name__ == "__main__":
    unittest.main()
