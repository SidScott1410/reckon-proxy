"""End to end: an HTTP client, a real `reckon-proxy wrap-http` process, and a mock MCP server behind it."""

import base64
import http.client
import json
import os
import re
import signal
import subprocess
import sys
import threading

import pytest
from conftest import read_until
from mock_http_mcp import HttpMcp

from reckon_proxy.cli import main
from reckon_proxy.ledger import StateDB

TOKEN = "gh" + "p_" + "a1B2" * 9  # the shape of a GitHub token, and not one


class Proxy:
    def __init__(self, server, receipt, *options, path="/mcp", env=None):
        self.path, self.receipt_path = path, receipt
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "reckon_proxy.cli", "wrap-http", "--port", "0", "--target-url", server.url + path,
             "--receipt-out", str(receipt), *options],
            stderr=subprocess.PIPE, text=True, env={**os.environ, **(env or {})},
        )  # fmt: skip
        self.log = self.proc.stderr.readline()
        self.port = int(re.search(r":(\d+)/", self.log)[1])
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self):
        for line in self.proc.stderr:
            self.log += line

    def open(self, method="POST", body=None, headers=None, path=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        data = body if isinstance(body, (bytes, type(None))) else json.dumps(body)
        headers = {"Accept": "application/json, text/event-stream", **(headers or {})}
        conn.request(method, path or self.path, data, headers)
        return conn, conn.getresponse()

    def send(self, body, headers=None, path=None):
        conn, response = self.open("POST", body, headers, path)
        data = response.read()
        conn.close()
        return response, data

    def call(self, name="echo", args=None, request_id=1, headers=None):
        """The answer to a tool call, from JSON or from events."""
        message = {"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                   "params": {"name": name, "arguments": args or {}}}  # fmt: skip
        response, data = self.send(message, headers)
        if "event-stream" in (response.getheader("Content-Type") or ""):
            data = [line[6:] for line in data.splitlines() if line.startswith(b"data: ")][-1]
        return json.loads(data)

    def stop(self):
        self.proc.send_signal(signal.SIGTERM)
        assert self.proc.wait(timeout=10) == 0
        self._reader.join(timeout=5)
        return json.loads(self.receipt_path.read_text())


@pytest.fixture
def server():
    mock = HttpMcp()
    yield mock
    mock.close()


@pytest.fixture
def proxy(server, tmp_path):
    started = []

    def start(*options, **kwargs):
        started.append(Proxy(server, tmp_path / f"r{len(started)}.json", *options, **kwargs))
        return started[-1]

    yield start
    for p in started:
        if p.proc.poll() is None:
            p.proc.kill()
            p.proc.wait(timeout=10)


@pytest.mark.parametrize("stream", [False, True])
def test_a_call_goes_through_and_is_charged(proxy, server, stream):
    server.stream = stream
    p = proxy("--cost", "echo=0.25")
    answer = p.call(args={"a": "é"}, request_id="x", headers={"Authorization": "Bearer mine", "Origin": "http://localhost"})
    assert answer["id"] == "x" and json.loads(answer["result"]["content"][0]["text"]) == {"a": "é"}
    [sent] = server.requests
    assert sent["body"]["id"] == "x" and sent["headers"]["Authorization"] == "Bearer mine"
    assert "Origin" not in sent["headers"] and sent["headers"]["Accept-Encoding"] == "identity"
    receipt = p.stop()
    assert receipt["spent_usd"] == 0.25 and receipt["calls"]["failed"] == 0 and receipt["server"] == "127.0.0.1"
    assert receipt["tools"]["echo"]["latency_ms_total"] > 0  # the answer was matched to the call


@pytest.mark.parametrize("stream", [False, True])
def test_the_budget_and_the_policy_stop_a_call(proxy, server, stream):
    server.stream = stream
    p = proxy("--budget-usd", "0.01", "--deny-tools", "drop_*", "--code-policy")
    assert p.call("drop_table")["error"]["code"] == -32051
    assert p.call("write_file", {"path": "a.py", "content": "eval(input())"})["error"]["code"] == -32051
    assert "result" in p.call()
    refused = p.call(request_id=9)
    assert refused["error"]["code"] == -32050 and refused["id"] == 9
    assert len(server.requests) == 1


def test_one_budget_with_everything_else(proxy, server, tmp_path):
    db = tmp_path / "s.db"
    shared = StateDB(db, "gateway")
    p = proxy("--state-db", str(db), "--budget-usd", "0.02")
    p.call()
    shared.charge("m", __import__("decimal").Decimal("0.01"))
    assert p.call()["error"]["code"] == -32050
    snapshot = shared.snapshot()
    assert snapshot["spent_usd"] == 0.02 and [t["name"] for t in snapshot["tools"]] == ["echo"]
    shared.close()


@pytest.mark.parametrize("stream", [False, True])
def test_loops_are_flagged_and_then_stopped(proxy, server, stream):
    server.stream = stream
    p = proxy("--on-loop", "block")
    texts = [len(p.call("fail", request_id=n)["result"]["content"]) for n in range(3)]
    assert texts == [1, 1, 2]  # the third has the warning
    assert p.call("fail")["error"]["code"] == -32052
    assert p.stop()["loops"][0]["identical_failures"] == 3


def test_clients_that_use_the_same_number_do_not_mix(proxy, server):
    server.stream = True
    p = proxy()
    threads = [threading.Thread(target=lambda n=n: answers.append((n, p.call("fail" if n % 2 else "echo", {"n": n}))))
               for n in range(12)]  # fmt: skip
    answers = []
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(answers) == 12
    for n, answer in answers:
        assert answer["id"] == 1 and ("isError" in answer["result"]) == bool(n % 2)
    receipt = p.stop()
    assert receipt["tools"]["fail"]["failed"] == 6 and receipt["tools"]["echo"]["failed"] == 0


def test_secrets_are_blocked_or_masked_in_the_message_and_its_headers(proxy, server):
    encoded = f"=?base64?{base64.b64encode(TOKEN.encode()).decode()}?="
    p = proxy("--block-secrets")
    assert p.call(args={"key": TOKEN})["error"]["code"] == -32051
    for value in (TOKEN, encoded):
        assert p.call(args={"key": "x"}, headers={"Mcp-Param-Key": value})["error"]["code"] == -32051
    assert not server.requests
    p.stop()
    p = proxy("--redact-secrets")
    for value in (TOKEN, encoded):
        p.call(args={"key": TOKEN}, headers={"Mcp-Param-Key": value, "Mcp-Param-Other": "plain"})
    assert TOKEN not in str(server.requests) and encoded not in str(server.requests)
    assert server.requests[0]["headers"]["Mcp-Param-Key"] == server.requests[0]["body"]["params"]["arguments"]["key"]
    assert server.requests[0]["headers"]["Mcp-Param-Other"] == "plain"


@pytest.mark.parametrize("option", ["--block-secrets", "--redact-secrets"])
def test_a_secret_cannot_hide_in_the_id_or_the_method(proxy, server, option):
    p = proxy(option)
    p.call(request_id=TOKEN)
    p.send({"jsonrpc": "2.0", "id": 1, "method": TOKEN}, {"Mcp-Method": TOKEN})
    p.send({"jsonrpc": "2.0", "method": TOKEN}, {"Mcp-Method": TOKEN})
    assert TOKEN not in str(server.requests) and TOKEN not in p.log


@pytest.mark.parametrize("headers, ok", [
    ({"Mcp-Method": "tools/call", "Mcp-Name": "echo"}, True), ({"Mcp-Name": "=?base64?ZWNobw==?="}, True),
    ({"Mcp-Name": "drop"}, False), ({"Mcp-Method": "tools/list"}, False), ({"Mcp-Name": "=?base64?ZHJvcA==?="}, False),
])  # fmt: skip
def test_headers_have_to_agree_with_the_message(proxy, server, headers, ok):
    assert ("result" in proxy().call(headers=headers)) is ok
    assert len(server.requests) == ok


@pytest.mark.parametrize("body, status", [
    (b"{", 400), ([{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "echo"}}], 400),
    ({"id": [1], "method": "tools/call"}, 400), ({"id": True, "method": "x"}, 400), (b"7", 400), (b"[" * 99_999, 400),
    (b'{"id": 1, "method": "ping", "params": {"a": 1e999}}', 400),
    ({"method": "tools/call", "params": {"name": "no"}}, 400),
])  # fmt: skip
def test_what_cannot_be_checked_is_not_forwarded(proxy, server, body, status):
    p = proxy("--deny-tools", "no")
    assert p.send(body)[0].status == status and not server.requests
    assert "result" in p.call()


def test_a_name_that_comes_twice_means_one_thing(proxy, server):
    p = proxy("--deny-tools", "drop")
    twice = b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"drop","name":"echo"}}'
    assert p.send(twice)[0].status == 200
    assert server.requests[0]["body"]["params"] == {"name": "echo"}
    raw = b'{"jsonrpc":"2.0","id":1,"method":"tools/call","method":"ping"}'
    p.send(raw)
    assert server.requests[1]["body"]["method"] == "ping"


