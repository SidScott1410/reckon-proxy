"""End to end: a client, a real proxy process, and a mock MCP server behind it."""

import json
import os
import signal
import subprocess
import sys
import time

import pytest
from conftest import MOCK

from reckon_proxy import receipt


def text_of(reply):
    return [block["text"] for block in reply["result"]["content"]]


# 1. transparent forwarding


def test_replies_are_byte_identical_to_the_bare_server(client):
    requests = [
        {"jsonrpc": "2.0", "id": "init", "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "resources/list"},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "echo", "arguments": {"é": [1, None]}}},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "fail"}},
    ]
    data = b"".join(json.dumps(r).encode() + b"\n" for r in requests)
    bare = subprocess.run(MOCK, input=data, capture_output=True, timeout=10).stdout
    proxied = subprocess.run(
        [sys.executable, "-m", "reckon_proxy.cli", "wrap", "--", *MOCK], input=data, capture_output=True, timeout=10
    )
    assert bare.count(b"\n") == 5
    assert proxied.stdout == bare
    assert proxied.returncode == 0


def test_large_messages_survive(client):
    blob = "x" * 1_000_000
    assert json.loads(text_of(client().call("echo", blob=blob))[0]) == {"blob": blob}


# 2. loops


def test_third_identical_failure_gets_a_warning(client):
    c = client("--max-repeats", "3")
    first, second, third = (c.call("fail", why="x") for _ in range(3))
    assert len(text_of(first)) == len(text_of(second)) == 1
    original, warning = text_of(third)
    assert original.startswith("AssertionError: x")
    assert "Loop detected" in warning and "3 times" in warning
    assert third["result"]["isError"] is True


def test_json_rpc_errors_count_as_failures_too(client):
    c = client("--max-repeats", "2")
    assert c.call("rpc_fail")["error"]["message"] == "backend down"
    second = c.call("rpc_fail")["error"]
    assert second["code"] == -32603 and "Loop detected" in second["message"]


def test_block_mode_stops_the_next_repeat_before_the_server(client):
    c = client("--max-repeats", "3", "--on-loop", "block")
    for _ in range(3):
        c.call("fail")
    blocked = c.call("fail")["error"]
    assert blocked["code"] == -32052 and blocked["data"]["reason"] == "loop"
    assert "error" not in c.call("fail", why="something else")
    assert c.seen() == ["fail"] * 4


# 3. budget


def test_budget_blocks_before_the_call_is_forwarded(client):
    c = client("--budget-usd", "0.50", "--cost", "echo=0.25", "--cost", "seen=0")
    assert "result" in c.call("echo", n=1)
    assert "result" in c.call("echo", n=2)
    error = c.call("echo", n=3)["error"]
    assert error["code"] == -32050
    assert "separate from any model or session budget" in error["message"]  # a live agent confused the two
    assert error["data"] == {
        "reason": "budget", "tool": "echo", "budget_usd": 0.5, "spent_usd": 0.5, "call_cost_usd": 0.25,
    }  # fmt: skip
    assert c.seen() == ["echo", "echo"]  # free tools still work, and the third echo never arrived
    assert "result" in c.request("tools/list")


def test_budget_binds_without_any_configured_price(client):
    c = client("--budget-usd", "0.02")
    assert ["result" in c.call("echo") for _ in range(3)] == [True, True, False]


# 4. policy


def test_denied_tools_and_outside_paths_never_reach_the_server(client, tmp_path):
    c = client("--deny-tools", "rpc_*,exit", "--allow-paths", f"{tmp_path}/**")
    assert c.call("rpc_fail")["error"]["code"] == -32051
    assert "outside --allow-paths" in c.call("read_file", path="/etc/passwd")["error"]["message"]
    assert c.call("read_file", path=f"{tmp_path}/../x")["error"]["code"] == -32051
    assert c.request("resources/read", {"uri": "file:///etc/passwd"})["error"]["code"] == -32051
    assert "result" in c.call("read_file", path=f"{tmp_path}/ok.txt")
    assert c.seen() == ["read_file"]


def test_batches_and_broken_json_cannot_slip_past(client):
    c = client("--deny-tools", "echo")
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "echo"}}
    c.send_raw(json.dumps([call]).encode() + b"\n")
    assert c.recv()["error"]["code"] == -32600
    c.send_raw(b"{nope\n")
    assert c.recv()["error"]["code"] == -32700
    c.send_raw(b'{"jsonrpc":"2.0","method":"tools/call","params":{"name":"echo"}}\n')  # no id, so no reply
    assert c.seen() == []


