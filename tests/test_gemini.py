"""The Gemini API through a real gateway process, with a mock provider behind it."""

import json
import re
from datetime import date
from decimal import Decimal as D

import pytest
from conftest import CARBON, read_until

from reckon_proxy.gateway import (
    GOOGLE,
    _elements,
    _without_key,
    add_warnings,
    estimate_prompt_tokens,
    find_loops,
    max_output_tokens,
)
from reckon_proxy.pricing import PriceBook, google_charges

# uncached 4000 x $4, cached 6000 x $0.20, output and thinking 500 x $20, per million
CARBON_USD = 0.016 + 0.0012 + 0.010
FAKE_KEY = "AI" + "za" + "Sy0" * 11 + "ab"  # the shape of a Google key, and not one


@pytest.mark.parametrize("stream", ["", "sse", "array"])
def test_gemini_is_forwarded_unchanged_and_priced_exactly(gateway, upstream, stream):
    g = gateway()
    response, data = g.gemini(stream=stream, systemInstruction={"parts": [{"text": "be brief"}]})
    assert response.status == 200
    sent = upstream.requests[0]
    assert sent["headers"]["x-goog-api-key"] == "k-123"
    assert sent["path"].startswith(f"/v1beta/models/{CARBON}:")
    assert sent["body"]["systemInstruction"] == {"parts": [{"text": "be brief"}]}
    if stream == "sse":
        assert data.count(b"data: ") == 2
    elif stream:
        assert [d["usageMetadata"]["promptTokenCount"] for d in json.loads(data)] == [10_000, 10_000]
    receipt = g.stop()
    assert receipt["spent_usd"] == pytest.approx(CARBON_USD, abs=1e-12)
    assert receipt["requests"]["estimated"] == 0
    assert receipt["models"][CARBON]["output_tokens"] == 500


@pytest.mark.parametrize("stream", ["sse", "array"])
def test_pieces_arrive_as_they_are_produced_and_a_cut_stream_is_charged(gateway, upstream, stream):
    g = gateway()
    upstream.stall.set()
    path = f"/v1beta/models/{CARBON}:streamGenerateContent" + ("?alt=sse" if stream == "sse" else "")
    conn, response = g.open(path, {"contents": []})
    read_until(response, b"hhh")  # while the provider is still holding back the rest
    conn.close()
    receipt = g.stop()
    # the prompt as reported, and 400 characters of text as 100 tokens
    assert receipt["spent_usd"] == pytest.approx(0.016 + 0.0012 + 0.002, abs=1e-12)
    assert receipt["requests"]["estimated"] == 1


@pytest.mark.parametrize(
    "query", ["fields=candidates", "$fields=candidates", "alt=proto", "$alt=media", "alt=sse&alt=proto"]
)
def test_replies_that_would_hide_their_cost_are_refused(gateway, upstream, query):
    response, data = gateway().gemini(query=query)
    assert response.status == 400 and not upstream.requests
    assert json.loads(data)["error"]["details"][0]["reason"] == "UNSUPPORTED_OPTION"


def test_headers_that_would_hide_the_cost_are_dropped(gateway, upstream):
    headers = {"X-Goog-FieldMask": "candidates", "X-HTTP-Method-Override": "GET", "x-goog-api-client": "a"}
    gateway().post(f"/v1beta/models/{CARBON}:generateContent", {"contents": []}, headers)
    sent = {k.lower() for k in upstream.requests[0]["headers"]}
    assert "x-goog-api-client" in sent and not sent & {"x-goog-fieldmask", "x-http-method-override"}


@pytest.mark.parametrize("path", [
    f"/v1beta/models/{CARBON}:batchGenerateContent", "/v1beta/cachedContents", "/v1beta/models/a/b:generateContent",
    f"/v1beta/models/{CARBON}%2F..%2Fother:generateContent", "/v1beta/tunedModels/x:generateContent",
])  # fmt: skip
def test_other_methods_are_not_forwarded(gateway, upstream, path):
    response, data = gateway().post(path, {"contents": []})
    assert response.status == 404 and not upstream.requests
    assert json.loads(data)["error"]["status"] == "NOT_FOUND"


def test_counting_tokens_and_listing_models_are_free(gateway, upstream):
    g = gateway("--budget-usd", "0")
    assert g.post(f"/v1beta/models/{CARBON}:countTokens", {"contents": []})[0].status == 200
    assert g.get("/v1beta/models?pageSize=5").status == 200
    paths = [r["path"] for r in upstream.requests]
    assert paths == [f"/v1beta/models/{CARBON}:countTokens", "/v1beta/models?pageSize=5"]
    assert g.stop()["spent_usd"] == 0


