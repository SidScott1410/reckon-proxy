"""A tiny stdio MCP server for the tests. It remembers which tool calls actually reached it."""

import json
import os
import signal
import subprocess
import sys
import time

if "--ignore-sigterm" in sys.argv:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)

TOOLS = ["echo", "fail", "rpc_fail", "read_file", "seen", "spawn", "exit", "write_file", "move_file"]
seen: list[str] = []


def text(value: str, **extra) -> dict:
    return {"result": {"content": [{"type": "text", "text": value}], **extra}}


def call(name: str, args: dict) -> dict:
    if name == "seen":
        return text(json.dumps(seen))
    seen.append(name)
    if name == "fail":
        # the duration changes on every call, as it does in real test output
        return text(f"AssertionError: {args.get('why', 'boom')} in 0.{len(seen)}s", isError=True)
    if name == "write_file":
        time.sleep(0.2)  # long enough for a careless proxy to look at the old file
        with open(args["path"], "w") as f:
            f.write(args["content"])
    if name == "rpc_fail":
        return {"error": {"code": -32603, "message": "backend down"}}
    if name == "spawn":
        code = "import signal, time; signal.signal(15, signal.SIG_IGN); print(1, flush=True); time.sleep(60)"
        child = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)
        child.stdout.readline()  # it is ignoring SIGTERM by now
        return text(json.dumps([os.getpid(), child.pid]))
    if name == "exit":
        os._exit(7)
    return text(json.dumps(args))


for line in sys.stdin:
    msg = json.loads(line)
    method, params = msg.get("method"), msg.get("params", {})
    if "id" not in msg:
        continue
    if method == "initialize":
        body = {"result": {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                           "serverInfo": {"name": "mock", "version": "1"}}}
    elif method == "tools/list":
        body = {"result": {"tools": [{"name": n, "inputSchema": {"type": "object"}} for n in TOOLS]}}
    elif method == "resources/list":
        body = {"result": {"resources": [{"uri": "mock://one", "name": "one"}]}}
    elif method == "tools/call":
        body = call(params["name"], params.get("arguments", {}))
    elif method == "env":
        body = {"result": {"signing_key_visible": "RECKON_PROXY_SIGNING_KEY" in os.environ}}
    else:
        body = {"result": {}}
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], **body}), flush=True)

if "--linger" in sys.argv:  # a server that ignores the client hanging up
    signal.pause()