# 5. shutdown


def alive(pid: int) -> bool:
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("server_args", [(), ("--ignore-sigterm",)])
def test_signals_leave_no_orphans(client, tmp_path, sig, server_args):
    out = tmp_path / "r.json"
    c = client("--receipt-out", str(out), server_args=server_args)
    pids = json.loads(text_of(c.call("spawn"))[0])  # the server, and a grandchild that ignores SIGTERM
    assert all(alive(pid) for pid in pids)
    c.proc.send_signal(sig)
    assert c.wait() == 128 + sig
    deadline = time.monotonic() + 3
    while any(alive(pid) for pid in pids) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not [pid for pid in pids if alive(pid)]
    assert json.loads(out.read_text())["exit_reason"] == signal.Signals(sig).name


def test_signal_while_waiting_for_a_server_that_ignores_eof(client):
    c = client(server_args=("--linger",))
    pid = json.loads(text_of(c.call("spawn"))[0])[0]
    c.proc.stdin.close()
    time.sleep(0.3)
    started = time.monotonic()
    c.proc.terminate()
    assert c.wait() == 128 + signal.SIGTERM
    assert time.monotonic() - started < 4 and not alive(pid)


def test_server_crash_answers_the_pending_call_and_passes_on_the_exit_code(client):
    c = client()
    error = c.call("exit")["error"]
    assert error["code"] == -32000 and "exited" in error["message"]
    assert c.wait() == 7


def test_missing_command(client):
    c = client(command=["no-such-mcp-server"])
    assert c.wait() == 127
    assert b"could not start no-such-mcp-server" in c.stderr


# receipt


def test_receipt_totals_and_signature(client, tmp_path, monkeypatch):
    monkeypatch.setenv(receipt.KEY_ENV, "test-key")
    out = tmp_path / "r.json"
    c = client("--budget-usd", "1", "--cost", "fail=0.10", "--deny-tools", "echo", "--receipt-out", str(out))
    assert c.request("env")["result"] == {"signing_key_visible": False}
    for _ in range(4):
        c.call("fail", secret="hunter2")
    c.call("echo")
    assert c.close() == 0

    raw = out.read_text()
    data = json.loads(raw)
    assert data["spent_usd"] == 0.4 and data["repeat_failure_usd"] == 0.3
    blocked = {"budget": 0, "policy": 1, "loop": 0, "code": 0, "secret": 0, "verify": 0}
    assert data["calls"] == {"forwarded": 4, "failed": 4, "blocked": blocked}
    assert data["tools"]["fail"]["price_source"] == "configured"
    assert data["tools"]["fail"]["latency_ms_max"] > 0
    assert [(x["tool"], x["identical_failures"]) for x in data["loops"]] == [("fail", 4)]
    assert data["server"] == os.path.basename(sys.executable)
    assert "hunter2" not in raw and str(tmp_path) not in raw

    assert receipt.verify(data, "test-key")
    assert not receipt.verify(data, "other-key")
    assert not receipt.verify({**data, "spent_usd": 0.0}, "test-key")


def test_receipt_directory_gets_one_file_per_session(client, tmp_path):
    for _ in range(2):
        c = client("--receipt-out", str(tmp_path))
        c.request("ping")
        c.close()
    files = list(tmp_path.iterdir())
    assert len(files) == 2 and all(json.loads(f.read_text())["signature"] is None for f in files)
