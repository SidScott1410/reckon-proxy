"""The GPU estimate: the port against berth's own numbers, and what it reads from a state database."""

import json
from decimal import Decimal as D
from pathlib import Path

import pytest

from reckon_proxy.cli import main
from reckon_proxy.ledger import StateDB
from reckon_proxy.placement import GPUS, MODELS, Traffic, Workload, compare, fleet

# From berth 0.8.0, commit 531a486: GPU, model, prompt, output, batch, requests per second, bound on the first token,
# and, if that is feasible, GPUs, replicas, first token, the same at p99, time per token and dollars per hour
REFERENCE = json.loads(Path(__file__).with_name("berth_reference.json").read_text())


@pytest.mark.parametrize("row", REFERENCE, ids=lambda r: "-".join(map(str, r[:7])))
def test_the_same_numbers_as_berth(row):
    gpu, model, prompt, output, batch, rps, bound, *expected = row
    f = fleet(gpu, GPUS[gpu], MODELS[model], Workload(prompt, output, rps, bound), batch)
    found = [f.devices, f.replicas, f.first_token_ms, f.p99_first_token_ms, f.per_token_ms, f.usd_per_hour]
    assert bool(f.why_not) != bool(expected)
    if expected:
        assert found == pytest.approx(expected, rel=1e-9)


def busy(times=1, usd=100.0):
    return Traffic(1000 * times, 2_000_000 * times, 300_000 * times, usd * times, 10, 200 * times)


def test_more_traffic_breaks_even_and_prices_matter():
    def row(traffic, **prices):
        e = compare(traffic, "llama3-8b", prices, 10_000, 50)
        return next(r for r in e["gpus"] if r["gpu"] == "l40s")

    assert row(busy())["break_even_times_traffic"] == 1  # $10 an hour against one card
    small = row(busy(usd=1.0))
    assert small["break_even_times_traffic"] > 5 and small["basis"] == "measured"
    needed = small["break_even_times_traffic"]
    assert row(busy(usd=1.0), l40s=1.9)["break_even_times_traffic"] == pytest.approx(2 * needed, rel=0.15)
    assert row(busy(usd=0.0))["break_even_times_traffic"] is None


def test_the_fleet_is_sized_for_the_busiest_hour():
    calm, peaky = busy(), Traffic(1000, 2_000_000, 300_000, 100.0, 10, 900)
    peaks = [compare(t, "llama3-8b", {}, None, None)["traffic"]["peak_requests_per_second"] for t in (calm, peaky)]
    assert peaks == pytest.approx([200 / 3600, 900 / 3600], rel=1e-4)


def test_only_what_was_measured_is_called_measured():
    def basis(prompt, model):
        e = compare(Traffic(10, 10 * prompt, 1000, 1.0, 1, 10), model, {}, None, None)
        return {r["gpu"]: r.get("basis") for r in e["gpus"]}

    assert set(basis(2000, "llama3-8b").values()) == {"measured"}
    assert set(basis(20_000, "llama3-8b").values()) == {"data sheet"}
    assert "measured" not in basis(2000, "llama3-70b").values()


@pytest.fixture
def used(tmp_path):
    path = tmp_path / "s.db"
    state = StateDB(path, "gateway")
    tokens = {"input_tokens": 3000, "output_tokens": 200, "estimated": False}
    for _ in range(3):
        state.settle(state.reserve("m", D("0.1")), [("m", D("0.02"), tokens)])
    state.settle(state.reserve("m", D(1)), [("m", D("0.02"), tokens), ("helper", D("0.01"), tokens)])
    state.reserve("m", D(5))
    state.close()  # which books that last one, with no token counts
    tools = StateDB(path, "wrap")
    tools.charge("search", D(7))
    tools.close()
    return path


def test_traffic_comes_from_model_calls_with_known_tokens(used):
    state = StateDB(used, "status")
    t = state.traffic()
    state.close()
    assert (t.requests, t.prompt_tokens, t.output_tokens, t.left_out) == (4, 15_000, 1000, 1)
    assert t.usd == pytest.approx(0.09)


def test_hours_and_the_busiest_one_come_from_the_ledger(tmp_path, monkeypatch):
    state = StateDB(tmp_path / "s.db", "gateway")
    tokens = {"input_tokens": 1000, "output_tokens": 100, "estimated": False}
    start = 1_800_000_000 // 3600 * 3600
    for minute in (0, 125, 126, 127, 240):
        monkeypatch.setattr("time.time", lambda at=start + minute * 60: at)
        state.settle(state.reserve("m", D("0.1")), [("m", D("0.1"), tokens)])
    t = state.traffic()
    state.close()
    assert (t.hours, t.busiest_hour) == (4, 3) and t.peak_rps == pytest.approx(3 / 3600)


def test_a_short_burst_is_not_scaled_up():
    e = compare(Traffic(300, 300_000, 30_000, 13.5, 0.001, 300), "llama3-8b", {}, None, None)
    assert e["api"]["usd_per_hour"] == 13.5
    assert e["traffic"]["peak_requests_per_second"] == pytest.approx(300 / 3600, rel=1e-4)


def test_command(used, tmp_path, capsys):
    assert main(["estimate", "--state-db", str(used), "--model", "llama3-8b", "--gpu-price", "l40s=0.5"]) == 0
    out = capsys.readouterr().out
    assert "4 model calls" in out and "1 calls are left out" in out and "less than an hour" in out
    assert "nothing about quality" in out
    assert main(["estimate", "--state-db", str(used), "--json", "--gpu-price", "l40s=0.5"]) == 0
    e = json.loads(capsys.readouterr().out)
    assert {r["gpu"]: r["gpu_usd_per_hour"] for r in e["gpus"]}["l40s"] == 0.5
    StateDB(tmp_path / "empty.db", "wrap").close()
    assert main(["estimate", "--state-db", str(tmp_path / "empty.db")]) == 1
    assert main(["estimate", "--state-db", str(tmp_path / "none.db")]) == 2
    assert not (tmp_path / "none.db").exists()
