"""End to end: an HTTP client, a real `reckon-proxy gateway` process, and a mock provider behind it."""

import http.client
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from decimal import Decimal

import pytest
from mock_upstream import Upstream

from reckon_proxy.cli import main
from reckon_proxy.gateway import Config, Ledger, OverBudget, estimate_prompt_tokens, find_loops
from reckon_proxy.pricing import Charge, Usage

OPUS, GPT = "claude-opus-5-6", "gpt-4.1"
# input 1000 x $4, 5m writes 1000 x $5, 1h writes 2000 x $8, reads 50000 x $0.20, output 200 x $20, per million
OPUS_USD = 0.004 + 0.005 + 0.016 + 0.010 + 0.004
# uncached 2000 x $2, cached 8000 x $0.50, output 500 x $8
GPT_USD = 0.004 + 0.004 + 0.004
SOL = "gpt-6.2-sol"
# uncached 2000 x $2, cached 6000 x $0.10, written 2000 x $2.50, output 500 x $10
SOL_USD = 0.004 + 0.0006 + 0.005 + 0.005


class Gateway:
    def __init__(self, upstream, receipt, *options, env=None):
        self.receipt_path = receipt
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "reckon_proxy.cli", "gateway", "--port", "0", "--receipt-out", str(receipt),
             "--anthropic-upstream", upstream.url, "--openai-upstream", upstream.url, *options],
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

    def claude(self, messages=None, **extra):
        body = {"model": OPUS, "max_tokens": 100, "messages": messages or [{"role": "user", "content": "hi"}], **extra}
        return self.post("/v1/messages?beta=true", body, {"x-api-key": "k-123", "anthropic-version": "2023-06-01"})

    def gpt(self, messages=None, **extra):
        body = {"model": GPT, "messages": messages or [{"role": "user", "content": "hi"}], **extra}
        return self.post("/v1/chat/completions", body, {"Authorization": "Bearer k-123"})

    def codex(self, items=None, **extra):
        body = {"model": SOL, "input": items or "hi", "store": False, **extra}
        return self.post("/v1/responses", body, {"Authorization": "Bearer k-123"})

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


# 1. forwarding and metering


@pytest.mark.parametrize("stream", [False, True])
def test_anthropic_is_forwarded_unchanged_and_priced_exactly(gateway, upstream, stream):
    g = gateway()
    response, data = g.claude(stream=stream)
    assert response.status == 200
    sent = upstream.requests[0]
    assert sent["path"] == "/v1/messages?beta=true" and sent["headers"]["x-api-key"] == "k-123"
    assert sent["body"] == {
        "model": OPUS, "max_tokens": 100, "messages": [{"role": "user", "content": "hi"}], "stream": stream,
    }  # fmt: skip
    if stream:
        assert response.getheader("Content-Type").startswith("text/event-stream")
        assert re.findall(rb"^event: (\w+)", data, re.M) == [
            b"message_start", b"content_block_start", b"ping",
            b"content_block_delta", b"message_delta", b"message_stop",
        ]  # fmt: skip
    else:
        assert json.loads(data)["usage"]["output_tokens"] == 200
        assert response.getheader("request-id") == "req_mock"
    receipt = g.stop()
    assert receipt["spent_usd"] == pytest.approx(OPUS_USD, abs=1e-12)
    assert receipt["requests"]["estimated"] == 0
    assert receipt["models"][OPUS] == {
        "requests": 1, "input_tokens": 1000, "cache_read_tokens": 50_000, "cache_write_short_tokens": 1000,
        "cache_write_long_tokens": 2000, "output_tokens": 200, "web_searches": 0,
        "cost_usd": pytest.approx(OPUS_USD, abs=1e-12), "price_source": "bundled",
    }  # fmt: skip


