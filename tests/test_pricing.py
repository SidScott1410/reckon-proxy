from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from reckon_proxy.cli import main
from reckon_proxy.pricing import PriceBook, Usage, anthropic_charges, cost, openai_charges, responses_charges

BOOK = PriceBook()


def total(charges):
    return sum(c.usd for c in charges)


@pytest.mark.parametrize(
    "model, same_as",
    [("claude-haiku-4-5-20251001", "claude-haiku-4-5"), ("gpt-4.1-2025-04-14", "gpt-4.1"), ("gpt-4o-latest", "gpt-4o")],
)
def test_dated_names_share_a_price(model, same_as):
    assert BOOK.get(model) == BOOK.get(same_as) is not None


@pytest.mark.parametrize("model", ["gpt-5-codex", "claude-opus-9", "gpt-4o-2024-05-13", ""])
def test_no_price_is_better_than_a_similar_one(model):
    assert BOOK.get(model) is None


def test_long_prompts_move_the_whole_request():
    haiku, sol = BOOK.get("claude-haiku-5-5"), BOOK.get("gpt-6.2-sol")
    assert cost(haiku, Usage(input=100_000, output=1000)) == D("0.0105")
    assert cost(haiku, Usage(input=1, cache_read=100_000, output=1000)) == D("0.0075005")
    assert cost(sol, Usage(input=272_001, output=1000)) == (272_001 * D(4) + 1000 * D(15)) / 1_000_000


def test_anthropic_modifiers_multiply():
    raw = {"input_tokens": 1_000_000, "cache_read_input_tokens": 1_000_000}
    assert total(anthropic_charges(BOOK, "claude-opus-5-5", {**raw, "speed": "fast"})) == D("8.4")
    assert total(anthropic_charges(BOOK, "claude-opus-5-6", {**raw, "inference_geo": "us"})) == D("4.62")
    searches = {"output_tokens": 0, "server_tool_use": {"web_search_requests": 3}}
    assert total(anthropic_charges(BOOK, "claude-opus-5-6", searches)) == D("0.03")


def test_hidden_iterations_are_billed_at_their_own_model():
    """Compaction, advisor and declined attempts are left out of the top-level counts."""
    raw = {
        "input_tokens": 1000, "output_tokens": 100,
        "iterations": [
            {"type": "compaction", "input_tokens": 180_000, "output_tokens": 3500},
            {"type": "advisor_message", "model": "claude-opus-5-6", "input_tokens": 2000, "output_tokens": 1000},
            {"type": "message", "input_tokens": 1000, "output_tokens": 100},
        ],
    }  # fmt: skip
    charges = anthropic_charges(BOOK, "claude-sonnet-5-6", raw)
    sonnet = (181_000 * D(2) + 3600 * D(10)) / 1_000_000
    assert total(charges) == sonnet + D("0.028")
    plain = {**raw, "iterations": raw["iterations"][-1:]}
    assert total(anthropic_charges(BOOK, "claude-sonnet-5-6", plain)) == D("0.003")


def test_openai_cache_writes_and_tiers():
    raw = {
        "prompt_tokens": 12_000, "completion_tokens": 0,
        "prompt_tokens_details": {
            "cached_tokens": 4000, "cache_write_tokens": 7000, "cache_write_tokens_details": {"ttl_12h_tokens": 2000},
        },
    }  # fmt: skip
    usd = (1000 * D(2) + 4000 * D("0.1") + 5000 * D("2.5") + 2000 * D(5)) / 1_000_000
    assert total(openai_charges(BOOK, "gpt-6.2-sol", raw)) == usd
    assert total(openai_charges(BOOK, "gpt-6.2-sol", raw, "flex")) == usd / 2
    [fast] = openai_charges(BOOK, "gpt-4.1", {"prompt_tokens": 1_000_000}, "priority")
    assert fast.usd == D("3.5") and fast.exact
    assert not openai_charges(BOOK, "gpt-6.2-sol", raw, "priority")[0].exact


