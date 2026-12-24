"""Measure what docs/BENCHMARKS.md reports. Everything runs against local mocks, so it costs nothing.

    python benchmarks/measure.py          # about a minute; writes benchmarks/results/measure.json
"""

import http.client
import json
import multiprocessing
import os
import platform
import random
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from decimal import Decimal as D
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

from conftest import MOCK, OPUS, Client, Gateway  # noqa: E402
from mock_http_mcp import HttpMcp  # noqa: E402
from mock_upstream import Upstream  # noqa: E402
from test_http_mcp import Proxy  # noqa: E402

from reckon_proxy import __version__  # noqa: E402
from reckon_proxy.ledger import SharedOverBudget, StateDB  # noqa: E402
from reckon_proxy.worktree import WorktreeCheck  # noqa: E402

PROCESSES, PRICE, CAP, RACES, PAUSE_S = 12, D("0.007"), D(1), 20, 0.004
CHARGES, REPEATS, REFUSALS = 2000, 30, 25


def cpu_name():
    if platform.system() == "Darwin":
        command = ["sysctl", "-n", "machdep.cpu.brand_string"]
        return subprocess.run(command, capture_output=True, text=True).stdout.strip()
    return platform.processor() or platform.machine()


def spend(path, source, ready, start):
    state = StateDB(path, source)
    ready.release()
    start.wait()
    try:
        while True:
            time.sleep(random.random() * PAUSE_S)  # without it, one or two processes spend it all in milliseconds
            if source == "wrap":
                state.charge("tool", PRICE)
            else:
                state.settle(state.reserve("model", PRICE), [("model", PRICE, {})])
    except SharedOverBudget:
        state.close()


