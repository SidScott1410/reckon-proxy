"""Credentials: none leaves the machine, and the gateway's own is never shown."""

import http.client
import json

import pytest
from conftest import GPT, OPUS, SOL

from reckon_proxy.cli import main
from reckon_proxy.secrets import MASK, SecretGuard

# Put together here, so that no scanner takes this file for a leak
SECRETS = {
    "Anthropic key": "sk-" + "ant-api03-" + "aB3_" * 20,
    "OpenAI key": "sk-" + "proj-" + "aB3_" * 20,
    "sk- key": "sk-" + "aB3x" * 12,
    "GitHub token": "gh" + "p_" + "a1B2" * 9,
    "AWS access key": "AK" + "IA" + "IOSFODNN7EXAMPLE",
    "PyPI token": "py" + "pi-AgEIcHlwaS5vcmc" + "aB3_" * 20,
    "private key": "-----BEGIN RSA PRIV" + "ATE KEY-----\nMIIEabc\nabc=\n-----END RSA PRIV" + "ATE KEY-----",
}
TOKEN = SECRETS["GitHub token"]
ARGS = json.dumps({"cmd": f"use {TOKEN}"})


@pytest.mark.parametrize("kind", SECRETS)
def test_each_kind_is_found_and_masked_wherever_it_is(kind):
    secret = SECRETS[kind]
    value = {"a": [f"export K='{secret}' # note"], secret: {"b": secret}}
    cleaned, found = SecretGuard().clean(value)
    assert found == [kind]
    assert cleaned == {"a": [f"export K='{MASK}' # note"], MASK: {"b": MASK}}
    assert secret in value  # the original isn't touched
    for before in ("", "=", "\n", "\t", "é"):  # JSON inside a string, as tool arguments are for OpenAI
        as_text = json.dumps({"key": f"a{before}{secret}" if before else secret})
        assert json.loads(SecretGuard().clean(as_text)[0]) == {"key": f"a{before}{MASK}" if before else MASK}


def test_the_other_github_and_router_forms():
    for s in ("gh" + "o_" + "a1B2" * 9, "github" + "_pat_" + "a1B2_" * 9, "sk-" + "or-v1-" + "0a" * 32):
        assert SecretGuard().clean(s)[0] == MASK


@pytest.mark.parametrize("text", [
    "sk-reckon-local", "sk-loading-spinner-container-wrapper-element", "pypi-publish-action-for-everyone-to-use",
    "risk-assessment12345678901234567890", "AKIA", "task-ant-colony-optimization-solver", "gho_st",
])  # fmt: skip
def test_ordinary_text_is_left_alone(text):
    assert SecretGuard().clean(text) == (text, [])


def test_signed_thinking_is_not_altered():
    block = {"type": "thinking", "thinking": TOKEN, "signature": TOKEN}
    assert SecretGuard(redact=True).clean([block]) == ([block], [])


# wrap


def test_wrap_blocks_before_the_server_sees_it(client, tmp_path):
    c = client("--block-secrets", "--receipt-out", str(tmp_path / "r.json"))
    error = c.call("echo", nested={"deep": [f"token {TOKEN}"]})["error"]
    assert error["code"] == -32051 and error["data"] == {"reason": "secret", "tool": "echo"}
    assert "GitHub token" in error["message"]
    assert "error" in c.request("prompts/get", {"name": "p", "arguments": {"k": TOKEN}})
    assert "result" in c.call("echo", ok="sk-reckon-local")
    assert c.seen() == ["echo"]
    c.close()
    assert json.loads((tmp_path / "r.json").read_text())["calls"]["blocked"]["secret"] == 2
    assert TOKEN not in c.stderr.decode() + (tmp_path / "r.json").read_text() + str(error)


def test_wrap_redacts_and_goes_on(client):
    c = client("--redact-secrets")
    assert json.loads(c.call("echo", t=f"a {TOKEN} b")["result"]["content"][0]["text"]) == {"t": f"a {MASK} b"}


def test_a_secret_in_a_name_is_not_logged(client, tmp_path):
    db = tmp_path / "s.db"
    c = client("--block-secrets", "--state-db", str(db))
    assert TOKEN not in str(c.call(TOKEN))
    c.close()
    assert TOKEN not in c.stderr.decode()
    assert TOKEN.encode() not in b"".join(p.read_bytes() for p in tmp_path.glob("s.db*"))


# gateway

CONVERSATIONS = [
    ("/v1/messages", OPUS, "messages", [{"role": "user", "content": f"use {TOKEN}"}]),
    ("/v1/messages", OPUS, "messages", [{"role": "assistant", "content": [
        {"type": "tool_use", "id": "a", "name": "sh", "input": {"cmd": f"use {TOKEN}"}}]}]),
    ("/v1/chat/completions", GPT, "messages", [{"role": "assistant", "tool_calls": [
        {"id": "a", "type": "function", "function": {"name": "sh", "arguments": ARGS}}]}]),
    ("/v1/responses", SOL, "input", [{"type": "function_call_output", "call_id": "a", "output": f"use {TOKEN}"}]),
    ("/v1/messages/count_tokens", OPUS, "messages", [{"role": "user", "content": f"use {TOKEN}"}]),
]  # fmt: skip


