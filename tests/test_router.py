"""Routing: what looks easy, where it goes, and what happens when the cheaper model fails."""

import json
import random
from decimal import Decimal as D

import pytest
from conftest import CARBON, GPT, OPUS, SOL
from mock_upstream import Upstream

from reckon_proxy.cli import main
from reckon_proxy.gateway import ANTHROPIC, GOOGLE, OPENAI, RESPONSES, read_history
from reckon_proxy.ledger import StateDB
from reckon_proxy.pricing import PriceBook
from reckon_proxy.router import AUTO, CONSERVATIVE, EASY, HARD, MEDIUM, Router, Target, assess, count_symbols

HAIKU, SONNET, LUNA = "claude-haiku-5-5", "claude-sonnet-5-6", "gpt-6-luna"
RENAME, FLAG = "rename foo to bar in cli.py", "Please add a --json flag to the status command and cover it with a test"


def code(lines):
    return "add a case\n```python\n" + "\n".join(lines) + "\n```"


@pytest.mark.parametrize("text, level", [
    (RENAME, EASY), ("Fix the typo in README.md", EASY),
    (code(["def f():", "    return 1"]) + " and a docstring", EASY),
    (FLAG, MEDIUM), ("fix it", MEDIUM), ("rename a.py, b.py and c.py", MEDIUM),
    ("rename x to y\n" + "z " * 400, MEDIUM), (code([f"def f{i}(): pass" for i in range(5)]) + " rename", MEDIUM),
    ("refactor the scheduler", HARD), ("x" * 4001, HARD), ("rename in a.py b.py c.py d.py", HARD),
    ("fix the typo\nTraceback (most recent call last):\n  boom", HARD), ("fix\n    at run (app.js:10:3)", HARD),
    ("rename the password field", HARD), ("list the ways this is open to SQL injection", HARD),
    (code([f"def f{i}(): pass" for i in range(25)]), HARD), ("", HARD),
])  # fmt: skip
def test_what_looks_hard(text, level):
    assert assess([text]).level == level


def test_a_task_never_gets_easier():
    order = [EASY, MEDIUM, HARD]
    said = [RENAME, "thanks, go on", FLAG, "ok", "now refactor it all", "fix the typo in the docs"]
    levels = [order.index(assess(said[:n]).level) for n in range(1, len(said) + 1)]
    assert levels == [0, 0, 1, 1, 2, 2]


def test_a_task_never_gets_easier_whatever_is_said():
    rng, order = random.Random(3), [EASY, MEDIUM, HARD]
    things = [RENAME, FLAG, "ok", "thanks", "is this a vulnerability?", "refactor it", "x" * 5000, "see a.py and b.py",
              "at c.py, d.py", code(["def f(): pass"] * 13), "Traceback (most recent call last):", "fix the typo",
              ]  # fmt: skip
    for _ in range(500):
        said = rng.choices(things, k=6)
        levels = [order.index(assess(said[:n]).level) for n in range(1, 7)]
        assert levels == sorted(levels), said


@pytest.mark.parametrize("policy, turns, failures", [(AUTO, 40, 3), (CONSERVATIVE, 15, 1)])
def test_work_that_goes_badly_becomes_hard(policy, turns, failures):
    assert assess([RENAME], turns - 1, failures - 1, policy).level == EASY
    assert assess([RENAME], turns, 0, policy).why == "many turns"
    assert assess([RENAME], 0, failures, policy).why == "failing tool calls"


def test_symbols_are_counted_in_any_language():
    assert count_symbols("python", "class A:\n def f(self): return [x for x in y if x and z]") == 4
    assert count_symbols("go", "func f() { if a && b { for { } } }") == 4
    assert count_symbols("python", "def broken(:\n if x") == 2


@pytest.mark.parametrize("api, body, said, turns, failures", [
    (ANTHROPIC, {"messages": [
        {"role": "user", "content": [{"type": "text", "text": "<system-reminder>x" * 999},
                                     {"type": "text", "text": "a"}]},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "1", "name": "t", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "1", "is_error": True, "content": "bad"}]},
    ]}, ["a"], 1, 1),
    (OPENAI, {"messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "a"},
                           {"role": "tool", "tool_call_id": "1", "content": "Error: x"}]}, ["a"], 0, 1),
    (RESPONSES, {"input": "a"}, ["a"], 0, 0),
    (RESPONSES, {"input": [{"type": "message", "role": "user", "content": [
        {"type": "input_text", "text": "<environment_context>x"}]}, {"role": "user", "content": "a"}]}, ["a"], 0, 0),
    (GOOGLE, {"contents": [{"parts": [{"text": "a"}]}, {"role": "model", "parts": [{"text": "b"}]}]}, ["a"], 1, 0),
    (OPENAI, {"messages": "junk"}, ["junk"], 0, 0),
    (OPENAI, {"messages": [1, {"role": "user", "content": 5}]}, [], 0, 0),
])  # fmt: skip
def test_only_what_a_person_typed_is_read(api, body, said, turns, failures):
    history = read_history(api, body)
    assert (history.said, history.turns, history.failures) == (said, turns, failures)