@pytest.mark.parametrize("stream", [False, True])
def test_openai_is_priced_exactly(gateway, upstream, stream):
    g = gateway()
    response, data = g.gpt(stream=stream)
    assert response.status == 200
    if stream:  # we asked for usage, the client didn't, so it must not see the extra chunk
        assert upstream.requests[0]["body"]["stream_options"] == {"include_usage": True}
        assert data.count(b"data: ") == 2 and data.endswith(b"data: [DONE]\n\n")
        assert b"prompt_tokens" not in data
    receipt = g.stop()
    assert receipt["spent_usd"] == pytest.approx(GPT_USD, abs=1e-12)
    assert receipt["requests"]["estimated"] == 0


def test_openai_client_that_asks_for_usage_still_gets_it(gateway):
    _, data = gateway().gpt(stream=True, stream_options={"include_usage": True})
    assert b'"prompt_tokens": 10000' in data


@pytest.mark.parametrize("stream", [False, True])
def test_responses_api_is_forwarded_unchanged_and_priced_exactly(gateway, upstream, stream):
    g = gateway()
    response, data = g.codex(stream=stream)
    assert response.status == 200
    assert upstream.requests[0]["body"] == {"model": SOL, "input": "hi", "store": False, "stream": stream}
    if stream:
        assert data.count(b"event: ") == 3 and b"response.completed" in data
    receipt = g.stop()
    assert receipt["spent_usd"] == pytest.approx(SOL_USD, abs=1e-12)
    assert receipt["requests"]["estimated"] == 0
    assert receipt["models"][SOL]["cache_write_short_tokens"] == 2000


def test_responses_variants_are_metered_too(gateway, upstream):
    g = gateway()
    upstream.extra = {"status": "incomplete"}
    g.codex(stream=True)
    upstream.extra = {"object": "response.compaction"}
    assert g.post("/v1/responses/compact", {"model": SOL, "input": []})[0].status == 200
    receipt = g.stop()
    assert receipt["spent_usd"] == pytest.approx(2 * SOL_USD, abs=1e-12) and receipt["requests"]["estimated"] == 0


def test_hosted_tools_seen_only_in_the_stream_are_charged(gateway, upstream):
    upstream.item = {"type": "web_search_call", "action": {"type": "search"}}
    g = gateway()
    g.codex(stream=True)
    assert g.stop()["spent_usd"] == pytest.approx(SOL_USD + 0.01, abs=1e-12)


def test_a_redirect_costs_nothing(gateway, upstream):
    upstream.status = 307
    g = gateway()
    assert g.claude([{"role": "user", "content": "x" * 40_000}])[0].status == 307
    assert g.stop()["spent_usd"] == 0


def test_a_negative_length_is_refused_at_once(gateway):
    conn = http.client.HTTPConnection("127.0.0.1", gateway().port, timeout=3)
    conn.request("POST", "/v1/messages", headers={"Content-Length": "-1"})
    assert conn.getresponse().status == 400


def test_base64_is_not_counted_as_text():
    audio = {"type": "input_audio", "input_audio": {"data": "A" * 1_000_000, "format": "wav"}}
    image = {"type": "input_image", "image_url": "data:image/png;base64," + "A" * 1_000_000}
    for block in (audio, image):
        assert estimate_prompt_tokens({"messages": [{"role": "user", "content": [block]}]}) < 2000


def test_a_response_that_failed_without_usage_is_estimated(gateway, upstream):
    upstream.extra = {"status": "failed", "usage": None}
    g = gateway()
    g.codex([{"role": "user", "content": "x" * 40_000}], stream=True)
    receipt = g.stop()
    # about 10k input tokens, and the 400 characters that arrived
    assert receipt["spent_usd"] == pytest.approx(0.02 + 100 * 10 / 1e6, rel=0.01)
    assert receipt["requests"]["estimated"] == 1


@pytest.mark.parametrize(
    "headers, extra, status, code",
    [
        ({}, {"background": True}, 400, "unsupported_option"),
        ({"ChatGPT-Account-ID": "a"}, {}, 400, "chatgpt_login"),
        ({"Origin": "https://evil.example"}, {}, 403, "web_page"),
    ],
)
def test_requests_that_cannot_be_metered_are_not_sent(gateway, upstream, headers, extra, status, code):
    response, data = gateway().post("/v1/responses", {"model": SOL, "input": "hi", **extra}, headers)
    assert response.status == status and json.loads(data)["error"]["code"] == code
    assert upstream.requests == []


