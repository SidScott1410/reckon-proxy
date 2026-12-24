"""The README's demo. The agent's calls are scripted. The proxies, replies, refusals and totals are real.

    python demo/replay.py                 # DEMO_PAUSE=0 to skip the pauses
    vhs demo/demo.tape                    # records assets/demo.gif

It talks to mocks on this machine, so it needs no key and costs nothing.
"""

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

from conftest import OPUS, Client, Gateway  # noqa: E402
from mock_upstream import Upstream  # noqa: E402

PAUSE = float(os.environ.get("DEMO_PAUSE", "1"))
RESET, BOLD, QUIET, BLUE, GREEN, RED, AMBER = (f"\033[{c}m" for c in ("0", "1", "90", "94", "92", "91", "93"))
TOKEN = "gh" + "p_" + "a1B2" * 9  # not a real one


def say(text="", wait=0.0):
    print(text, flush=True)
    time.sleep(wait * PAUSE)


def title(text):
    if PAUSE:
        time.sleep(1.5 * PAUSE)
        print("\033[2J\033[H", end="")
    say(f"{BOLD}{text}{RESET}", 0.8)


def command(text):
    say(f"{GREEN}${RESET} {text}", 0.8)


def wrapped(text, color):
    for line in textwrap.wrap(text, 92):
        say(f"    {color}{line}{RESET}")


def tool(client, name, note="", **args):
    shown = ", ".join(f'{k}="{v[:22]}…"' if len(v) > 22 else f'{k}="{v}"' for k, v in args.items())
    say(f"  {BLUE}agent{RESET}  {name}({shown}){QUIET}{note}{RESET}", 0.5)
    reply = client.call(name, **args)
    if error := reply.get("error"):
        wrapped(f"✗ {error['code']}  {error['message'].removeprefix('reckon-proxy: ')}", RED)
    else:
        first, *added = [block["text"] for block in reply["result"]["content"]]
        say(f"    {QUIET}{first}{RESET}")
        for text in added:
            wrapped(text.strip(), AMBER)
    time.sleep(0.9 * PAUSE)


def model(gateway):
    say(f"  {BLUE}agent{RESET}  {OPUS}", 0.5)
    response, data = gateway.post(
        "/v1/messages", {"model": OPUS, "max_tokens": 100, "messages": [{"role": "user", "content": "hi"}]}
    )
    if response.status == 200:
        usage = json.loads(data)["usage"]
        tokens = sum(usage[k] for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
        say(f"    {QUIET}200, {tokens:,} tokens in, {usage['output_tokens']} out{RESET}")
    else:
        wrapped(f"✗ {response.status}  {json.loads(data)['error']['message'].removeprefix('reckon-proxy: ')}", RED)
    time.sleep(0.9 * PAUSE)


if __name__ == "__main__":
    server = [sys.executable, str(ROOT / "demo/server.py")]
    upstream = Upstream()
    with tempfile.TemporaryDirectory() as folder:
        db = ("--state-db", f"{folder}/budget.db")
        title("1. A credential never leaves, and a loop gets stopped")
        command("reckon-proxy wrap --block-secrets --on-loop block --state-db budget.db --budget-usd 0.10 \\")
        say("    --cost render=0.05 --default-cost 0 -- my-mcp-server", 0.5)
        costs = ("--budget-usd", "0.10", "--cost", "render=0.05", "--default-cost", "0")
        client = Client("--block-secrets", "--on-loop", "block", *db, *costs, command=server)
        tool(client, "post_message", text=f"deploy with {TOKEN}")
        for n in range(4):
            tool(client, "run_tests", note=f"   #{n + 1}", path="tests/")

        title("2. One budget for tools and models")
        command("reckon-proxy gateway --state-db budget.db")
        gateway = Gateway(upstream, Path(folder) / "receipt.json", *db)
        model(gateway)
        tool(client, "render", scene="intro")
        tool(client, "render", scene="outro")

        title("3. The whole picture")
        command("reckon-proxy status --state-db budget.db")
        status = [sys.executable, "-m", "reckon_proxy.cli", "status", *db]
        say(subprocess.run(status, capture_output=True, text=True, check=True).stdout.rstrip(), 4)
        client.close()
        gateway.stop()
    upstream.close()
