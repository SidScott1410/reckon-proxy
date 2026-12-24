"""What the traffic in a state database would cost on rented GPUs, compared with what the APIs charged for it.

The roofline and the queueing model are those of berth-placement 0.8.0 (https://github.com/ReckonResearch/berth,
Apache-2.0), copied so that this package keeps having no dependencies. The tests compare them with berth's own output.

A decode step takes as long as the slower of two things: the arithmetic, or reading the weights and the key-value
cache from memory. Requests then queue for slots as in an M/M/c system, and the fleet is as large as it has to be.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Any

MOST_DEVICES, MOST_REPLICAS = 8, 64  # GPUs in one node, and nodes
USABLE_MEMORY = 0.90
TARGET_UTILIZATION = 0.85  # if no bound on the first token is given
BATCHES = (1, 2, 4, 8, 16, 32)
MEASURED_PROMPT = 7700  # tokens, the longest prompt berth has measured


@dataclass(frozen=True)
class Gpu:
    tflops: float  # dense, 16 bit
    bandwidth_tbs: float
    memory_gb: float
    usd_per_hour: float  # typical on-demand price, which --gpu-price replaces
    compute_efficiency: float = 0.50
    bandwidth_efficiency: float = 0.75
    kv_ladder: tuple[tuple[int, float], ...] = ()  # measured cache bandwidth in GB/s, by batch size


GPUS = {
    "mi300x": Gpu(1307, 5.30, 192, 2.80, 0.35, 0.65,
                  ((1, 3393), (4, 3854), (8, 1950), (12, 872), (16, 633), (20, 366), (24, 479))),
    "h100-sxm": Gpu(989, 3.35, 80, 3.20),
    "h100-pcie": Gpu(756, 2.00, 80, 2.39),
    "a100-80g": Gpu(312, 2.00, 80, 1.40),
    "l40s": Gpu(362, 0.864, 48, 0.95),
}  # fmt: skip


@dataclass(frozen=True)
class Model:
    """Weights and cache in 16 bit."""

    total_b: float  # billions of parameters, which have to fit in memory
    active_b: float  # and those that each token uses
    layers: int
    heads: int
    kv_per_layer: int  # values cached for each token and layer
    head_dim: int = 128

    @property
    def weight_bytes(self) -> float:
        return self.total_b * 2e9

    @property
    def kv_bytes(self) -> int:
        return 2 * self.layers * self.kv_per_layer


MODELS = {
    "llama3-8b": Model(8, 8, 32, 32, 2 * 8 * 128),
    "llama3-70b": Model(70, 70, 80, 64, 2 * 8 * 128),
    "qwen3-30b-a3b": Model(30.5, 3.3, 48, 32, 2 * 4 * 128),
    "deepseek-v3": Model(671, 37, 61, 128, 512 + 64),  # it caches one compressed vector instead of heads
}
# What berth has checked on real hardware. Everything else follows from data sheets.
MEASURED = {(gpu, "llama3-8b") for gpu in GPUS} | {("a100-80g", "qwen3-30b-a3b")}


@dataclass(frozen=True)
class Workload:
    prompt: int
    output: int
    rps: float
    first_token_ms: float | None = None
    per_token_ms: float | None = None


@dataclass(frozen=True)
class Fleet:
    gpu: str
    why_not: str = ""
    batch: int = 0
    devices: int = 0  # GPUs in one replica
    replicas: int = 0
    first_token_ms: float = 0.0
    p99_first_token_ms: float = 0.0
    per_token_ms: float = 0.0
    utilization: float = 0.0
    usd_per_hour: float = 0.0


def erlang_c(servers: int, load: float) -> float:
    """The chance that a request has to wait."""
    if load >= servers:
        return 1.0
    b = 1.0
    for k in range(1, servers + 1):
        b = load * b / (k + load * b)
    return b / (1.0 - load / servers * (1.0 - b))


def p99_wait_s(servers: int, service_s: float, rps: float) -> float:
    waiting = erlang_c(servers, rps * service_s)
    return 0.0 if waiting <= 0.01 else math.log(waiting / 0.01) / (servers / service_s - rps)


def _kv_bandwidth(gpu: Gpu, batch: int) -> float:
    ladder = gpu.kv_ladder
    if not ladder:
        return gpu.bandwidth_tbs * 1e12 * gpu.bandwidth_efficiency
    if batch <= ladder[0][0]:
        return ladder[0][1] * 1e9
    for (low, slow), (high, fast) in zip(ladder, ladder[1:], strict=False):
        if batch <= high:
            return (slow + (batch - low) / (high - low) * (fast - slow)) * 1e9
    return ladder[-1][1] * 1e9


def fleet(name: str, gpu: Gpu, model: Model, work: Workload, batch: int) -> Fleet:
    """The smallest fleet of this GPU that keeps up, with `batch` requests at a time in each replica."""
    context = work.prompt + work.output // 2
    cache = batch * context * model.kv_bytes
    devices = max(1, math.ceil((model.weight_bytes + cache) / (gpu.memory_gb * 1e9 * USABLE_MEMORY)))
    if devices > MOST_DEVICES:
        return Fleet(name, f"needs {devices} GPUs in one node")
    scale = devices * 0.85 ** math.log2(devices)  # each doubling loses 15%
    flops = gpu.tflops * 1e12 * gpu.compute_efficiency * scale
    width = model.heads * model.head_dim

    compute_s = batch * (2e9 * model.active_b + 4.0 * model.layers * context * width) / flops
    weights_s = model.active_b * 2e9 / (gpu.bandwidth_tbs * 1e12 * gpu.bandwidth_efficiency * scale)
    step_s = max(compute_s, weights_s + cache / (_kv_bandwidth(gpu, batch) * scale))
    prefill_s = (2e9 * model.active_b * work.prompt + 2.0 * model.layers * work.prompt**2 * width) / flops
    first, each = prefill_s * 1e3, step_s * 1e3
    if work.first_token_ms is not None and first > work.first_token_ms:
        return Fleet(name, f"first token after {first / 1e3:.1f} s")
    if work.per_token_ms is not None and each > work.per_token_ms:
        return Fleet(name, f"{each:.0f} ms for each token")

    service_s = prefill_s + work.output * step_s
    load = work.rps * service_s
    for replicas in range(max(1, math.ceil(load / batch / 0.98)), MOST_REPLICAS + 1):
        slots = replicas * batch
        if load >= slots:
            continue
        p99 = p99_wait_s(slots, service_s, work.rps) * 1e3 + first
        if p99 <= work.first_token_ms if work.first_token_ms is not None else load / slots <= TARGET_UTILIZATION:
            price = replicas * devices * gpu.usd_per_hour
            return Fleet(name, "", batch, devices, replicas, first, p99, each, load / slots, price)
    return Fleet(name, f"needs more than {MOST_REPLICAS} replicas")


def cheapest(name: str, gpu: Gpu, model: Model, work: Workload) -> Fleet:
    options = [fleet(name, gpu, model, work, batch) for batch in BATCHES]
    return min((f for f in options if not f.why_not), key=lambda f: f.usd_per_hour, default=options[0])


def break_even(name: str, gpu: Gpu, model: Model, work: Workload, api_usd_per_hour: float) -> float | None:
    """How many times this traffic it takes for the GPUs to cost no more than the API. None: no amount does.

    Accurate to a tenth, which is more than the estimate deserves.
    """
    times = 1.0
    while times < 1e7:
        option = cheapest(name, gpu, model, replace(work, rps=work.rps * times))
        if option.why_not:
            return None
        if option.usd_per_hour <= api_usd_per_hour * times:
            return times
        times *= 1.1
    return None


@dataclass(frozen=True)
class Traffic:
    """The model calls in a state database."""

    requests: int
    prompt_tokens: int
    output_tokens: int
    usd: float
    hours: float
    busiest_hour: int  # requests
    left_out: int = 0  # calls whose tokens aren't known

    @property
    def rate_hours(self) -> float:
        return max(self.hours, 1.0)  # a short burst says nothing about the rest of the hour

    @property
    def peak_rps(self) -> float:
        """From the busiest hour, since a fleet has to keep up with that one too."""
        return max(self.busiest_hour, self.requests / self.rate_hours) / 3600


def compare(
    traffic: Traffic, model: str, prices: dict[str, float], first_token_ms: float | None, per_token_ms: float | None
) -> dict[str, Any]:
    prompt, output = (max(1, round(n / traffic.requests)) for n in (traffic.prompt_tokens, traffic.output_tokens))
    work = Workload(prompt, output, traffic.peak_rps, first_token_ms, per_token_ms)
    api = traffic.usd / traffic.rate_hours
    rows = []
    for name, gpu in GPUS.items():
        gpu = replace(gpu, usd_per_hour=prices.get(name, gpu.usd_per_hour))
        best = cheapest(name, gpu, MODELS[model], work)
        row: dict[str, Any] = {"gpu": name, "gpu_usd_per_hour": gpu.usd_per_hour, "feasible": not best.why_not}
        if best.why_not:
            row["reason"] = best.why_not
        else:
            measured = (name, model) in MEASURED and prompt <= MEASURED_PROMPT and best.devices == 1
            times = break_even(name, gpu, MODELS[model], work, api)
            row |= {
                "devices": best.devices, "replicas": best.replicas, "batch": best.batch,
                "usd_per_hour": round(best.usd_per_hour, 4), "utilization": round(best.utilization, 6),
                "first_token_ms": round(best.first_token_ms, 1),
                "p99_first_token_ms": round(best.p99_first_token_ms, 1),
                "per_token_ms": round(best.per_token_ms, 2),
                "break_even_times_traffic": None if times is None else round(times, 1),
                "basis": "measured" if measured else "data sheet",
            }  # fmt: skip
        rows.append(row)
    rows.sort(key=lambda r: r.get("usd_per_hour", math.inf))
    return {
        "schema": "reckon-proxy/estimate/v1",
        "model": model,
        "traffic": {
            "requests": traffic.requests, "hours": round(traffic.hours, 3), "prompt_tokens_mean": prompt,
            "output_tokens_mean": output, "peak_requests_per_second": round(work.rps, 6),
            "calls_left_out": traffic.left_out,
        },
        "api": {"usd": round(traffic.usd, 6), "usd_per_hour": round(api, 4)},
        "bounds": {"p99_first_token_ms": first_token_ms, "per_token_ms": per_token_ms},
        "gpus": rows,
    }  # fmt: skip