def test_websockets_are_turned_down_so_codex_uses_http(gateway, upstream):
    conn = http.client.HTTPConnection("127.0.0.1", gateway().port, timeout=10)
    conn.request("GET", "/v1/responses", headers={"Connection": "Upgrade", "Upgrade": "websocket"})
    assert conn.getresponse().status == 426 and upstream.requests == []


@pytest.mark.parametrize("depth", [2000, 100_000])
def test_a_deeply_nested_body_is_refused_not_dropped(gateway, upstream, depth):
    body = json.dumps({"model": OPUS, "messages": "@"}).replace('"@"', "[" * depth + "]" * depth)
    conn = http.client.HTTPConnection("127.0.0.1", gateway().port, timeout=10)
    conn.request("POST", "/v1/messages", body)
    assert conn.getresponse().status == 400 and upstream.requests == []


def test_odd_shapes_pass_through_without_a_crash(gateway, upstream):
    """Whether they are valid is for the provider to say, and an odd reply must not leave its hold behind."""
    g = gateway("--budget-usd", "1")
    assert g.codex([{"type": ["x"], "call_id": {}}, 5, None])[0].status == 200
    assert g.gpt([{"role": "assistant", "tool_calls": 5}])[0].status == 200
    upstream.usage = {"output_tokens": "many"}
    upstream.extra = {"output": [{"type": {}}, 7], "tool_usage": []}
    assert g.codex(stream=True)[0].status == 200
    assert g.stop()["requests"]["forwarded"] == 3


def test_events_arrive_as_they_are_produced(gateway, upstream):
    upstream.stall.set()
    conn, response = gateway().open("/v1/messages", {"model": OPUS, "messages": [], "stream": True})
    assert response.readline() == b"event: message_start\n"  # while the provider is still busy
    upstream.stall.clear()
    assert b"message_stop" in response.read()
    conn.close()


def test_upstream_errors_pass_through_and_cost_nothing(gateway, upstream):
    upstream.status = 529
    g = gateway("--budget-usd", "1")
    response, data = g.claude()
    assert response.status == 529 and json.loads(data)["error"]["type"] == "overloaded_error"
    receipt = g.stop()
    assert receipt["spent_usd"] == 0 and receipt["requests"]["upstream_errors"] == 1


def test_a_request_that_vanishes_is_charged_only_if_it_was_sent(gateway, upstream):
    g = gateway()
    upstream.status = 0
    assert g.claude([{"role": "user", "content": "x" * 40_000}])[0].status == 502
    upstream.close()
    assert g.claude()[0].status == 502
    receipt = g.stop()
    assert receipt["spent_usd"] == pytest.approx(0.04, rel=0.01)  # about 10k input tokens, which may have been billed
    assert receipt["requests"]["estimated"] == 1 and receipt["requests"]["upstream_errors"] == 1


def test_client_hanging_up_mid_stream_is_still_charged(gateway, upstream):
    upstream.stall.set()
    g = gateway()
    conn, response = g.open("/v1/messages", {"model": OPUS, "messages": [], "stream": True})
    read_until(response, b"content_block_delta")
    response.close()
    conn.close()
    upstream.stall.clear()
    deadline = time.monotonic() + 5
    while "total" not in g.log and time.monotonic() < deadline:
        time.sleep(0.02)
    receipt = g.stop()
    # the input was reported exactly; the output is at least the 400 characters that arrived
    assert receipt["spent_usd"] >= OPUS_USD - 0.004 + 100 * 20 / 1e6 - 1e-12


def test_free_and_unmetered_endpoints(gateway, upstream):
    g = gateway()
    assert json.loads(g.post("/v1/messages/count_tokens", {"model": OPUS})[1]) == {"input_tokens": 7}
    conn = http.client.HTTPConnection("127.0.0.1", g.port, timeout=10)
    conn.request("GET", "/v1/models")
    assert conn.getresponse().read() == b'{"data": []}'
    conn.request("HEAD", "/api/hello")
    assert conn.getresponse().status in (200, 501)
    conn.close()
    before = len(upstream.requests)
    response, data = g.post("/v1/embeddings", {"model": GPT})
    assert response.status == 404 and json.loads(data)["error"]["code"] == "unsupported_endpoint"
    assert len(upstream.requests) == before
    assert g.stop()["spent_usd"] == 0


