"""A program run in a pseudo-terminal, for a paired app's live terminal (step 4 of the app API): ConPTY on Windows
(through ctypes: Windows 10 1809 or later), the pty module elsewhere. Standard library only.

    p = Pty(["hc", "attach", "t7"], cols=80, rows=24, env=env)
    p.read()        # bytes the program wrote, b"" once it has ended; blocks
    p.write(b"ls\\r")
    p.resize(100, 30)
    p.close()       # ends it
    p.exit_code     # None while it runs
"""
import os
import subprocess
import sys
import threading

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    HPCON = wintypes.HANDLE

    class COORD(ctypes.Structure):
        _fields_ = [("X", wintypes.SHORT), ("Y", wintypes.SHORT)]

    class STARTUPINFOW(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR), ("lpDesktop", wintypes.LPWSTR),
                    ("lpTitle", wintypes.LPWSTR), ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                    ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD), ("dwXCountChars", wintypes.DWORD),
                    ("dwYCountChars", wintypes.DWORD), ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                    ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD), ("lpReserved2", ctypes.c_void_p),
                    ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE)]

    class STARTUPINFOEXW(ctypes.Structure):
        _fields_ = [("StartupInfo", STARTUPINFOW), ("lpAttributeList", ctypes.c_void_p)]

    class PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE), ("dwProcessId", wintypes.DWORD),
                    ("dwThreadId", wintypes.DWORD)]

    _k32.CreatePseudoConsole.argtypes = [COORD, wintypes.HANDLE, wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(HPCON)]
    _k32.CreatePseudoConsole.restype = ctypes.c_long
    _k32.ResizePseudoConsole.argtypes = [HPCON, COORD]
    _k32.ResizePseudoConsole.restype = ctypes.c_long
    _k32.ClosePseudoConsole.argtypes = [HPCON]
    _k32.ClosePseudoConsole.restype = None
    _k32.CreatePipe.argtypes = [ctypes.POINTER(wintypes.HANDLE), ctypes.POINTER(wintypes.HANDLE), ctypes.c_void_p, wintypes.DWORD]
    _k32.InitializeProcThreadAttributeList.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_size_t)]
    _k32.UpdateProcThreadAttribute.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t,
                                               ctypes.c_void_p, ctypes.c_void_p]
    _k32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
    _k32.CreateProcessW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, wintypes.BOOL,
                                    wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(STARTUPINFOEXW),
                                    ctypes.POINTER(PROCESS_INFORMATION)]
    _k32.ReadFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    _k32.WriteFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _k32.WaitForSingleObject.restype = wintypes.DWORD
    _k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]

    PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE = 0x00020016
    EXTENDED_STARTUPINFO_PRESENT = 0x00080000
    CREATE_UNICODE_ENVIRONMENT = 0x00000400
    STARTF_USESTDHANDLES = 0x00000100


def available():
    if os.name == "nt":
        return hasattr(_k32, "CreatePseudoConsole") if os.name == "nt" else False
    try:
        import pty  # noqa: F401
        return True
    except ImportError:
        return False


def _clamp(n, lo, hi):
    try:
        return max(lo, min(hi, int(n)))
    except (TypeError, ValueError):
        return lo