def test_override_keeps_the_models_cache_discount():
    price = PriceBook({"claude-opus-5-6": (D(2), D(10))}).get("claude-opus-5-6")
    assert (price.input, price.output, price.cache_read, price.write_long) == (D(2), D(10), D("0.1"), D(2))
    unknown = PriceBook({"local": (D(1), D(2))}).get("local")
    assert unknown.cache_read == D(1)


def record(provider, model, inp, out, cached=None):
    return SimpleNamespace(
        provider=provider, model_raw=model, input_per_m=inp, output_per_m=out, cached_input_per_m=cached
    )


def test_tokenprice_only_replaces_unambiguous_first_party_prices():
    book = PriceBook(
        {"gpt-4o": (D(9), D(9))},
        [
            record("anthropic", "anthropic/claude-opus-5.6", 3.0, 15.0, 0.15),
            record("azure", "openai/gpt-4.1", 0.01, 0.01),
            record("anthropic", "anthropic/claude-opus-5:batch", 2.5, 12.5),
            record("anthropic", "anthropic/claude-opus-5.5", 4.0, 20.0, 0.2),
            record("anthropic", "anthropic/claude-opus-5.5", 8.0, 40.0, 0.4),
            record("openai", "openai/gpt-4o", 1.0, 1.0),
            record("openai", "openai/gpt-7", 6.0, 30.0),
        ],
    )
    opus = book.get("claude-opus-5-6")
    assert (opus.input, opus.cache_read, opus.source) == (D("3.0"), D("0.15"), "tokenprice")
    for model in ("gpt-4.1", "claude-opus-5", "claude-opus-5-5"):  # another venue, batch, two prices
        assert book.get(model) == BOOK.get(model)
    assert book.get("gpt-4o").source == "override"  # the command line wins
    assert book.get("gpt-7").cache_read == D("6.0")


@pytest.mark.parametrize(
    "option",
    [
        ["--price", "m=1"], ["--price", "1,2"], ["--price", "m=1,x"], ["--port", "70000"], ["--budget-usd", "nan"],
        ["--openai-upstream", "http://example.com"], ["--openai-upstream", "example.com"],
        ["--anthropic-upstream", "http://[bad"], ["--receipt-out", "/no/such/dir/r.json"],
    ],
)  # fmt: skip
def test_bad_gateway_arguments_exit_2(option, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["gateway", *option])
    assert exc.value.code == 2


def test_live_prices_without_the_package(capsys, monkeypatch):
    monkeypatch.setitem(__import__("sys").modules, "tokenprice", None)
    assert main(["gateway", "--live-prices"]) == 2
    assert "needs the tokenprice package" in capsys.readouterr().err


def responses(raw, items=(), tools=None, model="gpt-6.2-sol", tier=None):
    [charge] = responses_charges(PriceBook(), model, raw, tier, items, tools)
    return charge


def test_responses_hosted_tools():
    search = {"type": "web_search_call", "action": {"type": "search"}}
    opened = {"type": "web_search_call", "action": {"type": "open_page"}}
    assert responses({}, [search, search, opened]).usd == D("0.02")
    assert responses({"tool_usage": {"web_search": {"num_requests": 1}}}, [search, search]).usd == D("0.01")
    preview = [{"type": "web_search_preview"}]
    assert responses({}, [search], preview, model="gpt-4.1").usd == D("0.025")
    assert responses({}, [search], preview).usd == D("0.01")
    files = responses({}, [{"type": "file_search_call"}])
    assert files.usd == D("0.0025") and files.exact
    images = responses({"tool_usage": {"image_gen": {"input_tokens": 100, "output_tokens": 1000}}})
    assert images.usd == D("0.0308") and not images.exact
    container = responses({}, [{"type": "code_interpreter_call"}])
    assert container.usd == D("0.03") and not container.exact


def test_responses_long_prompt_and_tier():
    raw = {"input_tokens": 300_000, "output_tokens": 1000}
    assert responses(raw).usd == D("1.2") + D("0.015")
    assert responses(raw, tier="flex").usd == (D("1.2") + D("0.015")) / 2