# 2. budget


def test_budget_returns_429_before_forwarding(gateway, upstream):
    g = gateway("--budget-usd", "0.05")
    assert g.claude()[0].status == 200  # $0.039
    assert g.claude()[0].status == 200  # goes past the cap, which was not reached when it started
    response, data = g.claude()
    assert response.status == 429
    assert response.getheader("x-should-retry") == "false"
    error = json.loads(data)
    assert error["type"] == "error" and error["error"]["type"] == "rate_limit_error"
    assert "$0.05 budget" in error["error"]["message"] and "not a provider rate limit" in error["error"]["message"]
    assert json.loads(g.gpt()[1])["error"]["code"] == "budget_exhausted"  # one budget for both providers
    assert len(upstream.requests) == 2
    assert g.stop()["requests"]["blocked"]["budget"] == 2


def test_codex_is_told_about_the_budget_in_a_form_it_shows(gateway, upstream):
    """Codex waits out a Retry-After, and hides the message of any other 429."""
    g = gateway("--budget-usd", "0.0001")
    response, data = g.codex([{"role": "user", "content": "x" * 4000}])
    error = json.loads(data)["error"]
    assert (response.status, error["type"], error["code"]) == (429, "usage_limit_reached", "spend_limit_reached")
    assert error["reason"] == "budget_exhausted" and "$0.0001 budget" in error["message"]
    assert response.getheader("retry-after") is None and response.getheader("x-should-retry") == "false"
    assert upstream.requests == []


def test_budget_refuses_a_prompt_that_cannot_fit(gateway, upstream):
    g = gateway("--budget-usd", "0.05")
    assert g.claude([{"role": "user", "content": "x" * 100_000}])[0].status == 429  # about 25k tokens, $0.10
    assert upstream.requests == []


def test_budget_holds_requests_in_flight(gateway, upstream):
    upstream.stall.set()
    g = gateway("--budget-usd", "0.035")
    conn, response = g.open("/v1/messages", {"model": OPUS, "messages": [], "stream": True})
    read_until(response, b"content_block_delta")  # $0.035 of input is now reported but not settled
    assert g.claude()[0].status == 429
    conn.close()


def test_nothing_passes_once_the_budget_is_exactly_spent():
    ledger = Ledger(Config(budget_usd=Decimal(1)))
    ledger.settle(ledger.open("m", None, 0), [Charge("m", Usage(), Decimal(1))])
    with pytest.raises(OverBudget):
        ledger.open("m", None, 0)


def test_unknown_model_needs_a_price_when_there_is_a_budget(gateway, upstream):
    g = gateway("--budget-usd", "1")
    response, data = g.gpt(model="my-model")
    assert response.status == 400 and "--price my-model=" in json.loads(data)["error"]["message"]
    assert upstream.requests == []
    priced = gateway("--budget-usd", "1", "--price", "my-model=1,2,0.5")
    assert priced.gpt(model="my-model")[0].status == 200
    assert priced.stop()["spent_usd"] == pytest.approx((2000 * 1 + 8000 * 0.5 + 500 * 2) / 1e6, abs=1e-12)


# 3. loops


def claude_turns(failures, text="AssertionError: boom in 0.{}s", args=None):
    messages = [{"role": "user", "content": "fix it"}]
    for i in range(failures):
        use = {"type": "tool_use", "id": f"t{i}", "name": "run_tests", "input": args or {"path": "."}}
        result = {"type": "tool_result", "tool_use_id": f"t{i}", "is_error": True, "content": text.format(i)}
        if i == failures - 1:
            result["cache_control"] = {"type": "ephemeral"}  # clients keep this on the newest block
        messages += [{"role": "assistant", "content": [use]}, {"role": "user", "content": [result]}]
    return messages