class Pty:
    def __init__(self, argv, cols=80, rows=24, env=None, cwd=None):
        self.cols, self.rows = _clamp(cols, 2, 1000), _clamp(rows, 2, 1000)
        self.exit_code = None
        self._closed = False
        self._lock = threading.Lock()
        env = dict(os.environ if env is None else env)
        env.setdefault("TERM", "xterm-256color")
        if os.name == "nt":
            self._start_windows(argv, env, cwd)
        else:
            self._start_posix(argv, env, cwd)

    # Windows: ConPTY ----------------------------------------------------------------------------------------------
    def _start_windows(self, argv, env, cwd):
        def check(ok, what):
            if not ok:
                raise OSError(f"{what} failed: {ctypes.get_last_error()}")

        in_read, in_write, out_read, out_write = (wintypes.HANDLE() for _ in range(4))
        check(_k32.CreatePipe(ctypes.byref(in_read), ctypes.byref(in_write), None, 0), "CreatePipe")
        check(_k32.CreatePipe(ctypes.byref(out_read), ctypes.byref(out_write), None, 0), "CreatePipe")
        self._hpc = HPCON()
        hr = _k32.CreatePseudoConsole(COORD(self.cols, self.rows), in_read, out_write, 0, ctypes.byref(self._hpc))
        if hr != 0:
            raise OSError(f"CreatePseudoConsole failed: {hr:#x}")
        # The console owns its ends now.
        _k32.CloseHandle(in_read)
        _k32.CloseHandle(out_write)
        self._in, self._out = in_write, out_read

        size = ctypes.c_size_t()
        _k32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
        attrs = ctypes.create_string_buffer(size.value)
        check(_k32.InitializeProcThreadAttributeList(attrs, 1, 0, ctypes.byref(size)), "InitializeProcThreadAttributeList")
        try:
            check(_k32.UpdateProcThreadAttribute(attrs, 0, PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE, self._hpc, ctypes.sizeof(HPCON),
                                                 None, None), "UpdateProcThreadAttribute")
            si = STARTUPINFOEXW()
            si.StartupInfo.cb = ctypes.sizeof(STARTUPINFOEXW)
            # No inherited std handles: the child's console is the pseudo console.
            si.StartupInfo.dwFlags = STARTF_USESTDHANDLES
            si.lpAttributeList = ctypes.cast(attrs, ctypes.c_void_p)
            pi = PROCESS_INFORMATION()
            block = "".join(f"{k}={v}\0" for k, v in sorted(env.items(), key=lambda kv: kv[0].upper())) + "\0"
            envbuf = ctypes.create_unicode_buffer(block, len(block))
            cmd = ctypes.create_unicode_buffer(subprocess.list2cmdline(argv))
            check(_k32.CreateProcessW(None, cmd, None, None, False, EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT,
                                      envbuf, cwd, ctypes.byref(si), ctypes.byref(pi)), "CreateProcessW")
        finally:
            _k32.DeleteProcThreadAttributeList(attrs)
        _k32.CloseHandle(pi.hThread)
        self._proc, self.pid = pi.hProcess, pi.dwProcessId
        # When the program ends, closing the console ends the output pipe, so read() returns b"".
        threading.Thread(target=self._watch_windows, daemon=True).start()

    def _watch_windows(self):
        _k32.WaitForSingleObject(self._proc, 0xFFFFFFFF)
        code = wintypes.DWORD()
        _k32.GetExitCodeProcess(self._proc, ctypes.byref(code))
        self.exit_code = code.value
        self._close_console()

    def _close_console(self):
        with self._lock:
            if getattr(self, "_hpc", None):
                hpc, self._hpc = self._hpc, None
                _k32.ClosePseudoConsole(hpc)

    # POSIX: pty ----------------------------------------------------------------------------------------------------
    def _start_posix(self, argv, env, cwd):
        import fcntl
        import pty
        import termios
        master, slave = pty.openpty()
        self._set_size(slave)

        def child():
            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)

        try:
            self._popen = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave, env=env, cwd=cwd,
                                           preexec_fn=child, close_fds=True)
        finally:
            os.close(slave)
        self._master, self.pid = master, self._popen.pid

    def _set_size(self, fd):
        import fcntl
        import struct
        import termios
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", self.rows, self.cols, 0, 0))

    # Both ----------------------------------------------------------------------------------------------------------
    def read(self, n=65536):
        if os.name == "nt":
            buf = ctypes.create_string_buffer(n)
            got = wintypes.DWORD()
            if not _k32.ReadFile(self._out, buf, n, ctypes.byref(got), None) or got.value == 0:
                return b""
            return buf.raw[:got.value]
        try:
            data = os.read(self._master, n)
        except OSError:  # EIO once the program has ended
            data = b""
        if not data and self.exit_code is None:
            self.exit_code = self._popen.wait()
        return data

    def write(self, data):
        if self._closed:
            return
        if os.name == "nt":
            done = wintypes.DWORD()
            buf = ctypes.create_string_buffer(data, len(data))
            _k32.WriteFile(self._in, buf, len(data), ctypes.byref(done), None)
        else:
            try:
                os.write(self._master, data)
            except OSError:
                pass

    def resize(self, cols, rows):
        self.cols, self.rows = _clamp(cols, 2, 1000), _clamp(rows, 2, 1000)
        if os.name == "nt":
            with self._lock:
                if self._hpc:
                    _k32.ResizePseudoConsole(self._hpc, COORD(self.cols, self.rows))
        elif not self._closed:
            try:
                self._set_size(self._master)
            except OSError:
                pass

    def close(self):
        """Ends the program (a gentle end first where there is one) and frees the terminal."""
        if self._closed:
            return
        self._closed = True
        if os.name == "nt":
            if self.exit_code is None:
                _k32.TerminateProcess(self._proc, 1)
            self._close_console()
            for h in (self._in,):
                _k32.CloseHandle(h)
        else:
            if self._popen.poll() is None:
                try:
                    self._popen.terminate()
                    self._popen.wait(timeout=3)
                except (OSError, subprocess.TimeoutExpired):
                    self._popen.kill()
            self.exit_code = self._popen.returncode
            try:
                os.close(self._master)
            except OSError:
                pass


if __name__ == "__main__":  # python termpty.py <program> [args]: a quick look
    p = Pty(sys.argv[1:] or (["cmd", "/c", "echo hi"] if os.name == "nt" else ["sh", "-c", "echo hi; stty size"]), 70, 20)
    while True:
        d = p.read()
        if not d:
            break
        sys.stdout.write(repr(d) + "\n")
    print("exit", p.exit_code)
