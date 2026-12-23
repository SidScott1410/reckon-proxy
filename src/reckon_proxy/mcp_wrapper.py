"""The stdio MCP proxy: `Guard` decides, `run` moves the bytes and owns the child process.

Everything is forwarded byte for byte except a refused call, which never reaches the server, and a
looping failure, which gets a warning added on its way back.
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from . import __version__
from .policy import Policy
from .receipt import KEY_ENV, canonical

# JSON-RPC leaves -32000 to -32099 to implementations
SERVER_GONE, BUDGET, POLICY, LOOP = -32000, -32050, -32051, -32052

EOF_GRACE_S = 5.0  # for the server to finish once the client hangs up
TERM_GRACE_S = 1.5  # between SIGTERM and SIGKILL; MCP clients give a server about 2 s before killing it

# Parts of an error that change on every run without making it a different error
_VOLATILE = re.compile(
    r"0x[0-9a-fA-F]+"
    r"|\b[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\b"
    r"|\b\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d(?:[.,]\d+)?)?(?:Z|[+-]\d\d:?\d\d)?"
    r"|\b\d+(?:\.\d+)?\s?(?:ms|s|secs?|seconds?)\b"
    r"|\bchunk[ _]id\W+\w+|\bwall_time_seconds\W+[\d.e-]+",  # Codex CLI puts these on every result
    re.IGNORECASE,
)


def log(message: str) -> None:
    print(f"[reckon-proxy] {message}", file=sys.stderr, flush=True)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def error_digest_of(payload: Any) -> str:
    if isinstance(payload, dict):
        payload = {k: v for k, v in payload.items() if k != "_meta"}
    return hashlib.sha256(_VOLATILE.sub("~", canonical(payload)).encode()).hexdigest()


def loop_warning(tool: str, failures: int) -> str:
    return (
        f"[reckon-proxy] Loop detected: this exact call to '{tool}' has now failed {failures} times "
        "in a row with the same error. Sending it again unchanged is unlikely to help. Re-read the error, then "
        "change the arguments, fix the cause, or try another approach."
    )


def _encode(message: dict[str, Any]) -> bytes:
    return json.dumps(message, separators=(",", ":")).encode() + b"\n"


def _error(request_id: Any, code: int, message: str, **data: Any) -> bytes:
    error: dict[str, Any] = {"code": code, "message": message}
    if data:
        error["data"] = data
    return _encode({"jsonrpc": "2.0", "id": request_id, "error": error})


@dataclass
class Config:
    budget_usd: Decimal | None = None
    costs: Mapping[str, Decimal] = field(default_factory=dict)
    default_cost: Decimal = Decimal("0.01")
    max_repeats: int = 3  # 0 turns loop detection off
    on_loop: str = "warn"  # or "block"
    loop_cooldown_s: float = 60.0
    policy: Policy = field(default_factory=Policy)


@dataclass
class _Tool:
    calls: int = 0
    failed: int = 0
    blocked: int = 0
    cost: Decimal = Decimal(0)
    latency_total: float = 0.0
    latency_max: float = 0.0


@dataclass
class _Streak:
    tool: str
    args_digest: str
    error_digest: str = ""
    failures: int = 0  # identical failures in a row
    blocked: int = 0
    last: float = 0.0


@dataclass
class _Pending:
    tool: str
    key: tuple[str, str]
    cost: Decimal
    started: float


class Guard:
    """All the accounting and every decision. No I/O, so it can be tested without a process."""

    def __init__(self, config: Config, clock: Callable[[], float] = time.monotonic) -> None:
        self.config = config
        self._clock = clock
        self._lock = threading.Lock()  # the two directions run on separate threads
        self._pending: dict[Any, _Pending] = {}
        self._tools: dict[str, _Tool] = {}
        self._active: dict[tuple[str, str], _Streak] = {}
        self._loops: list[_Streak] = []  # streaks that reached max_repeats, for the receipt
        self._blocked = {"budget": 0, "policy": 0, "loop": 0}
        self._spent = Decimal(0)
        self._repeat_cost = Decimal(0)
        self._started = clock()
        self._started_at = datetime.now(UTC)

    # client -> server

    def on_client(self, line: bytes) -> tuple[bytes | None, bytes | None]:
        """(bytes to forward to the server, bytes to answer the client with); either may be None."""
        try:
            msg = json.loads(line)
        except (ValueError, RecursionError):
            return None, _error(None, -32700, "reckon-proxy: could not parse this message as JSON")
        if not isinstance(msg, dict):
            # A batch could carry a tool call past the gate, and MCP dropped batching in 2025-06-18.
            return None, _error(None, -32600, "reckon-proxy: JSON-RPC batches are not supported")
        method = msg.get("method")
        if method not in ("tools/call", "resources/read"):
            return line, None

        request_id, params = msg.get("id"), msg.get("params")
        if not isinstance(request_id, (str, int, float, type(None))):
            return None, _error(None, -32600, "reckon-proxy: invalid request id")
        if not isinstance(params, dict):
            return None, self._reply(request_id, -32602, "params must be an object")
        try:
            return self._decide(line, method, request_id, params)
        except RecursionError:
            return None, self._reply(request_id, -32602, "params are nested too deeply")

    def _decide(
        self, line: bytes, method: str, request_id: Any, params: dict[str, Any]
    ) -> tuple[bytes | None, bytes | None]:
        with self._lock:
            if method == "resources/read":
                if why := self.config.policy.check_paths({"uri": params.get("uri")}):
                    self._blocked["policy"] += 1
                    log(f"blocked resources/read: {why}")
                    return None, self._reply(request_id, POLICY, f"blocked, {why}", reason="policy")
                return line, None
            return self._on_call(line, request_id, params)

    @staticmethod
    def _reply(request_id: Any, code: int, message: str, **data: Any) -> bytes | None:
        """An error for this request, or None for a notification, which must not be answered."""
        return None if request_id is None else _error(request_id, code, f"reckon-proxy: {message}", **data)

    def _on_call(self, line: bytes, request_id: Any, params: dict[str, Any]) -> tuple[bytes | None, bytes | None]:
        name, args = params.get("name"), params.get("arguments")
        if not isinstance(name, str):
            return None, self._reply(request_id, -32602, "tools/call needs a tool name")
        now = self._clock()
        key = (name, digest(args or {}))
        cost = self.config.costs.get(name, self.config.default_cost)

        def refuse(reason: str, code: int, message: str, **data: Any) -> tuple[None, bytes | None]:
            self._blocked[reason] += 1
            self._tools.setdefault(name, _Tool()).blocked += 1
            log(f"blocked {name}: {message}")
            return None, self._reply(request_id, code, message, reason=reason, tool=name, **data)

        if why := self.config.policy.check(name, args):
            return refuse("policy", POLICY, f"blocked, {why}")

        streak = self._active.get(key)
        if self.config.on_loop == "block" and streak and self._looping(streak):
            wait = streak.last + self.config.loop_cooldown_s - now
            if wait > 0:
                streak.blocked += 1
                return refuse(
                    "loop",
                    LOOP,
                    f"blocked, this exact call to '{name}' failed {streak.failures} times in a row with the same "
                    f"error. Change the arguments or the approach. It can be retried unchanged in {wait:.0f} s.",
                    failures=streak.failures,
                    retry_after_s=round(wait, 1),
                )
            streak.last = now  # let one attempt through, in case the cause was fixed elsewhere

        budget = self.config.budget_usd
        if budget is not None and cost > 0 and self._spent + cost > budget:
            return refuse(
                "budget",
                BUDGET,
                f"blocked, '{name}' costs ${cost} and ${self._spent} of this MCP server's ${budget} tool budget is "
                "already spent. The user set this limit on tool calls. It is separate from any model or session "
                "budget. Stop and report what is done and what is left.",
                budget_usd=float(budget),
                spent_usd=float(self._spent),
                call_cost_usd=float(cost),
            )

        # Charged on the way out, not on the way back, so parallel calls can't overshoot the cap together.
        self._spent += cost
        tool = self._tools.setdefault(name, _Tool())
        tool.calls += 1
        tool.cost += cost
        if request_id is not None:
            self._pending[request_id] = _Pending(name, key, cost, now)
        return line, None

    # server -> client

    def on_server(self, line: bytes) -> bytes:
        try:
            return self._on_reply(line)
        except RecursionError:  # an error nested too deeply to compare
            return line

    def _on_reply(self, line: bytes) -> bytes:
        try:
            msg = json.loads(line)
        except (ValueError, RecursionError):
            return line
        # The server numbers its own requests, so an id only means ours when there is no method.
        if not isinstance(msg, dict) or "method" in msg or not isinstance(msg.get("id"), (str, int, float)):
            return line
        with self._lock:
            call = self._pending.pop(msg["id"], None)
            if call is None:
                return line
            now = self._clock()
            tool = self._tools[call.tool]
            tool.latency_total += now - call.started
            tool.latency_max = max(tool.latency_max, now - call.started)

            result, error = msg.get("result"), msg.get("error")
            tool_failed = isinstance(result, dict) and result.get("isError") is True
            if error is None and not tool_failed:
                self._active.pop(call.key, None)
                return line
            tool.failed += 1
            streak = self._on_failure(call, error_digest_of(result if tool_failed else error), now)
            if not self._looping(streak):
                return line

        warning = loop_warning(call.tool, streak.failures)
        log(f"loop: {call.tool} failed {streak.failures} times with the same error")
        if tool_failed:
            content = result.get("content")
            result["content"] = [*(content if isinstance(content, list) else []), {"type": "text", "text": warning}]
        elif isinstance(error, dict):
            error["message"] = f"{error.get('message', '')}\n{warning}".lstrip()
        return _encode(msg)

    def _looping(self, streak: _Streak) -> bool:
        return 0 < self.config.max_repeats <= streak.failures

    def _on_failure(self, call: _Pending, error_digest: str, now: float) -> _Streak:
        streak = self._active.get(call.key)
        if streak is None or streak.error_digest != error_digest:
            streak = self._active[call.key] = _Streak(call.tool, call.key[1], error_digest)
        streak.failures += 1
        streak.last = now
        if streak.failures > 1:
            self._repeat_cost += call.cost
        if streak.failures == self.config.max_repeats:
            self._loops.append(streak)
        return streak

    def abandon(self) -> list[bytes]:
        """Errors for every call the server will now never answer, so the client isn't left waiting."""
        with self._lock:
            ids = list(self._pending)
            self._pending.clear()
        return [_error(i, SERVER_GONE, "reckon-proxy: the MCP server exited before answering") for i in ids]

    def receipt(self, server: str, exit_reason: str) -> dict[str, Any]:
        """Totals only. Arguments and results never appear; a looping call is identified by a digest."""
        cfg = self.config
        with self._lock:
            calls = sum(t.calls for t in self._tools.values())
            failed = sum(t.failed for t in self._tools.values())
            tools = {
                name: {
                    "calls": t.calls,
                    "failed": t.failed,
                    "blocked": t.blocked,
                    "cost_usd": float(t.cost),
                    "price_usd": float(cfg.costs.get(name, cfg.default_cost)),
                    "price_source": "configured" if name in cfg.costs else "default",
                    "latency_ms_total": round(t.latency_total * 1000, 1),
                    "latency_ms_max": round(t.latency_max * 1000, 1),
                }
                for name, t in sorted(self._tools.items())
            }
            return {
                "schema": "reckon-proxy/receipt/v1",
                "proxy_version": __version__,
                "server": server,
                "started_at": self._started_at.isoformat(timespec="seconds"),
                "duration_s": round(self._clock() - self._started, 3),
                "exit_reason": exit_reason,
                "budget_usd": None if cfg.budget_usd is None else float(cfg.budget_usd),
                "spent_usd": float(self._spent),
                "repeat_failure_usd": float(self._repeat_cost),
                "calls": {"forwarded": calls, "failed": failed, "blocked": dict(self._blocked)},
                "tools": tools,
                "loops": [
                    {
                        "tool": s.tool,
                        "args_sha256": s.args_digest[:16],
                        "identical_failures": s.failures,
                        "blocked": s.blocked,
                    }
                    for s in self._loops
                ],
            }