def race(path):
    """Twelve processes, half charging as `wrap` does and half as `gateway` does, until all are refused."""
    ctx = multiprocessing.get_context("spawn")
    ready, start = ctx.Semaphore(0), ctx.Event()
    StateDB(path, "wrap", CAP).close()
    kinds = ("wrap", "gateway") * (PROCESSES // 2)
    procs = [ctx.Process(target=spend, args=(path, kind, ready, start)) for kind in kinds]
    for p in procs:
        p.start()
    for _ in procs:
        ready.acquire()
    start.set()
    for p in procs:
        p.join()
    rows = sqlite3.connect(path).execute("SELECT at, session, amount FROM events WHERE amount > 0 ORDER BY id")
    calls = rows.fetchall()
    sessions = {s: i for i, s in enumerate(dict.fromkeys(s for _, s, _ in calls))}
    return [[round((at - calls[0][0]) * 1000, 3), sessions[s], amount / 1e12] for at, s, amount in calls]


def measure_races(tmp):
    runs = [race(tmp / f"race{i}.db") for i in range(RACES)]
    totals = [round(sum(c[2] for c in run), 6) for run in runs]
    return {
        "processes": PROCESSES, "call_usd": float(PRICE), "cap_usd": float(CAP), "races": RACES,
        "pause_ms_max": PAUSE_S * 1000,
        "calls_per_race": sorted({len(run) for run in runs}), "highest_total_usd": max(totals),
        "races_over_cap": sum(t > CAP for t in totals),
        "fewest_processes_that_spent": min(len({c[1] for c in run}) for run in runs),
        "plotted_race": runs[0],
    }  # fmt: skip


def measure_charge(tmp):
    state, times = StateDB(tmp / "charge.db", "wrap", D(1000)), []
    for _ in range(CHARGES):
        began = time.perf_counter()
        state.charge("tool", D("0.001"))
        times.append((time.perf_counter() - began) * 1000)
    times.sort()
    return {"charges": CHARGES, "median_ms": statistics.median(times), "p99_ms": times[int(CHARGES * 0.99)]}


def conversation(size):
    """A coding session: tool calls, and results that are source code."""
    source = (ROOT / "src/reckon_proxy/gateway.py").read_text()
    messages, total = [{"role": "user", "content": "Fix the failing test."}], 0
    while total < size:
        n, text = len(messages), source[: min(20_000, size - total)]
        total += len(text)
        call = {"type": "tool_use", "id": f"t{n}", "name": "Read", "input": {"path": f"src/file{n}.py"}}
        result = {"type": "tool_result", "tool_use_id": f"t{n}", "content": text}
        messages += [{"role": "assistant", "content": [call]}, {"role": "user", "content": [result]}]
    return json.dumps({"model": OPUS, "max_tokens": 100, "messages": messages}).encode()


def post(port, body):
    began = time.perf_counter()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    conn.request("POST", "/v1/messages", body, {"Content-Type": "application/json", "x-api-key": "local"})
    response = conn.getresponse()
    response.read()
    conn.close()
    assert response.status == 200, response.status
    return (time.perf_counter() - began) * 1000


def measure_gateway(tmp):
    upstream = Upstream()
    direct = upstream.server.server_address[1]
    modes = {
        "default": [],
        "state_db": ["--state-db", str(tmp / "a.db")],
        "state_db_block_secrets": ["--state-db", str(tmp / "b.db"), "--block-secrets"],
        "route_policy": ["--route-policy", "auto"],
    }
    gateways = {m: Gateway(upstream, tmp / f"{m}.json", *options) for m, options in modes.items()}
    out = {}
    for label, size in (("small", 2_000), ("large", 3_300_000)):
        body = conversation(size)
        times = {m: [] for m in ("direct", *modes)}
        for _ in range(REPEATS):  # taking turns, so that a slow moment hits them all
            times["direct"].append(post(direct, body))
            for m, g in gateways.items():
                times[m].append(post(g.port, body))
            upstream.requests.clear()
        median = {m: statistics.median(t) for m, t in times.items()}
        out[label] = {
            "bytes": len(body), "repeats": REPEATS, "direct_ms": median["direct"],
            "added_ms": {m: median[m] - median["direct"] for m in modes},
        }  # fmt: skip
    for g in gateways.values():
        g.stop()
    upstream.close()
    return out


def measure_wrap(tmp):
    def times(call):
        out = []
        for n in range(500):
            began = time.perf_counter()
            call(n)
            out.append((time.perf_counter() - began) * 1000)
        return statistics.median(out)

    bare = subprocess.Popen(MOCK, stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def direct(n):
        params = {"name": "echo", "arguments": {"n": n}}
        message = {"jsonrpc": "2.0", "id": n, "method": "tools/call", "params": params}
        bare.stdin.write(json.dumps(message).encode() + b"\n")
        bare.stdin.flush()
        bare.stdout.readline()

    base = times(direct)
    bare.stdin.close()
    bare.wait()
    out = {"calls": 500, "direct_ms": base, "added_ms": {}}
    everything = ("--state-db", str(tmp / "w.db"), "--block-secrets", "--code-policy", "--budget-usd", "100")
    for label, options in (("default", ("--budget-usd", "100")), ("everything", everything)):
        c = Client(*options)
        out["added_ms"][label] = times(lambda n, c=c: c.call("echo", n=n)) - base
        c.close()
    return out


def measure_wrap_http(tmp):
    """Each call opens a connection, with and without the proxy, which opens one more to the server."""
    server = HttpMcp()
    everything = ("--state-db", str(tmp / "h.db"), "--block-secrets", "--code-policy", "--budget-usd", "100")
    proxies = {"default": Proxy(server, tmp / "h0.json", "--budget-usd", "100"),
               "everything": Proxy(server, tmp / "h1.json", *everything)}  # fmt: skip
    ports = {"direct": server.server.server_address[1], **{name: p.port for name, p in proxies.items()}}
    times = {name: [] for name in ports}
    for n in range(500):
        params = {"name": "echo", "arguments": {"n": n}}
        body = json.dumps({"jsonrpc": "2.0", "id": n, "method": "tools/call", "params": params})
        for name, port in ports.items():
            began = time.perf_counter()
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
            conn.request("POST", "/mcp", body, {"Content-Type": "application/json"})
            answer = json.loads(conn.getresponse().read())
            conn.close()
            times[name].append((time.perf_counter() - began) * 1000)
            assert answer["id"] == n and "result" in answer, answer
    for p in proxies.values():
        p.stop()
    server.close()
    median = {name: statistics.median(t) for name, t in times.items()}
    added = {name: median[name] - median["direct"] for name in proxies}
    return {"calls": 500, "direct_ms": median["direct"], "added_ms": added}


def measure_worktree(tmp):
    """The check without the time that --verify-cmd itself takes, in a small repository and a larger one."""
    out, here = {}, Path.cwd()
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
    for files in (50, 2000):
        repo = tmp / f"repo{files}"
        for n in range(files):
            path = repo / f"d{n % 40}" / f"f{n}.py"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"x = {n}\n" * 100)
        for command in (["init", "-q"], ["add", "."], ["commit", "-qm", "start"]):
            subprocess.run([*git, "-C", str(repo), *command], check=True)
        os.chdir(repo)
        try:
            check, times = WorktreeCheck("true"), []
            for _ in range(10):
                began = time.perf_counter()
                assert check.check("write_file", {"path": "new.py", "content": "x = 1\n"}) is None
                times.append((time.perf_counter() - began) * 1000)
        finally:
            os.chdir(here)
        out[str(files)] = statistics.median(times)
    return {"repeats": 10, "median_ms_by_files": out}


def measure_refusals(tmp):
    """Send calls that break each rule to real processes, and ask the servers behind them what arrived."""
    token = "gh" + "p_" + "a1B2" * 9  # not a real one
    refused = {}

    def count(rule, code, calls):
        codes = [c.call(tool, **args).get("error", {}).get("code") for tool, args in calls]
        refused[rule] = {"code": code, "sent": len(codes), "refused": codes.count(code)}

    n = range(REFUSALS)
    options = ("--budget-usd", "1", "--cost", "seen=0", "--cost", "fail=0", "--cost", "echo=2", "--on-loop", "block")
    c = Client(*options, "--deny-tools", "spawn", "--code-policy", "--block-secrets")
    for _ in range(3):
        c.call("fail")
    count("budget", -32050, [("echo", {"n": i}) for i in n])
    count("denied tool", -32051, [("spawn", {"n": i}) for i in n])
    count("unsafe code", -32051, [("echo", {"path": f"{i}.py", "content": "eval(x)"}) for i in n])
    count("secret", -32051, [("echo", {"n": i, "key": token}) for i in n])
    count("loop", -32052, [("fail", {}) for i in n])
    reached = len(c.seen()) - 3  # the three failures that made it a loop
    c.close()
    return {"wrap": refused, "reached_the_server": reached}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        tmp = Path(folder)
        results = {
            "version": __version__,
            "machine": {"cpu": cpu_name(), "system": platform.system(),
                        "python": platform.python_version(), "sqlite": sqlite3.sqlite_version},
            "race": measure_races(tmp),
            "charge": measure_charge(tmp),
            "gateway": measure_gateway(tmp),
            "wrap": measure_wrap(tmp),
            "wrap_http": measure_wrap_http(tmp),
            "refusals": measure_refusals(tmp),
            "worktree": measure_worktree(tmp),
        }  # fmt: skip
    (ROOT / "benchmarks/results/measure.json").write_text(json.dumps(results, indent=1) + "\n")
    results["race"].pop("plotted_race")
    print(json.dumps(results, indent=1))