@pytest.mark.parametrize("model, easy, medium", [
    (OPUS, HAIKU, SONNET), (SONNET, HAIKU, SONNET), (HAIKU, HAIKU, HAIKU), ("claude-unknown-9", None, None),
    (SOL, LUNA, "gpt-6.1-terra"), (GPT, LUNA, GPT), ("gpt-5.4-nano", None, None), ("llama-3", None, None),
    (CARBON, "gemini-3.5-flash-lite", "gemini-3.8-flash"),
])  # fmt: skip
def test_only_to_a_model_that_costs_no_more(model, easy, medium):
    router = Router(PriceBook())
    for text, expected in ((RENAME, easy), (FLAG, medium)):
        assert router.choose(model, assess([text]), "c", servers=False) == (expected or model)


def test_conservative_leaves_medium_tasks_alone_and_a_dearer_target_is_ignored():
    router = Router(PriceBook(), CONSERVATIVE)
    assert router.choose(OPUS, assess([FLAG]), "c", False) == OPUS
    assert router.choose(OPUS, assess([RENAME]), "c", False) == HAIKU
    assert Router(PriceBook(), AUTO, [Target(EASY, OPUS)]).choose(HAIKU, assess([RENAME]), "c", False) == HAIKU


# through a real gateway


def ask(text):
    return [{"role": "user", "content": text}]


def models(upstream):
    return [r["body"].get("model") or r["path"].split("/")[-1] for r in upstream.requests]


def test_nothing_is_routed_unless_asked(gateway, upstream):
    g = gateway()
    g.claude(ask(RENAME))
    assert models(upstream) == [OPUS] and g.stop()["routing"] is None


@pytest.mark.parametrize("stream", [False, True])
def test_routing_changes_the_model_and_nothing_else(gateway, upstream, tmp_path, stream):
    db = tmp_path / "s.db"
    g = gateway("--route-policy", "auto", "--state-db", str(db))
    response, _ = g.claude(ask(RENAME), stream=stream)
    assert response.status == 200
    assert upstream.requests[0]["body"] == {
        "model": HAIKU, "max_tokens": 100, "messages": ask(RENAME), "stream": stream,
    }  # fmt: skip
    g.claude(ask("refactor the scheduler"))
    receipt = g.stop()
    assert models(upstream) == [HAIKU, OPUS]
    # 54,000 prompt tokens stay under Haiku's limit for the short price
    haiku = (1000 * D("0.1") + 1000 * D("0.125") + 2000 * D("0.2") + 50_000 * D("0.01") + 200 * D("0.5")) / 1_000_000
    opus = D("0.039")
    assert receipt["models"][HAIKU]["cost_usd"] == pytest.approx(float(haiku), abs=1e-12)
    assert receipt["routing"] == {"policy": "auto", "routed": 1, "fell_back": 0, "escalated": 0,
                                  "saved_usd": pytest.approx(float(opus - haiku), abs=1e-12)}  # fmt: skip
    snapshot = StateDB(db, "status", create=False).snapshot()
    assert snapshot["routing"] == {"requests": 1, "saved_usd": pytest.approx(float(opus - haiku), abs=1e-9)}
    assert snapshot["spent_usd"] == pytest.approx(float(opus + haiku), abs=1e-9)
    [event] = [e for e in StateDB(db, "status", create=False).events() if e["kind"] == "routed"]
    assert event["details"]["asked_for"] == OPUS and RENAME not in json.dumps(event)


def test_every_api_is_routed(gateway, upstream):
    g = gateway("--route-policy", "auto")
    g.gpt(ask(RENAME), stream=True)
    g.codex(ask(RENAME))
    g.gemini([{"role": "user", "parts": [{"text": RENAME}]}], stream="sse")
    sent = [r["path"] for r in upstream.requests]
    assert models(upstream)[:2] == [LUNA, LUNA]
    assert sent[2] == "/v1beta/models/gemini-3.5-flash-lite:streamGenerateContent?alt=sse"
    assert g.stop()["routing"]["routed"] == 3


def test_requests_whose_history_is_elsewhere_are_left_alone(gateway, upstream):
    g = gateway("--route-policy", "auto")
    g.codex(ask(RENAME), store=True)
    g.codex(ask(RENAME), previous_response_id="r1")
    g.gemini([{"role": "user", "parts": [{"text": RENAME}]}], cachedContent="cachedContents/1")
    assert models(upstream) == [SOL, SOL, f"{CARBON}:generateContent"]


def test_a_conversation_moves_up_once_and_stays(gateway, upstream):
    g = gateway("--route-policy", "auto")
    talk = ask(RENAME)
    for text in ("yes", "now refactor the whole project", "thanks", "fix the typo"):
        g.claude(talk)
        talk = [*talk, {"role": "assistant", "content": "done"}, *ask(text)]
    g.claude(talk)
    assert models(upstream) == [HAIKU, HAIKU, OPUS, OPUS, OPUS]
    assert g.stop()["routing"]["escalated"] == 1