def _lines(fd: int) -> Iterator[bytes]:
    # os.read, not a buffered reader: a daemon thread blocked in one can crash interpreter shutdown.
    parts: list[bytes] = []
    while chunk := os.read(fd, 65536):
        *complete, rest = chunk.split(b"\n")
        for piece in complete:
            yield b"".join([*parts, piece, b"\n"])
            parts = []
        if rest:
            parts.append(rest)
    if parts:
        yield b"".join([*parts, b"\n"])


def _signal_group(pgid: int, sig: int) -> bool:
    """False once nothing is left to signal. macOS says EPERM when only zombies remain."""
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _stop_group(pgid: int) -> None:
    """End the server and anything it started (npx starts node, uvx starts python)."""
    for sig, grace in ((signal.SIGTERM, TERM_GRACE_S), (signal.SIGKILL, 1.0)):
        if not _signal_group(pgid, sig):
            return
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            time.sleep(0.02)
            if not _signal_group(pgid, 0):
                return


def run(command: Sequence[str], guard: Guard) -> tuple[int, str]:
    """Proxy this process's stdin and stdout to `command` until one side ends. Returns (exit code, reason)."""
    events: queue.SimpleQueue[str | int] = queue.SimpleQueue()  # its put() is safe inside a signal handler
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda signum, _frame: events.put(signum))

    env = {k: v for k, v in os.environ.items() if k != KEY_ENV}  # the server must not be able to sign receipts
    child = subprocess.Popen(
        list(command), stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, start_new_session=True
    )
    assert child.stdin and child.stdout
    write_lock = threading.Lock()

    def to_client(data: bytes) -> None:
        with write_lock:
            view = memoryview(data)
            while view:
                view = view[os.write(1, view) :]

    def pump_in() -> None:
        try:
            for line in _lines(0):
                if not line.strip():
                    continue
                forward, reply = guard.on_client(line)
                if forward:
                    child.stdin.write(forward)
                    child.stdin.flush()
                if reply:
                    to_client(reply)
        except OSError:
            pass  # one side hung up; the finally block and the other threads report it
        finally:
            try:
                child.stdin.close()
            except OSError:
                pass
            events.put("client_closed")

    def pump_out() -> None:
        try:
            for line in _lines(child.stdout.fileno()):
                to_client(guard.on_server(line))
            for reply in guard.abandon():
                to_client(reply)
        except OSError:
            events.put("client_closed")
        else:
            events.put("server_exited")

    def reap() -> None:
        child.wait()
        events.put("server_exited")

    out = threading.Thread(target=pump_out, daemon=True)
    reaper = threading.Thread(target=reap, daemon=True)
    for thread in (threading.Thread(target=pump_in, daemon=True), out, reaper):
        thread.start()

    reason = events.get()
    exited = reason == "server_exited"
    if reason == "client_closed":
        try:
            following = events.get(timeout=EOF_GRACE_S)
        except queue.Empty:
            following = None
        exited = following == "server_exited"
        if isinstance(following, int):
            reason = following
    if not isinstance(reason, int):
        out.join(0.5)  # let the last replies through before stopping whatever is left
    if exited:
        reaper.join(TERM_GRACE_S)
    _stop_group(child.pid)
    reaper.join(1.0)
    out.join(1.0)

    if isinstance(reason, int):
        return 128 + reason, signal.Signals(reason).name
    code = child.returncode or 0 if exited else 0  # a server we had to stop didn't fail
    return (128 - code if code < 0 else code), reason