@pytest.mark.parametrize("headers", [{"Origin": "https://evil.example"}, {"Host": "evil.example"}, {"Origin": "null"}])
def test_websites_are_kept_out(proxy, server, headers):
    p = proxy()
    for method in ("POST", "GET", "DELETE", "PUT"):
        conn, response = p.open(method, b"{}" if method == "POST" else None, headers)
        assert response.status == 403
        conn.close()
    assert not server.requests


def test_only_the_servers_own_address_is_forwarded(proxy, server):
    p = proxy()
    for path in ("/", "/admin", "/mcp/../admin", "/mcp?x=1"):
        assert p.send({"id": 1, "method": "ping"}, path=path)[0].status == 404
    assert not server.requests


def test_a_redirect_is_not_followed_or_passed_on(proxy, server):
    server.status, server.headers = 307, {"Location": "http://127.0.0.1:1/other"}
    p = proxy()
    response, data = p.send({"id": 1, "method": "tools/call", "params": {"name": "echo"}})
    assert response.getheader("Location") is None and "has moved" in json.loads(data)["error"]["message"]
    assert p.stop()["calls"]["failed"] == 1


def test_a_login_request_reaches_the_client(proxy, server):
    server.status, server.headers = 401, {"WWW-Authenticate": 'Bearer resource_metadata="x"'}
    response, _ = proxy().send({"id": 1, "method": "initialize"})
    assert response.status == 401 and "resource_metadata" in response.getheader("WWW-Authenticate")


