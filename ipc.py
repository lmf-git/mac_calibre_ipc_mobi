import glob
import json
import os
import socket
import struct
import tempfile

OP_HANDSHAKE = 0
OP_FRAME = 1


def find_ipc_socket():
    bases = [
        os.environ.get("TMPDIR"),
        os.environ.get("XDG_RUNTIME_DIR"),
        tempfile.gettempdir(),
        "/tmp",
    ]
    bases.extend(glob.glob("/var/folders/*/*/T"))

    seen = set()
    for base in bases:
        if not base or not os.path.isdir(base):
            continue
        real = os.path.realpath(base)
        if real in seen:
            continue
        seen.add(real)
        for i in range(10):
            path = os.path.join(real, f"discord-ipc-{i}")
            if os.path.exists(path):
                return path
    return None


class DiscordIPC:
    def __init__(self, client_id, timeout=2.0):
        self.client_id = str(client_id)
        self.timeout = timeout
        self.sock = None

    def connect(self):
        path = find_ipc_socket()
        if not path:
            raise RuntimeError("No discord-ipc socket found")

        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(path)
        self.sock = sock

        payload = {"v": 1, "client_id": self.client_id}
        self._send(OP_HANDSHAKE, payload)
        return self._recv()

    def set_activity(self, details, state=None, start_timestamp=None, assets=None):
        activity = {"details": details}
        if state:
            activity["state"] = state
        if start_timestamp is not None:
            activity["timestamps"] = {"start": int(start_timestamp)}
        if assets:
            activity["assets"] = assets

        payload = {
            "cmd": "SET_ACTIVITY",
            "args": {
                "pid": os.getpid(),
                "activity": activity,
            },
            "nonce": f"calibre-{os.getpid()}",
        }
        self._send(OP_FRAME, payload)
        return self._recv()

    def clear_activity(self):
        if not self.sock:
            return None
        payload = {
            "cmd": "SET_ACTIVITY",
            "args": {"pid": os.getpid(), "activity": None},
            "nonce": f"calibre-clear-{os.getpid()}",
        }
        self._send(OP_FRAME, payload)
        return self._recv()

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            finally:
                self.sock = None

    def _send(self, opcode, data):
        if not self.sock:
            raise BrokenPipeError("Discord IPC socket is not connected")
        raw = json.dumps(data).encode("utf-8")
        header = struct.pack("<II", opcode, len(raw))
        self.sock.sendall(header + raw)

    def _recv(self):
        header = self._recv_exact(8)
        _, length = struct.unpack("<II", header)
        body = self._recv_exact(length)
        return json.loads(body.decode("utf-8"))

    def _recv_exact(self, n):
        if not self.sock:
            raise BrokenPipeError("Discord IPC socket is not connected")
        buf = bytearray()
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionResetError("Discord IPC socket closed")
            buf.extend(chunk)
        return bytes(buf)