"""82,500 malformed inputs in five parts. Nothing may crash, and no budget hold may be left behind.

    python benchmarks/fuzz.py             # about a minute; writes benchmarks/results/fuzz.json

requests   bodies through the loop finder, the cost estimate, the router and the secret guard
replies    provider replies and stream events through the meter and the shared ledger
stdio      JSON-RPC messages through `wrap` with every check on
http       requests to a real gateway process that routes, whose provider answers with malformed replies
remote     messages to a real `wrap-http` process, whose MCP server answers with malformed replies
"""

import collections
import copy
import http.client
import json
import multiprocessing
import random
import re
import subprocess
import sys
import tempfile
import threading
import traceback
from decimal import Decimal as D
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

from mock_upstream import CLAUDE_USAGE, GEMINI_USAGE, GPT_USAGE, RESPONSES_USAGE  # noqa: E402
from test_gateway import claude_turns, codex_turns, command, gpt_turns  # noqa: E402
from test_gemini import talk  # noqa: E402

from reckon_proxy import __version__  # noqa: E402
from reckon_proxy import gateway as gw  # noqa: E402
from reckon_proxy.ledger import StateDB  # noqa: E402
from reckon_proxy.mcp_wrapper import Config, Guard  # noqa: E402
from reckon_proxy.policy import CodePolicy, Policy  # noqa: E402
from reckon_proxy.router import Router, assess  # noqa: E402
from reckon_proxy.secrets import SecretGuard  # noqa: E402

# Each HTTP case opens a connection to the provider, and 20,000 in a row would use up macOS's 16,384 local ports.
CASES, HTTP_CASES, REMOTE_CASES, SEED = 25_000, 5_000, 2_500, 7
TOKEN = "gh" + "p_" + "a1B2" * 9  # not a real one
JUNK = [None, True, 0, -3, 1.5, "", "x", [], {}, [1], ["a"], {"a": 1}, [None], {"type": "x"}, [{"type": []}],
        float("nan"), 10**400, "\ud800", TOKEN]  # fmt: skip
CODE = ["../x", "file:///x", "eval(x)", "import os\nos.system('x')", "@@ -1 +1 @@\n+eval(x)", "+++ b/x\n@@\n", "'''",
        "*** Begin Patch\n*** Update File: a.py\n@@\n+x", "\\", "f'{", "yaml.load(", "getattr(a,b)(c)", "x.format()",
        "'SELECT a FROM '+b", "(lambda:0)()", "class A(eval):0", "@exec\ndef f():0"]  # fmt: skip
KEYS = ["path", "content", "new_string", "old_string", "patch", "diff", "edits", "uri", "x", "code", "", "é", TOKEN]
REPLIES = {
    gw.RESPONSES: {"type": "response.completed", "delta": "x", "item": {"type": "web_search_call"},
                   "response": {"model": "gpt-6.2-sol", "output": [{"type": "web_search_call"}],
                                "tool_usage": {"web_search": {"num_requests": 1}}, "usage": RESPONSES_USAGE}},
    gw.OPENAI: {"model": "gpt-4.1", "choices": [{"delta": {"content": "x"}}], "usage": GPT_USAGE},
    gw.ANTHROPIC: {"type": "message_start", "delta": {"text": "x"}, "usage": {"output_tokens": 3},
                   "message": {"model": "claude-opus-5-6", "usage": {**CLAUDE_USAGE, "output_tokens": 4}}},
    gw.GOOGLE: {"candidates": [{"content": {"parts": [{"text": "x"}]}, "finishReason": "STOP", "groundingMetadata": {
                    "webSearchQueries": ["a"], "groundingChunks": [{"maps": {}}]}}],
                "usageMetadata": {**GEMINI_USAGE, "promptTokensDetails": [{"modality": "AUDIO", "tokenCount": 5}]}},
}  # fmt: skip
MODELS = {gw.ANTHROPIC: "claude-opus-5-6", gw.OPENAI: "gpt-4.1", gw.RESPONSES: "gpt-6.2-sol",
          gw.GOOGLE: "gemini-3-flash-preview"}  # fmt: skip
PATHS = {"/v1/messages": gw.ANTHROPIC, "/v1/chat/completions": gw.OPENAI, "/v1/responses": gw.RESPONSES,
         "/v1beta/models/gemini-4-carbon:generateContent": gw.GOOGLE,
         "/v1beta/models/gemini-4-carbon:streamGenerateContent": gw.GOOGLE}  # fmt: skip