def gpt_turns(failures, text="Error: exit 1"):
    messages = [{"role": "user", "content": "fix it"}]
    for i in range(failures):
        call = {"id": f"c{i}", "type": "function", "function": {"name": "run_tests", "arguments": '{"a": 1}'}}
        messages += [{"role": "assistant", "content": None, "tool_calls": [call]},
                     {"role": "tool", "tool_call_id": f"c{i}", "content": text}]  # fmt: skip
    return messages


def warned(request):
    """Which tool results carry the warning, in order."""
    results = [
        block
        for message in request["body"]["messages"]
        for block in (message["content"] if isinstance(message.get("content"), list) else [message])
        if block.get("type") == "tool_result" or block.get("role") == "tool"
    ]
    return ["Loop detected" in json.dumps(r["content"]) for r in results]


def test_third_identical_failure_is_flagged_and_stays_flagged(gateway, upstream):
    g = gateway()
    for n in (2, 3, 4):
        assert g.claude(claude_turns(n))[0].status == 200
    two, three, four = upstream.requests
    assert warned(two) == [False, False]
    assert warned(three) == [False, False, True]
    assert warned(four) == [False, False, True, True]
    # Claude rejects a conversation whose earlier turns changed, so turn 3 must read the same in both
    assert four["body"]["messages"][6]["content"][0]["content"] == three["body"]["messages"][6]["content"][0]["content"]
    assert four["body"]["messages"][:6] == three["body"]["messages"][:6]
    receipt = g.stop()
    assert [(x["tool"], x["identical_failures"]) for x in receipt["loops"]] == [("run_tests", 4)]


def test_a_moving_cache_marker_is_not_a_different_error():
    messages = claude_turns(3, text="boom")
    results = [m["content"][0] for m in messages if m["role"] == "user" and isinstance(m["content"], list)]
    for result in results:
        result["content"] = [{"type": "text", "text": "boom"}]
    results[-1]["content"][0]["cache_control"] = {"type": "ephemeral"}
    assert [f.count for f in find_loops("anthropic", {"messages": messages}, 3)] == [3]


def test_block_mode_stops_a_repeat_after_the_warning(gateway, upstream):
    g = gateway("--on-loop", "block")
    assert g.claude(claude_turns(3))[0].status == 200
    response, data = g.claude(claude_turns(4))
    assert response.status == 429 and json.loads(data)["error"]["code"] == "loop"
    assert len(upstream.requests) == 1
    # the person can step in and go on
    more = [*claude_turns(4), {"role": "assistant", "content": "stopped"}, {"role": "user", "content": "try X"}]
    assert g.claude(more)[0].status == 200


def test_openai_loops(gateway, upstream):
    g = gateway()
    g.gpt(gpt_turns(3))
    g.gpt(gpt_turns(3, text="still running"))  # polling is not failing
    assert warned(upstream.requests[0]) == [False, False, True]
    assert warned(upstream.requests[1]) == [False, False, False]


def codex_turns(outputs, call=None):
    items = [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "fix it"}]}]
    for i, output in enumerate(outputs):
        what = call or {"type": "function_call", "name": "exec_command", "arguments": '{"cmd": "pytest"}'}
        items += [{**what, "call_id": f"c{i}"},
                  {"type": what["type"] + "_output", "call_id": f"c{i}", **output}]  # fmt: skip
    return items


CODE = {"type": "custom_tool_call", "name": "exec", "input": "text(await tools.exec_command({cmd: 'pytest'}))"}


def command(i, code=1):  # as Codex CLI 0.180 sends it for gpt-5.5
    return {"output": f"Chunk ID: 6edf{i}a\nWall time: 0.00{i}2 seconds\nProcess exited with code {code}\n"
                      f"Original token count: 11\nOutput:\nerror: boom\n"}  # fmt: skip


def script(i, code=1):  # and in code mode, for newer models
    result = {"chunk_id": f"6f2{i}58", "wall_time_seconds": i * 4.9e-06, "exit_code": code, "output": "boom\n"}
    head = f"Script completed\nWall time {i}.0 seconds\nOutput:\n"
    return {"output": [{"type": "input_text", "text": head}, {"type": "input_text", "text": json.dumps(result)}]}