def test_the_budget_stops_it_in_words_gemini_cli_does_not_retry(gateway, upstream):
    g = gateway("--budget-usd", "0.02")
    assert g.gemini()[0].status == 200
    response, data = g.gemini()
    error = json.loads(data)["error"]
    assert (response.status, error["code"], error["status"]) == (400, 400, "FAILED_PRECONDITION")
    assert re.search(r"\bspending cap\b", error["message"]) and error["details"][0]["reason"] == "BUDGET_EXHAUSTED"
    assert len(upstream.requests) == 1


def test_the_gateways_key_replaces_the_clients_in_both_places(gateway, upstream):
    g = gateway("--upstream-key-env", "MY_KEY", env={"MY_KEY": FAKE_KEY})
    g.gemini(stream="sse", query="key=mine&prettyPrint=false")
    [sent] = upstream.requests
    assert sent["headers"]["x-goog-api-key"] == FAKE_KEY and "k-123" not in str(sent)
    assert sent["path"].endswith("?alt=sse&prettyPrint=false")
    g.stop()
    assert FAKE_KEY not in g.log


def test_a_key_in_the_url_is_passed_on_and_not_logged(gateway, upstream):
    g = gateway()
    g.gemini(query="key=url-key-1")
    g.gemini(query="key=url-key-1&fields=x")
    assert "key=url-key-1" in upstream.requests[0]["path"]
    g.stop()
    assert "url-key-1" not in g.log and "url-key-1" not in g.receipt_path.read_text()


@pytest.mark.parametrize("path, clean", [
    ("/a?key=1", "/a"), ("/a?k%65y=1&alt=sse", "/a?alt=sse"), ("/a?keys=1", "/a?keys=1"), ("/a", "/a"),
    ("/a?x=&key=1&key=2", "/a?x="),
])  # fmt: skip
def test_a_key_is_taken_out_of_a_url(path, clean):
    assert _without_key(path) == clean


# loops


def turn(n, error="no such file", ids=True, snake=False):
    call, result = ("function_call", "function_response") if snake else ("functionCall", "functionResponse")
    extra = {"id": f"c{n}"} if ids else {}
    return [
        {"role": "model", "parts": [{call: {"name": "read", "args": {"path": "a"}, **extra}}]},
        {"role": "user", "parts": [{result: {"name": "read", "response": {"error": error}, **extra}}]},
    ]


def talk(times, **kwargs):
    return [{"role": "user", "parts": [{"text": "go"}]}, *(m for n in range(times) for m in turn(n, **kwargs))]


@pytest.mark.parametrize("kwargs", [{}, {"ids": False}, {"snake": True}, {"ids": False, "snake": True}])
def test_gemini_loops(gateway, upstream, kwargs):
    g = gateway("--on-loop", "block")
    assert g.gemini(talk(3, **kwargs))[0].status == 200
    result = next(iter(upstream.requests[0]["body"]["contents"][-1]["parts"][0].values()))
    assert result["response"]["error"] == "no such file" and "Loop detected" in result["response"]["warning"]
    response, data = g.gemini(talk(4, **kwargs))
    assert response.status == 400 and "stopped" in json.loads(data)["error"]["message"]
    assert g.gemini([*talk(4, **kwargs), {"role": "user", "parts": [{"text": "try b"}]}])[0].status == 200


def test_results_without_ids_belong_to_their_own_calls():
    def both(a, b):
        call = lambda path: {"functionCall": {"name": "read", "args": {"path": path}}}  # noqa: E731
        result = lambda response: {"functionResponse": {"name": "read", "response": response}}  # noqa: E731
        return [{"role": "model", "parts": [call("a"), call("b")]}, {"role": "user", "parts": [result(a), result(b)]}]

    contents = [m for _ in range(3) for m in both({"error": "gone"}, {"output": "fine"})]
    [loop] = find_loops(GOOGLE, {"contents": contents}, 3)
    assert loop.count == 3
    bad, ok = {"error": "x"}, {"output": "ok"}
    mixed = [*both(bad, ok), *both(ok, bad), *both(bad, ok)]
    assert find_loops(GOOGLE, {"contents": mixed}, 2) == []


@pytest.mark.parametrize("output, failed", [
    ("Output: 2 failed\nExit Code: 1", True), ("Output: fine", False), ("Error: nope", True),
    ("Output: say Exit Code: 1", False),
])  # fmt: skip
def test_a_failed_command_in_gemini_cli_counts(output, failed):
    contents = []
    for _ in range(3):
        result = {"functionResponse": {"name": "sh", "response": {"output": output}}}
        contents.append({"role": "model", "parts": [{"functionCall": {"name": "sh", "args": {}}}]})
        contents.append({"role": "user", "parts": [result]})
    assert bool(find_loops(GOOGLE, {"contents": contents}, 3)) is failed


def test_a_warning_survives_a_result_that_is_not_an_object():
    loop = find_loops(GOOGLE, {"contents": talk(3)}, 3)[0]
    loop.holder["response"] = None
    add_warnings([loop])
    assert "Loop detected" in loop.holder["response"]["warning"]


