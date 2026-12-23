import json
import queue
import subprocess
import sys
import threading
from pathlib import Path

import pytest

MOCK = [sys.executable, str(Path(__file__).with_name("mock_server.py"))]


class Client:
    """The MCP client's side of the pipe, talking to a real `reckon-proxy wrap` process."""

    def __init__(self, *options, server_args=(), command=None):
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "reckon_proxy.cli", "wrap", *options, "--", *(command or MOCK), *server_args],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self._lines: queue.Queue[bytes] = queue.Queue()
        self.stderr = b""
        self._threads = [threading.Thread(target=t, daemon=True) for t in (self._read_out, self._read_err)]
        for thread in self._threads:
            thread.start()
        self._id = 0

    def _read_out(self):
        for line in self.proc.stdout:
            self._lines.put(line)

    def _read_err(self):
        for line in self.proc.stderr:
            self.stderr += line

    def send_raw(self, data: bytes):
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def recv(self) -> dict:
        return json.loads(self._lines.get(timeout=10))

    def request(self, method, params=None) -> dict:
        self._id += 1
        self.send_raw(json.dumps({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params or {}}).encode()
                      + b"\n")
        reply = self.recv()
        assert reply["id"] == self._id
        return reply

    def call(self, name, **args) -> dict:
        return self.request("tools/call", {"name": name, "arguments": args})

    def seen(self) -> list[str]:
        return json.loads(self.call("seen")["result"]["content"][0]["text"])

    def close(self) -> int:
        self.proc.stdin.close()
        return self.wait()

    def wait(self) -> int:
        code = self.proc.wait(timeout=10)
        for thread in self._threads:
            thread.join(timeout=5)
        return code


@pytest.fixture
def client():
    started = []

    def start(*options, **kwargs) -> Client:
        started.append(Client(*options, **kwargs))
        return started[-1]

    yield start
    for c in started:
        if c.proc.poll() is None:
            c.proc.terminate()
            c.proc.wait(timeout=10)