def crash(i, code=1):
    head = f"Script {'failed' if code else 'completed'}\nWall time {i}.0 seconds\nOutput:\n"
    return {"output": [{"type": "input_text", "text": head}, {"type": "input_text", "text": "Script error:\nboom"}]}


def shell(i, code=1):
    return {"output": [{"stdout": "", "stderr": "boom", "outcome": {"type": "exit", "exit_code": code}}]}


def patch(i, code=1):
    return {"status": "failed" if code else "completed", "output": "no such file"}


@pytest.mark.parametrize(
    "result, call",
    [
        (command, None),
        (script, CODE),
        (crash, CODE),
        (shell, {"type": "shell_call", "action": {"commands": ["pytest"]}}),
        (patch, {"type": "apply_patch_call", "operation": {"type": "delete_file", "path": "x"}}),
    ],
)
def test_responses_loops(gateway, upstream, result, call):
    g = gateway("--on-loop", "block")
    three = codex_turns([result(i) for i in range(3)], call)
    assert g.codex(three)[0].status == 200
    sent = upstream.requests[0]["body"]["input"]
    assert ["Loop detected" in json.dumps(item) for item in sent] == [False] * 6 + [True]
    assert g.codex(codex_turns([result(i, code=0) for i in range(5)], call))[0].status == 200  # success isn't a loop
    assert "Loop detected" not in json.dumps(upstream.requests[1])

    four = codex_turns([result(i) for i in range(4)], call)
    response, data = g.codex(four)
    assert response.status == 429 and json.loads(data)["error"]["reason"] == "loop"
    assert g.codex([*four, {"role": "user", "content": "try X"}])[0].status == 200  # the person stepped in


@pytest.mark.parametrize("api", ["claude", "gpt"])
def test_a_new_message_ends_a_block(gateway, api):
    g = gateway("--on-loop", "block")
    turns = (claude_turns if api == "claude" else gpt_turns)(4)
    assert getattr(g, api)(turns)[0].status == 429
    # the refused turn leaves no assistant message behind
    assert getattr(g, api)([*turns, {"role": "user", "content": "try X"}])[0].status == 200


def test_claude_code_puts_the_new_message_next_to_the_failure(gateway):
    g = gateway("--on-loop", "block")
    turns = claude_turns(4)
    turns[-1]["content"].append({"type": "text", "text": "<system-reminder>\nBe brief.\n</system-reminder>"})
    assert g.claude(turns)[0].status == 429  # Claude Code added that itself
    turns[-1]["content"].append({"type": "text", "text": "try X"})
    assert g.claude(turns)[0].status == 200


# 4. shutdown and receipt


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_shutdown_writes_a_receipt_that_verifies(gateway, monkeypatch, capsys, sig):
    monkeypatch.setenv("RECKON_PROXY_SIGNING_KEY", "test-key")
    g = gateway("--budget-usd", "5")
    g.claude([{"role": "user", "content": "hunter2"}])
    receipt = g.stop(sig)
    assert receipt["schema"] == "reckon-proxy/gateway-receipt/v1"
    assert receipt["exit_reason"] == signal.Signals(sig).name
    assert "hunter2" not in json.dumps(receipt) + g.log and "k-123" not in json.dumps(receipt) + g.log
    assert main(["verify", str(g.receipt_path)]) == 0
    g.receipt_path.write_text(json.dumps({**receipt, "spent_usd": 0}))
    assert main(["verify", str(g.receipt_path)]) == 1


def test_shutdown_during_a_stream_charges_what_is_known(gateway, upstream):
    upstream.stall.set()
    g = gateway()
    conn, response = g.open("/v1/messages", {"model": OPUS, "messages": [], "stream": True})
    read_until(response, b"content_block_delta")
    started = time.monotonic()
    receipt = g.stop()
    assert time.monotonic() - started < 3
    assert receipt["spent_usd"] >= OPUS_USD - 0.004 and receipt["requests"]["estimated"] == 1
    conn.close()