def places(value, path=()):
    yield path
    items = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ()
    for key, inner in items:
        yield from places(inner, (*path, key))


def mutate(rng, value):
    value = copy.deepcopy(value)
    for _ in range(rng.randint(1, 3)):
        *parents, last = rng.choice(list(places(value))[1:])
        target = value
        for key in parents:
            target = target[key]
        target[last] = copy.deepcopy(rng.choice(JUNK))
    return value


class Crashes(collections.Counter):
    def run(self, action):
        try:
            action()
        except Exception as exc:
            where = traceback.extract_tb(exc.__traceback__)[-1]
            self[f"{type(exc).__name__} at {Path(where.filename).name}:{where.lineno}: {str(exc)[:80]}"] += 1


def bodies():
    return {
        gw.ANTHROPIC: {"messages": claude_turns(4), "tools": [{"type": "a"}]},
        gw.OPENAI: {"messages": gpt_turns(4), "tools": []},
        gw.RESPONSES: {"input": codex_turns([command(i) for i in range(4)]), "tools": [{"type": "web_search"}]},
        gw.GOOGLE: {"contents": talk(4, ids=False), "generationConfig": {"maxOutputTokens": 9}},
    }


def fuzz_requests(_tmp):
    rng, crashes, seeds, guard = random.Random(SEED), Crashes(), bodies(), SecretGuard(redact=True)
    router = Router(gw.PriceBook())
    for _ in range(CASES):
        api = rng.choice(list(seeds))
        body = mutate(rng, seeds[api])

        def case(api=api, body=body):
            clean, _found = guard.clean(body)
            gw.add_warnings(gw.find_loops(api, clean, 3))
            gw.estimate_prompt_tokens(clean)
            gw.max_output_tokens(clean)
            history = gw.read_history(api, clean)
            router.choose(MODELS[api], assess(history.said, history.turns, history.failures), "c", True)
            json.dumps(clean)

        crashes.run(case)
    return {"crashes": crashes}


def fuzz_replies(tmp):
    """Every tenth stream is cut off, and settled from what had arrived."""
    rng, crashes = random.Random(SEED + 1), Crashes()
    state = StateDB(tmp / "replies.db", "gateway", D(10**6))
    ledger = gw.Ledger(gw.Config(state=state))
    for _ in range(CASES):
        api = rng.choice(list(REPLIES))
        model, reply = MODELS[api], mutate(rng, REPLIES[api])

        def case(api=api, model=model, reply=reply):
            ticket = ledger.open(model, ledger.config.book.get(model), 1000)
            meter, held = gw.Meter(api, ledger.config.book, model, rng.choice(JUNK)), ledger.held(ticket)
            try:
                meter.event(reply)
                ledger.update(ticket, meter.charges() or meter.with_guess(held), meter.final)
                if rng.random() > 0.1:
                    meter.message(reply)
            finally:
                ledger.settle(ticket, meter.charges() or meter.with_guess(held), estimated=not meter.final)

        crashes.run(case)
    return {"crashes": crashes, "holds_left": holds(tmp / "replies.db")}


def fuzz_stdio(tmp):
    rng, crashes, leaks = random.Random(SEED + 2), Crashes(), []
    state = StateDB(tmp / "stdio.db", "wrap", D(2))
    guards = [
        Guard(Config(policy=Policy(allow_paths=["src/**"], code=CodePolicy(["zz"])), secrets=SecretGuard(r), state=s))
        for r in (False, True) for s in (None, state)
    ]  # fmt: skip

    def value(depth=0):
        roll = rng.random()
        if depth < 3 and roll < 0.25:
            return {rng.choice(KEYS): value(depth + 1) for _ in range(rng.randint(0, 4))}
        if depth < 3 and roll < 0.35:
            return [value(depth + 1) for _ in range(rng.randint(0, 3))]
        return "\n".join(rng.choice(CODE) for _ in range(3)) if roll < 0.45 else rng.choice(JUNK + CODE)

    for n in range(CASES):
        params = {"name": rng.choice(["t", "\ud800", TOKEN, 3, None]), "arguments": value()}
        message = {
            "jsonrpc": "2.0", "id": rng.choice([1, "a", None, 1.5, [], {}]), "params": rng.choice([params, value()]),
            "method": rng.choice(["tools/call", "tools/call", "resources/read", "x", None, 3]),
        }  # fmt: skip
        if rng.random() < 0.1:
            message.pop(rng.choice(list(message)))
        line = json.dumps(message).encode() + b"\n"
        if rng.random() < 0.05:
            line = line[: rng.randrange(len(line))] + b"\n"

        def case(line=line, guard=guards[n % 4]):
            for out in guard.on_client(line):
                if out:
                    json.loads(out)
                    if TOKEN.encode() in out:
                        leaks.append(out)

        crashes.run(case)
    return {"crashes": crashes, "tokens_let_through": len(leaks)}