def test_a_loop_moves_a_conversation_up(gateway, upstream):
    g = gateway("--route-policy", "auto", "--max-repeats", "2")
    talk = ask(RENAME)
    for n in range(3):
        g.claude(talk)
        talk = [*talk, {"role": "assistant", "content": [{"type": "tool_use", "id": f"{n}", "name": "t", "input": {}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"{n}", "is_error": True,
                                              "content": "bad"}]}]  # fmt: skip
    assert models(upstream) == [HAIKU, HAIKU, OPUS]


@pytest.mark.parametrize("status", [400, 404, 429, 529, 0])
def test_a_failure_goes_to_the_model_that_was_asked_for(gateway, upstream, status):
    upstream.failing[HAIKU] = status
    g = gateway("--route-policy", "auto")
    response, data = g.claude(ask(RENAME))
    assert response.status == 200 and json.loads(data)["model"] == OPUS
    upstream.failing.clear()
    g.claude(ask(RENAME))  # the same conversation, which doesn't try it again
    assert models(upstream) == [HAIKU, OPUS, OPUS]
    receipt = g.stop()
    assert receipt["routing"]["fell_back"] == 1 and receipt["routing"]["saved_usd"] == 0
    assert HAIKU not in receipt["models"] or status == 0  # a request that vanished may have been billed


def test_when_both_fail_the_client_hears_from_the_one_it_asked_for(gateway, upstream):
    upstream.failing = {HAIKU: 404, OPUS: 529}
    assert gateway("--route-policy", "auto").claude(ask(RENAME))[0].status == 529


def test_a_stream_that_breaks_off_moves_the_next_request(gateway, upstream):
    upstream.failing[HAIKU] = -1
    g = gateway("--route-policy", "auto")
    with pytest.raises(Exception, match="IncompleteRead"):
        g.claude(ask(RENAME), stream=True)
    assert g.claude(ask(RENAME), stream=True)[0].status == 200
    assert models(upstream) == [HAIKU, OPUS]


def test_the_budget_also_covers_the_fallback(gateway, upstream):
    upstream.failing[HAIKU] = 400
    g = gateway("--route-policy", "auto", "--budget-usd", "0.001")
    text = RENAME + " " + "x" * 500
    assert g.claude([*ask(text), {"role": "assistant", "content": "y" * 4000}, *ask("go on")])[0].status == 429
    assert models(upstream) == [HAIKU]


@pytest.fixture
def server():
    other = Upstream()
    yield other
    other.close()


def test_a_local_server_gets_no_credentials_and_costs_nothing(gateway, upstream, server):
    g = gateway("--route-policy", "auto", "--route-target", f"easy=qwen3,{server.url}/v1",
                "--upstream-key-env", "openai=MY_KEY", env={"MY_KEY": "sk-" + "mine-123"})  # fmt: skip
    g.gpt(ask(RENAME), stream=True)
    g.gpt(ask(FLAG))
    [sent] = server.requests
    assert sent["path"] == "/v1/chat/completions" and sent["body"]["model"] == "qwen3"
    assert not {"authorization", "x-api-key", "cookie"} & {k.lower() for k in sent["headers"]}
    assert "mine-123" not in str(sent) and "k-123" not in str(sent)
    assert models(upstream) == [GPT]
    receipt = g.stop()
    assert receipt["models"]["qwen3"]["cost_usd"] == 0
    assert receipt["routing"]["saved_usd"] == pytest.approx(0.012, abs=1e-12)


def test_a_local_server_only_gets_the_format_it_speaks_and_can_be_named(gateway, upstream, server):
    g = gateway("--route-policy", "auto", "--route-target", f"easy=qwen3,{server.url}/v1")
    g.claude(ask(RENAME))
    assert models(upstream) == [HAIKU]
    assert g.gpt(ask("anything"), model="qwen3")[0].status == 200
    assert models(server) == ["qwen3"]


def test_a_local_server_that_is_down_is_not_noticed_by_the_client(gateway, upstream):
    g = gateway("--route-policy", "auto", "--route-target", "easy=qwen3,http://127.0.0.1:9/v1")
    assert g.gpt(ask(RENAME))[0].status == 200
    assert models(upstream) == [GPT]


@pytest.mark.parametrize("options", [
    ["--route-target", "easy=x"], ["--route-policy", "auto", "--route-target", "hard=x"],
    ["--route-policy", "auto", "--route-target", "easy="], ["--route-policy", "auto", "--route-target", "easy=x,"],
    ["--route-policy", "auto", "--route-target", "easy=x,http://example.com/v1"], ["--route-policy", "always"],
])  # fmt: skip
def test_bad_options(options):
    with pytest.raises(SystemExit):
        main(["gateway", *options])


def test_a_target_without_a_price_is_refused(capsys):
    assert main(["gateway", "--route-policy", "auto", "--route-target", "easy=x,https://example.com/v1"]) == 2
    assert "--price x=IN,OUT" in capsys.readouterr().err
