"""A WebSocket server side over an http.server handler's socket (RFC 6455), standard library only: enough for a
paired app's live terminal. accept() answers the upgrade; then recv() gives whole messages and send_*() frames them.
"""
import base64
import hashlib
import os
import socket
import struct
import threading

GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
TEXT, BINARY, CLOSE, PING, PONG = 0x1, 0x2, 0x8, 0x9, 0xA


class Closed(Exception):
    pass


def is_upgrade(headers):
    return "websocket" in str(headers.get("Upgrade") or "").lower() and "upgrade" in str(headers.get("Connection") or "").lower()


def accept(handler, max_message=1 << 20):
    """Answers the handshake on a BaseHTTPRequestHandler; the WebSocket, or None after a 400."""
    key = str(handler.headers.get("Sec-WebSocket-Key") or "")
    if not key or str(handler.headers.get("Sec-WebSocket-Version") or "") != "13":
        handler.send_response(400)
        handler.send_header("Sec-WebSocket-Version", "13")
        handler.end_headers()
        return None
    digest = base64.b64encode(hashlib.sha1(key.encode() + GUID).digest()).decode()
    handler.wfile.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                         f"Sec-WebSocket-Accept: {digest}\r\n\r\n").encode())
    handler.wfile.flush()
    handler.close_connection = True
    return WebSocket(handler.connection, handler.rfile, max_message)


class WebSocket:
    def __init__(self, sock, rfile, max_message):
        self.sock, self.rfile, self.max = sock, rfile, max_message
        self.closed = False
        self._send_lock = threading.Lock()

    def _read(self, n):
        data = self.rfile.read(n)
        if len(data) < n:
            raise Closed("connection ended")
        return data

    def _frame(self):
        b1, b2 = self._read(2)
        fin, op, masked, n = b1 & 0x80, b1 & 0x0F, b2 & 0x80, b2 & 0x7F
        if n == 126:
            n = struct.unpack(">H", self._read(2))[0]
        elif n == 127:
            n = struct.unpack(">Q", self._read(8))[0]
        if n > self.max:
            self.close(1009, "message too big")
            raise Closed("message too big")
        if not masked:  # a client must mask every frame
            self.close(1002, "unmasked frame")
            raise Closed("unmasked frame")
        mask = self._read(4)
        data = bytearray(self._read(n))
        for i in range(n):
            data[i] ^= mask[i & 3]
        return bool(fin), op, bytes(data)

    def recv(self):
        """(TEXT or BINARY, bytes) for the next message; answers pings; raises Closed when it ends."""
        parts, kind = [], None
        while True:
            fin, op, data = self._frame()
            if op == PING:
                self._send(PONG, data[:125])
                continue
            if op == PONG:
                continue
            if op == CLOSE:
                self.close(1000)
                raise Closed("closed by the app")
            if op in (TEXT, BINARY):
                kind, parts = op, [data]
            elif op == 0 and kind:
                parts.append(data)
                if sum(map(len, parts)) > self.max:
                    self.close(1009, "message too big")
                    raise Closed("message too big")
            else:
                self.close(1002, "bad frame")
                raise Closed("bad frame")
            if fin:
                return kind, b"".join(parts)

    def _send(self, op, data):
        n = len(data)
        head = bytes([0x80 | op]) + (bytes([n]) if n < 126 else bytes([126]) + struct.pack(">H", n) if n < 65536
                                      else bytes([127]) + struct.pack(">Q", n))
        with self._send_lock:
            if self.closed and op != CLOSE:
                raise Closed("closed")
            try:
                self.sock.sendall(head + data)
            except OSError as err:
                self.closed = True
                raise Closed(str(err))

    def send_text(self, s):
        self._send(TEXT, s.encode("utf-8"))

    def send_binary(self, b):
        self._send(BINARY, bytes(b))

    def ping(self):
        self._send(PING, os.urandom(4))

    def close(self, code=1000, reason=""):
        if self.closed:
            return
        try:
            self._send(CLOSE, struct.pack(">H", code) + reason.encode("utf-8")[:120])
        except Closed:
            pass
        self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