def test_a_token_from_the_environment_replaces_the_clients(proxy, server):
    p = proxy("--bearer-env", "MY_TOKEN", "--block-secrets", env={"MY_TOKEN": "server-token-1"})
    p.call(headers={"Authorization": "Bearer mine", "Cookie": "a=b"})
    assert server.requests[0]["headers"]["Authorization"] == "Bearer server-token-1"
    assert "Cookie" not in server.requests[0]["headers"]
    assert p.call(args={"x": "say server-token-1"})["error"]["code"] == -32051
    p.stop()
    assert "server-token-1" not in p.log + p.receipt_path.read_text()


def test_a_server_that_is_gone_gives_an_answer(server, proxy):
    p = proxy()
    server.server.shutdown()
    server.server.server_close()
    answer = p.call(request_id=5)
    assert answer["id"] == 5 and answer["error"]["code"] == -32000
    assert p.stop()["calls"]["failed"] == 1


def test_a_reply_that_ends_early_counts_as_failed(proxy, server):
    server.stream, server.cut = True, "short"
    p = proxy()
    p.call()
    assert p.stop()["calls"]["failed"] == 1


def test_hanging_up_cancels_the_call(proxy, server):
    server.stream = True
    server.stall.set()
    p = proxy()
    conn, response = p.open(body={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "echo"}})
    read_until(response, b"progress")
    response.close()
    conn.close()
    assert server.hung_up.wait(5)


def test_sessions_and_an_answer_that_comes_on_a_later_get(proxy, server):
    server.version = "sessions"
    p = proxy()
    response, _ = p.send({"jsonrpc": "2.0", "id": 0, "method": "initialize"})
    assert response.getheader("Mcp-Session-Id") == "s1"
    server.stream, server.cut = True, "ids"
    session = {"Mcp-Session-Id": "s1"}
    for n in range(3):
        p.call("fail", request_id=n, headers=session)
    conn, response = p.open("GET", headers={**session, "Last-Event-ID": "7"})
    read_until(response, b"Loop detected")  # the third answer
    server.later.put(None)
    conn.close()
    assert p.open("DELETE", headers=session)[1].status == 200
    sent = {r["method"]: r["headers"] for r in server.requests}
    assert sent["GET"]["Last-Event-ID"] == "7" and sent["DELETE"]["Mcp-Session-Id"] == "s1"
    assert p.stop()["calls"]["failed"] == 3


def test_the_first_version_of_the_transport(proxy, server):
    server.version = "first"
    p = proxy("--budget-usd", "0.02", path="/sse")
    conn, stream = p.open("GET")
    read_until(stream, b"data: /messages?sessionId=s1")
    call = {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "fail"}}
    for _ in range(2):
        assert p.send(call, path="/messages?sessionId=s1")[0].status == 202
        read_until(stream, b'"id": 3')
    assert p.send(call, path="/messages?sessionId=s1")[0].status == 202
    read_until(stream, b"-32050")  # these clients only read answers here
    server.later.put(None)
    assert stream.read() == b"\n"
    conn.close()
    assert p.send(call, path="/messages?sessionId=s1")[0].status == 404
    assert p.stop()["calls"]["failed"] == 2


def test_a_server_cannot_send_messages_elsewhere(proxy, server):
    server.version, server.endpoint = "first", "http://evil.example/messages"
    conn, stream = proxy(path="/sse").open("GET")
    with pytest.raises(http.client.IncompleteRead) as cut:
        stream.read()
    assert cut.value.partial == b""
    conn.close()


@pytest.mark.parametrize("options", [
    [], ["--target-url", "http://example.com/mcp"], ["--target-url", "x"],
    ["--target-url", "https://example.com/mcp", "--bearer-env", "NOT_SET_ANYWHERE"],
])  # fmt: skip
def test_bad_options(options):
    with pytest.raises(SystemExit):
        main(["wrap-http", *options])
