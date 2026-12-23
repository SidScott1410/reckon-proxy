"""The local page and its API, served by a real `reckon-proxy ui` process."""

import http.client
import json
import re
import subprocess
import sys
from decimal import Decimal as D

import pytest

from reckon_proxy import receipt
from reckon_proxy.ledger import StateDB


@pytest.fixture
def ledger(tmp_path):
    state = StateDB(tmp_path / "s.db", "gateway", D(5))
    state.settle(state.reserve("m", D(1)), [("claude", D("1.25"), {"input_tokens": 5, "output_tokens": 6})])
    state.reserve("claude", D("0.5"))
    return state


@pytest.fixture
def get(ledger, monkeypatch):
    monkeypatch.setenv(receipt.KEY_ENV, "ui-test-key")
    proc = subprocess.Popen(
        [sys.executable, "-m", "reckon_proxy.cli", "ui", "--state-db", str(ledger.path), "--port", "0"],
        stderr=subprocess.PIPE, text=True,
    )  # fmt: skip
    port = int(re.search(r"http://127\.0\.0\.1:(\d+)$", proc.stderr.readline().strip())[1])

    def send(path, method="GET", **headers):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request(method, path, headers={k.replace("_", "-"): v for k, v in headers.items()})
        return conn.getresponse()

    yield send
    proc.terminate()
    assert proc.wait(timeout=10) == 0
    proc.stderr.close()


def test_page(get):
    response = get("/")
    page = response.read().decode()
    policy = response.getheader("Content-Security-Policy")
    nonce = re.search(r"script-src 'nonce-([\w-]+)'", policy)[1]
    assert response.status == 200 and "default-src 'none'" in policy and "frame-ancestors 'none'" in policy
    assert f'<script nonce="{nonce}">' in page and "{{nonce}}" not in page
    assert nonce not in get("/").getheader("Content-Security-Policy")
    assert "innerHTML" not in page and not re.search(r"https?://", page)  # names are text, and nothing is fetched


def test_state_and_receipt(get):
    state = json.loads(get("/api/state").read())
    assert (state["spent_usd"], state["reserved_usd"], state["budget_usd"]) == (1.25, 0.5, 5)
    assert state["models"][0]["name"] == "claude" and state["sessions"][0]["kind"] == "gateway"
    response = get("/api/receipt")
    assert re.match(r'attachment; filename="reckon-receipt-\w+\.json"', response.getheader("Content-Disposition"))
    body = json.loads(response.read())
    assert body["spent_usd"] == 1.25 and receipt.verify(body, "ui-test-key")
    assert get("/other").status == 404


def next_event(response):
    fields = {}
    while line := response.readline().decode().rstrip("\n"):
        if not line.startswith(":"):
            name, _, value = line.partition(": ")
            fields[name] = value
    return fields or next_event(response)


def test_events_are_live_and_resume(get, ledger):
    stream = get("/api/events")
    assert stream.getheader("Content-Type").startswith("text/event-stream")
    first = [next_event(stream) for _ in range(3)]
    assert [e["event"] for e in first] == ["ledger", "ledger", "state"]
    ledger.record("loop_block", "t")
    event = next_event(stream)
    assert json.loads(event["data"])["kind"] == "loop_block"
    assert json.loads(next_event(stream)["data"])["events"]["loop_block"] == 1
    for resumed in (get("/api/events", Last_Event_ID=first[1]["id"]), get(f"/api/events?after={first[1]['id']}")):
        assert next_event(resumed)["id"] == event["id"]


@pytest.mark.parametrize("path", ["/", "/api/state", "/api/events", "/api/receipt"])
def test_only_this_machine_and_only_reading(get, path):
    for headers in ({"Host": "evil.example"}, {"Host": "127.0.0.1.evil.example"}, {"Origin": "https://evil.example"},
                    {"Origin": "null"}):  # fmt: skip
        response = get(path, **headers)
        assert response.status == 403 and b"spent" not in response.read()
    assert get(path, "POST").status == 405
    ok = get(path, Host="localhost:4811", Origin="http://127.0.0.1:4811")
    assert ok.status == 200 and ok.getheader("Access-Control-Allow-Origin") is None
