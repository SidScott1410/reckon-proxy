import http.client
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from mock_upstream import Upstream

OPUS, GPT, SOL = "claude-opus-5-6", "gpt-4.1", "gpt-6.2-sol"
CARBON = "gemini-4-carbon"
MOCK = [sys.executable, str(Path(__file__).with_name("mock_server.py"))]


class Client:
    """The MCP client's side of the pipe, talking to a real `reckon-proxy wrap` process."""

    def __init__(self, *options, server_args=(), command=None, cwd=None):
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "reckon_proxy.cli", "wrap", *options, "--", *(command or MOCK), *server_args],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd,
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


class Gateway:
    def __init__(self, upstream, receipt, *options, env=None):
        self.receipt_path = receipt
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "reckon_proxy.cli", "gateway", "--port", "0", "--receipt-out", str(receipt),
             "--anthropic-upstream", upstream.url, "--openai-upstream", upstream.url,
             "--google-upstream", upstream.url, *options],
            stderr=subprocess.PIPE, text=True, env={**os.environ, **(env or {})},
        )  # fmt: skip
        self.log = self.proc.stderr.readline()
        self.port = int(re.search(r":(\d+)$", self.log.strip())[1])
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self):
        for line in self.proc.stderr:
            self.log += line

    def open(self, path, body, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("POST", path, json.dumps(body), {"Content-Type": "application/json", **(headers or {})})
        return conn, conn.getresponse()

    def post(self, path, body, headers=None):
        conn, response = self.open(path, body, headers)
        data = response.read()
        conn.close()
        return response, data

    def get(self, path, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", path, headers=headers or {})
        response = conn.getresponse()
        response.read()
        conn.close()
        return response

    def claude(self, messages=None, **extra):
        body = {"model": OPUS, "max_tokens": 100, "messages": messages or [{"role": "user", "content": "hi"}], **extra}
        return self.post("/v1/messages?beta=true", body, {"x-api-key": "k-123", "anthropic-version": "2023-06-01"})

    def gpt(self, messages=None, **extra):
        body = {"model": GPT, "messages": messages or [{"role": "user", "content": "hi"}], **extra}
        return self.post("/v1/chat/completions", body, {"Authorization": "Bearer k-123"})

    def codex(self, items=None, **extra):
        body = {"model": SOL, "input": items or "hi", "store": False, **extra}
        return self.post("/v1/responses", body, {"Authorization": "Bearer k-123"})

    def gemini(self, contents=None, stream="", query="", **extra):
        body = {"contents": contents or [{"role": "user", "parts": [{"text": "hi"}]}], **extra}
        method = "streamGenerateContent" if stream else "generateContent"
        query = "&".join(q for q in ("alt=sse" if stream == "sse" else "", query) if q)
        path = f"/v1beta/models/{CARBON}:{method}" + (f"?{query}" if query else "")
        return self.post(path, body, {"x-goog-api-key": "k-123"})

    def stop(self, sig=signal.SIGTERM):
        self.proc.send_signal(sig)
        assert self.proc.wait(timeout=10) == 0
        self._reader.join(timeout=5)
        return json.loads(self.receipt_path.read_text())


def read_until(response, text):
    while text not in (line := response.readline()):
        assert line, "the stream ended early"


@pytest.fixture
def upstream():
    server = Upstream()
    yield server
    server.close()


@pytest.fixture
def gateway(upstream, tmp_path):
    started = []

    def start(*options, **kwargs):
        started.append(Gateway(upstream, tmp_path / f"r{len(started)}.json", *options, **kwargs))
        return started[-1]

    yield start
    for g in started:
        if g.proc.poll() is None:
            g.proc.kill()
            g.proc.wait(timeout=10)