@pytest.mark.parametrize("path, model, key, items", CONVERSATIONS)
def test_gateway_blocks_or_redacts(gateway, upstream, path, model, key, items):
    body = {"model": model, "max_tokens": 10, key: items}
    g = gateway("--block-secrets")
    response, data = g.post(path, body)
    assert response.status == 400 and b"GitHub token" in data and upstream.requests == []
    receipt = g.stop()
    assert receipt["requests"]["blocked"]["secret"] == 1 and receipt["spent_usd"] == 0
    g2 = gateway("--redact-secrets")
    assert g2.post(path, body)[0].status == 200
    sent = json.dumps(upstream.requests[0]["body"])
    assert f"use {MASK}" in sent and TOKEN not in sent
    assert TOKEN not in g.log + g2.log + data.decode()


# the gateway's own key

REAL = {"ANT": "sk-" + "ant-api03-" + "Real" * 12, "OAI": "sk-" + "proj-" + "Real" * 12}


def test_the_real_key_replaces_the_dummy_and_is_never_shown(gateway, upstream, tmp_path):
    db = tmp_path / "s.db"
    g = gateway("--upstream-key-env", "ANT", "--upstream-key-env", "openai=OAI", "--state-db", str(db), env=REAL)
    dummy = {"x-api-key": "sk-reckon-local", "Authorization": "Bearer sk-reckon-local", "api-key": "sk-reckon-local"}
    small = {"max_tokens": 9, "messages": [{"role": "user", "content": "hi"}]}
    for path, model in (
        ("/v1/messages", OPUS), ("/v1/messages/count_tokens", OPUS), ("/v1/chat/completions", GPT),
        ("/v1/responses", SOL),
    ):  # fmt: skip
        assert g.post(path, {"model": model, "input": "hi", **small}, dummy)[0].status == 200
        headers = {k.lower(): v for k, v in upstream.requests[-1]["headers"].items()}
        shown = {k: headers.get(k) for k in ("x-api-key", "authorization", "api-key")}
        if model == OPUS:
            assert shown == {"x-api-key": REAL["ANT"], "authorization": None, "api-key": None}
        else:
            assert shown == {"x-api-key": None, "authorization": f"Bearer {REAL['OAI']}", "api-key": None}
        assert "sk-reckon-local" not in str(headers)
    conn = http.client.HTTPConnection("127.0.0.1", g.port, timeout=10)
    conn.request("GET", "/v1/models", headers={"Authorization": "Bearer sk-reckon-local"})
    assert conn.getresponse().status == 200
    assert upstream.requests[-1]["headers"]["Authorization"] == f"Bearer {REAL['OAI']}"
    g.stop()
    everything = g.log + g.receipt_path.read_text()
    stored = b"".join(p.read_bytes() for p in tmp_path.glob("s.db*"))
    for key in REAL.values():
        assert key not in everything and key.encode() not in stored


def test_the_gateways_own_key_is_a_secret_whatever_its_shape(gateway, upstream):
    odd = "plain-looking-value"
    g = gateway("--upstream-key-env", "anthropic=ODD", "--block-secrets", env={"ODD": odd})
    assert g.claude([{"role": "user", "content": f"my key is {odd}"}])[0].status == 400
    assert upstream.requests == [] and odd not in g.log


@pytest.mark.parametrize("value, option, why", [
    ("", "K", "is not set"), ("has a space in it", "anthropic=K", "does not hold"),
    ("line\nbreak-in-key", "openai=K", "does not hold"), ("mystery-key-123", "K", "whose key"),
    ("mystery-key-123", "gemini=K", "expected anthropic="),
])  # fmt: skip
def test_unusable_keys_are_refused_without_showing_them(monkeypatch, capsys, value, option, why):
    monkeypatch.setenv("K", value)
    with pytest.raises(SystemExit):
        main(["gateway", "--upstream-key-env", option])
    err = capsys.readouterr().err
    assert why in err and (not value or value not in err)


@pytest.mark.parametrize("headers, allowed", [
    ({"Host": "evil.example"}, False), ({"Host": "127.0.0.1.evil.example"}, False), ({"Host": "localhost:1"}, True),
    ({"Origin": "https://evil.example"}, False), ({"Origin": "null"}, False), ({"Origin": "http://localhost:3"}, True),
    ({"Origin": "vscode-webview://abc"}, True),
])  # fmt: skip
def test_gateway_answers_only_this_machine(gateway, upstream, headers, allowed):
    g = gateway("--upstream-key-env", "anthropic=ANT", env=REAL)
    for method in ("GET", "POST"):
        conn = http.client.HTTPConnection("127.0.0.1", g.port, timeout=10)
        body = json.dumps({"model": OPUS, "max_tokens": 1, "messages": []}) if method == "POST" else None
        path = "/v1/messages" if body else "/v1/models"
        conn.request(method, path, body, {"anthropic-version": "2023-06-01", **headers})
        assert (conn.getresponse().status == 200) == allowed
    assert len(upstream.requests) == (2 if allowed else 0)