# prices


def usd(model, today=date(2026, 12, 23), searches=0, **raw):
    [charge] = google_charges(PriceBook(today=lambda: today), model, raw, searches)
    return charge.usd * 1_000_000, charge.exact


@pytest.mark.parametrize("model, raw, expected", [
    (CARBON, {"promptTokenCount": 1000, "candidatesTokenCount": 10, "thoughtsTokenCount": 5}, 4000 + 300),
    (CARBON, {"promptTokenCount": 1000, "toolUsePromptTokenCount": 100}, 4400),
    (CARBON, {"promptTokenCount": 1000, "serviceTier": "flex"}, 2000),
    (CARBON, {"promptTokenCount": 1000, "serviceTier": "PRIORITY"}, 7200),
    ("gemini-3.1-pro-preview", {"promptTokenCount": 200_000}, 400_000),
    ("gemini-3.1-pro-preview", {"promptTokenCount": 200_001, "candidatesTokenCount": 10}, 800_004 + 180),
    ("gemini-3-flash-preview", {"promptTokenCount": 1000, "cachedContentTokenCount": 1000, "serviceTier": "flex"}, 50),
    ("gemini-2.5-flash-lite", {"promptTokenCount": 1000, "promptTokensDetails": [
        {"modality": "TEXT", "tokenCount": 600}, {"modality": "AUDIO", "tokenCount": 400}]}, 60 + 120),
    ("gemini-2.5-flash-lite", {"promptTokenCount": 1000, "cachedContentTokenCount": 400,
        "promptTokensDetails": [{"modality": "AUDIO", "tokenCount": 1000}],
        "cacheTokensDetails": [{"modality": "AUDIO", "tokenCount": 400}]}, 180 + 12),
])  # fmt: skip
def test_gemini_prices(model, raw, expected):
    assert usd(model, **raw) == (D(expected), True)


def test_the_half_price_ends_with_the_year():
    assert usd("gemini-3.8-flash", date(2026, 12, 31), promptTokenCount=1000)[0] == 750
    assert usd("gemini-3.8-flash", date(2027, 1, 1), promptTokenCount=1000)[0] == 1500
    mine = PriceBook({"gemini-3.8-flash": (D(1), D(2))}, today=lambda: date(2027, 6, 1))
    assert mine.get("gemini-3.8-flash").input == 1  # a price someone set is theirs


def test_searches_and_unknown_tiers_are_marked_as_estimates():
    assert usd(CARBON, searches=2) == (28_000, False)
    assert usd("gemini-2.5-flash-lite", searches=5) == (35_000, False)
    assert usd(CARBON, promptTokenCount=1000, serviceTier="warp") == (7200, False)


def test_searches_are_counted_from_the_reply(gateway, upstream):
    upstream.extra = {"candidates": [{"finishReason": "STOP", "groundingMetadata": {"webSearchQueries": ["a", "b"]}}]}
    g = gateway()
    g.gemini(stream="sse")  # both pieces have it, and it is the same two
    receipt = g.stop()
    assert receipt["spent_usd"] == pytest.approx(CARBON_USD + 0.028, abs=1e-12)
    assert receipt["models"][CARBON]["web_searches"] == 2 and receipt["requests"]["estimated"] == 1


def test_estimates_read_geminis_fields():
    image = {"parts": [{"inline_data": {"mime_type": "image/png", "data": "A" * 100_000}}]}
    assert 1600 <= estimate_prompt_tokens({"contents": [image]}) < 1650
    assert estimate_prompt_tokens({"system_instruction": {"parts": [{"text": "a" * 4000}]}}) > 1000
    assert max_output_tokens({"generationConfig": {"maxOutputTokens": 50, "candidateCount": 3}}) == 150
    assert max_output_tokens({"generation_config": {"max_output_tokens": 50}}) == 50


class Lines:
    def __init__(self, data):
        self.lines = data.splitlines(keepends=True)

    def read1(self, _size):
        return self.lines.pop(0) if self.lines else b""


@pytest.mark.parametrize("data, found", [
    (b'[{"a": "]}{["}\n,\r\n{"a": {"b": [1]}}\n]', [{"a": "]}{["}, {"a": {"b": [1]}}]),
    (b'[{"a": 1},{"a": 2}]', [{"a": 1}, {"a": 2}]),
    (b'[{"a": "\\\\"},\n{"a": "\\"]"}]', [{"a": "\\"}, {"a": '"]'}]),
    (b'[]', []), (b'[{"a": 1', []), (b"garbage\n]]]\n", []),
])  # fmt: skip
def test_a_json_array_is_read_as_it_arrives(data, found):
    pieces = list(_elements(Lines(data)))
    assert b"".join(raw for raw, _ in pieces) == data
    assert [value for _, value in pieces if value is not None] == found