def fuzz_http(tmp):
    """The gateway must answer every request, stay up, and end with nothing on hold."""
    lock, rng, broken = threading.Lock(), random.Random(SEED + 3), []

    class Provider(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            with lock:
                roll, reply = rng.random(), mutate(rng, REPLIES[PATHS.get(self.path.partition("?")[0], gw.GOOGLE)])
            data = json.dumps(reply).encode()
            stream = roll < 0.4
            if stream:
                data = b"data: " + data + b"\n\n" + b"data: " + data[: int(len(data) * roll)] + b"\n\n"
            self.send_response(200 if roll < 0.9 else 500)
            self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
            cut = roll > 0.35 and roll < 0.4  # promise more than is sent, then hang up
            self.send_header("Content-Length", str(len(data) + 50 * cut))
            self.end_headers()
            self.wfile.write(data)
            self.close_connection = cut

    provider = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    provider.handle_error = lambda *args: None
    threading.Thread(target=provider.serve_forever, daemon=True).start()
    url, db = f"http://127.0.0.1:{provider.server_address[1]}", tmp / "http.db"
    log = open(tmp / "gateway.log", "w+")
    proc = subprocess.Popen(
        [sys.executable, "-m", "reckon_proxy.cli", "gateway", "--port", "0", "--state-db", str(db), "--budget-usd",
         "1000000", "--redact-secrets", "--route-policy", "auto", "--anthropic-upstream", url, "--openai-upstream", url,
         "--google-upstream", url], stderr=log,
    )  # fmt: skip
    while not (found := re.search(r"listening on http://127\.0\.0\.1:(\d+)\n", (tmp / "gateway.log").read_text())):
        assert proc.poll() is None
    port, statuses = int(found[1]), collections.Counter()

    def send(worker):
        mine, seeds = random.Random(SEED + 10 + worker), bodies()
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        for _ in range(HTTP_CASES // 4):
            path = mine.choice(list(PATHS))
            api = PATHS[path]
            body = {"model": MODELS[api], **mutate(mine, seeds[api]), "stream": mine.choice([True, False, "x"])}
            data = json.dumps(mutate(mine, body) if mine.random() < 0.2 else body).encode()
            if mine.random() < 0.05:
                data = data[: mine.randrange(len(data))]
            try:
                conn.request("POST", path, data)
                response = conn.getresponse()
            except (OSError, http.client.HTTPException) as exc:  # no answer at all
                broken.append(repr(exc))
                conn.close()
                continue
            try:
                response.read()
                outcome = str(response.status)
            except (OSError, http.client.HTTPException):  # passed on from a provider that hung up mid-reply
                conn.close()
                outcome = "cut off by the provider"
            with lock:
                statuses[outcome] += 1

    threads = [threading.Thread(target=send, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    alive = proc.poll() is None
    left = holds(db)
    proc.terminate()
    proc.wait(timeout=10)
    log.seek(0)
    tracebacks = log.read().count("Traceback")
    crashes = {"no answer": len(broken), "traceback": tracebacks, "gateway died": int(not alive)}
    return {"crashes": {k: n for k, n in crashes.items() if n}, "holds_left": left, "outcomes": dict(statuses)}


def fuzz_remote(tmp):
    """`wrap-http` must answer every message, stay up, and let no denied call or token through."""
    rng, let_through, no_answer, outcomes = random.Random(SEED + 4), [], 0, collections.Counter()

    class Server(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            message = json.loads(raw)
            params = message.get("params")
            denied = message.get("method") == "tools/call" and isinstance(params, dict) and params.get("name") == "drop"
            if denied or TOKEN.encode() in raw or TOKEN in str(self.headers):
                let_through.append(raw)
            roll, result = rng.random(), {"content": [], "isError": True}
            answer = {"jsonrpc": "2.0", "id": message.get("id"), "result": result}
            data = json.dumps(mutate(rng, answer) if roll < 0.6 else answer).encode()
            stream = rng.random() < 0.5
            if stream:
                data = b"id: 1\nevent: message\ndata: " + data + b"\n\n" + data[: int(len(data) * roll)]
            cut = roll > 0.95
            self.send_response(200 if roll < 0.9 else 500)
            self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
            self.send_header("Content-Length", str(len(data) + 50 * cut))
            self.end_headers()
            self.wfile.write(data)
            self.close_connection = cut

    server = ThreadingHTTPServer(("127.0.0.1", 0), Server)
    server.handle_error = lambda *args: None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log = open(tmp / "remote.log", "w+")
    proc = subprocess.Popen(
        [sys.executable, "-m", "reckon_proxy.cli", "wrap-http", "--port", "0", "--redact-secrets", "--deny-tools",
         "drop", "--state-db", str(tmp / "remote.db"), "--target-url", f"http://127.0.0.1:{server.server_address[1]}/mcp"],
        stderr=log,
    )  # fmt: skip
    while not (found := re.search(r"listening on http://127\.0\.0\.1:(\d+)/", (tmp / "remote.log").read_text())):
        assert proc.poll() is None
    conn = http.client.HTTPConnection("127.0.0.1", int(found[1]), timeout=20)
    for _ in range(REMOTE_CASES):
        name = rng.choice(["echo", "drop", TOKEN])
        message = {"jsonrpc": "2.0", "id": rng.choice([1, "a"]), "method": "tools/call",
                   "params": {"name": name, "arguments": {"a": rng.choice(JUNK)}}}  # fmt: skip
        data = json.dumps(mutate(rng, message) if rng.random() < 0.5 else message).encode()
        if rng.random() < 0.05:
            data = data[: rng.randrange(len(data))]
        headers = {"Mcp-Session-Id": "s"} if rng.random() < 0.5 else {}
        if rng.random() < 0.1:
            headers[rng.choice(["Mcp-Name", "Mcp-Method", "Mcp-Param-A"])] = rng.choice(["echo", TOKEN, "=?base64?x?="])
        try:
            conn.request("POST", "/mcp", data, headers)
            response = conn.getresponse()
        except (OSError, http.client.HTTPException):
            no_answer += 1
            conn.close()
            continue
        try:
            response.read()
            outcomes[str(response.status)] += 1
        except (OSError, http.client.HTTPException):
            conn.close()
            outcomes["cut off by the server"] += 1
    alive = proc.poll() is None
    proc.terminate()
    proc.wait(timeout=10)
    log.seek(0)
    crashes = {"no answer": no_answer, "traceback": log.read().count("Traceback"), "died": int(not alive)}
    return {"crashes": {k: n for k, n in crashes.items() if n}, "tokens_let_through": len(let_through),
            "outcomes": dict(outcomes)}  # fmt: skip


def holds(db):
    return StateDB(db, "status").balance().reserved != 0


PARTS = {"http": fuzz_http, "remote": fuzz_remote, "requests": fuzz_requests, "replies": fuzz_replies,
         "stdio": fuzz_stdio}  # fmt: skip
COUNTS = {"http": HTTP_CASES, "remote": REMOTE_CASES}


def run(part):
    with tempfile.TemporaryDirectory() as folder:
        return part, {"cases": COUNTS.get(part, CASES), **PARTS[part](Path(folder))}


if __name__ == "__main__":
    with multiprocessing.get_context("spawn").Pool(4) as pool:
        parts = dict(pool.map(run, PARTS, chunksize=1))
    results = {
        "version": __version__, "seed": SEED, "cases": sum(p["cases"] for p in parts.values()),
        "crashes": sum(sum(p["crashes"].values()) for p in parts.values()),
        "parts_with_holds_left": sum(p.get("holds_left", False) for p in parts.values()), "parts": parts,
    }  # fmt: skip
    (ROOT / "benchmarks/results/fuzz.json").write_text(json.dumps(results, indent=1) + "\n")
    print(json.dumps(results, indent=1))
