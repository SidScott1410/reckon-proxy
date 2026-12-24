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
import sqlite3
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
from .ledger import SharedOverBudget, StateDB
from .policy import Policy, _snake
from .receipt import KEY_ENV, canonical
from .secrets import SecretGuard
from .worktree import Cancelled, WorktreeCheck

# JSON-RPC leaves -32000 to -32099 to implementations
SERVER_GONE, BUDGET, POLICY, LOOP = -32000, -32050, -32051, -32052

EOF_GRACE_S = 5.0  # for the server to finish once the client hangs up
ANSWER_WAIT_S = 30.0  # for the server to finish one change before the next is tried out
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
    secrets: SecretGuard | None = None
    state: StateDB | None = None  # a budget shared with other processes, in place of budget_usd
    worktree: WorktreeCheck | None = None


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
    note: str = ""  # for the agent, added to the server's answer


class Guard:
    """All the accounting and every decision. No I/O, so it can be tested without a process."""

    def __init__(self, config: Config, clock: Callable[[], float] = time.monotonic) -> None:
        self.config = config
        self._clock = clock
        self._lock = threading.Lock()  # the two directions run on separate threads
        self._answered = threading.Condition(self._lock)
        self._hurry = False
        self._untested = 0
        self._listed: list[str] = []
        self._pending: dict[Any, _Pending] = {}
        self._tools: dict[str, _Tool] = {}
        self._active: dict[tuple[str, str], _Streak] = {}
        self._loops: list[_Streak] = []  # streaks that reached max_repeats, for the receipt
        self._blocked = {"budget": 0, "policy": 0, "loop": 0, "code": 0, "secret": 0, "verify": 0}
        self._redacted = 0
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
        if self.config.secrets:
            try:
                line, refusal, drop = self._guard_secrets(line, msg, self.config.secrets)
            except RecursionError:
                return None, self._reply(msg.get("id"), -32600, "nested too deeply to check for secrets")
            if drop:
                return None, refusal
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
        # Outside the lock, because semgrep can take a while and replies shouldn't have to wait for it.
        unsafe = self.config.policy.check_code(params.get("arguments")) if method == "tools/call" else None
        broken, untested = None, ""
        if method == "tools/call" and unsafe is None:
            try:
                broken, untested = self._try_out(params.get("name"), params.get("arguments"))
            except Cancelled:
                return None, None
            if self.config.secrets:  # the command's output can quote one, and this goes to the model
                (broken, untested), found = self.config.secrets.clean([broken, untested])
                if found:
                    with self._lock:
                        self._redacted += 1
        with self._lock:
            if method == "resources/read":
                if why := self.config.policy.check_paths({"uri": params.get("uri")}):
                    self._blocked["policy"] += 1
                    log(f"blocked resources/read: {why}")
                    self._record("policy_block", method)
                    return None, self._reply(request_id, POLICY, f"blocked, {why}", reason="policy")
                return line, None
            return self._on_call(line, request_id, params, unsafe, broken, untested)

    def _try_out(self, name: Any, args: Any) -> tuple[str | None, str]:
        """(why a change to a file is refused, why it couldn't be tested). Skips calls that are refused anyway."""
        worktree = self.config.worktree
        if worktree is None or not isinstance(name, str) or not worktree.applies(name):
            return None, ""
        with self._lock:
            streak = self._active.get((name, digest(args or {})))
            stopped = self.config.on_loop == "block" and streak and self._looping(streak)
            if stopped and streak.last + self.config.loop_cooldown_s > self._clock():
                return "the change was not tried out. Send it again.", ""  # only seen if the wait ends right now
        cost = self.config.costs.get(name, self.config.default_cost)
        if self.config.policy.check(name, args) or not self._affords(cost):
            return None, ""
        return worktree.check(name, args), worktree.untested

    def _affords(self, cost: Decimal) -> bool:
        """Spares the trial when the budget will refuse the call. If this can't tell, the charge will."""
        if self.config.state:
            try:
                return self.config.state.affords(cost)
            except sqlite3.Error:
                return True
        budget = self.config.budget_usd
        return budget is None or cost <= 0 or self._spent + cost <= budget

    def _list_coverage(self, tools: Any) -> None:
        """Say once which of the server's tools the worktree check covers, because the rest go through unseen."""
        if not self.config.worktree or not isinstance(tools, list):
            return
        named = [t for t in tools if isinstance(t, dict) and isinstance(t.get("name"), str)]
        covered = [t["name"] for t in named if self.config.worktree.applies(t["name"])]
        others = []
        for tool in named:
            hints = tool.get("annotations")
            reads = isinstance(hints, dict) and hints.get("readOnlyHint") is True
            if tool["name"] not in covered and not reads and _CHANGES.search(_snake(tool["name"])):
                others.append(tool["name"])
        if (names := covered + others) and names != self._listed:
            self._listed = names
            log(f"worktree check: {', '.join(covered) or 'covers NONE of these tools'}")
            if others:
                log(f"not tried out, though they may change files: {', '.join(others)}. Add with --worktree-tools")

    def is_change(self, line: bytes) -> tuple[bool, Any]:
        """Whether this message needs the worktree check, which can take minutes, and its id."""
        try:
            msg = json.loads(line)
            params = msg.get("params") if isinstance(msg, dict) else None
            if not isinstance(params, dict) or self.config.worktree is None:
                return False, None
            name = params.get("name")
            changes = msg.get("method") == "tools/call" and isinstance(name, str) and self.config.worktree.applies(name)
            return changes, msg.get("id")
        except (ValueError, RecursionError):
            return False, None

    def wait_for_answer(self, request_id: Any, timeout: float) -> None:
        with self._answered:
            self._answered.wait_for(lambda: self._hurry or request_id not in self._pending, timeout)

    def stop_waiting(self) -> None:
        with self._answered:
            self._hurry = True
            self._answered.notify_all()

    def _record(self, kind: str, name: str, **details: Any) -> None:
        """Tell the shared ledger. Only a charge has to succeed, so trouble here is reported and no more."""
        if self.config.state:
            try:
                self.config.state.record(kind, name, **details)
            except sqlite3.Error as exc:
                log(f"could not write to the state database: {exc}")

    def _guard_secrets(self, line: bytes, msg: dict[str, Any], guard: SecretGuard) -> tuple[bytes, bytes | None, bool]:
        """(the line to go on with, an answer for the client, whether to stop here)"""
        cleaned, found = guard.clean(msg)
        if not found:
            return line, None, False
        params = cleaned.get("params")  # the cleaned one, because names are logged
        name = params.get("name") if msg.get("method") == "tools/call" and isinstance(params, dict) else None
        name = name if isinstance(name, str) else str(cleaned.get("method") or "reply")
        kinds = ", ".join(found)
        # A reply to the server's own request has nobody to refuse it to, so it is always masked.
        if guard.redact or "method" not in msg:
            with self._lock:
                self._redacted += 1
            log(f"masked in {name}: {kinds}")
            self._record("secret_redacted", name, kinds=found)
            msg.clear()
            msg.update(cleaned)
            return _encode(msg), None, False
        with self._lock:
            self._blocked["secret"] += 1
            if msg.get("method") == "tools/call":
                self._tools.setdefault(name, _Tool()).blocked += 1
        log(f"blocked {name}: it contains a credential ({kinds})")
        self._record("secret_block", name, kinds=found)
        request_id = msg.get("id")
        why = f"blocked, the arguments contain a credential ({kinds}). Refer to it by name, such as an environment "
        why += "variable, instead of sending its value."
        if not isinstance(request_id, (str, int, float)):
            return line, None, True
        return line, self._reply(request_id, POLICY, why, reason="secret", tool=name), True

    @staticmethod
    def _reply(request_id: Any, code: int, message: str, **data: Any) -> bytes | None:
        """An error for this request, or None for a notification, which must not be answered."""
        return None if request_id is None else _error(request_id, code, f"reckon-proxy: {message}", **data)

    def _on_call(
        self,
        line: bytes,
        request_id: Any,
        params: dict[str, Any],
        unsafe: str | None,
        broken: str | None = None,
        untested: str = "",
    ) -> tuple[bytes | None, bytes | None]:
        name, args = params.get("name"), params.get("arguments")
        if not isinstance(name, str):
            return None, self._reply(request_id, -32602, "tools/call needs a tool name")
        now = self._clock()
        key = (name, digest(args or {}))
        cost = self.config.costs.get(name, self.config.default_cost)

        def refuse(reason: str, code: int, message: str, record: bool = True, **data: Any) -> tuple[None, bytes | None]:
            self._blocked[reason] += 1
            self._tools.setdefault(name, _Tool()).blocked += 1
            log(f"blocked {name}: {message.partition(' Output:')[0]}")
            if record:
                self._record(f"{reason}_block", name)
            return None, self._reply(request_id, code, message, reason=reason, tool=name, **data)

        if why := self.config.policy.check(name, args):
            return refuse("policy", POLICY, f"blocked, {why}")
        if unsafe:
            return refuse("code", POLICY, f"blocked, {unsafe}")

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

        if broken:
            # The same change refused for the same reason is a loop like any other.
            streak = self._on_failure(_Pending(name, key, Decimal(0), now), error_digest_of(broken), now)
            if self._looping(streak):
                broken += "\n" + loop_warning(name, streak.failures)
                self._record("loop_warning", name, identical_failures=streak.failures)
            return refuse("verify", POLICY, f"blocked, {broken}")

        # Decided and written down in one step, so nothing else can spend the same dollar in between.
        try:
            if self.config.state:
                self.config.state.charge(name, cost)
            elif self.config.budget_usd is not None and cost > 0 and self._spent + cost > self.config.budget_usd:
                raise SharedOverBudget(self._spent, self.config.budget_usd)
        except SharedOverBudget as over:
            if self.config.state:
                whose = f"of the ${over.budget.normalize():f} budget it shares with the user's other agents and models"
                scope = "The user set this limit."
            else:
                whose = f"of this MCP server's ${over.budget} tool budget"
                scope = "The user set this limit on tool calls. It is separate from any model or session budget."
            return refuse(
                "budget",
                BUDGET,
                f"blocked, '{name}' costs ${cost} and ${over.committed} {whose} is already spent. {scope} "
                "Stop and report what is done and what is left.",
                budget_usd=float(over.budget),
                spent_usd=float(over.committed),
                call_cost_usd=float(cost),
            )
        except sqlite3.Error as exc:
            why = f"blocked, because the shared budget can't be read or updated ({exc})"
            return refuse("budget", BUDGET, why, record=False)  # that would only wait for the same lock again

        # Charged on the way out, not on the way back, so parallel calls can't overshoot the cap together.
        self._spent += cost
        tool = self._tools.setdefault(name, _Tool())
        tool.calls += 1
        tool.cost += cost
        if request_id is not None:
            note = f"[reckon-proxy] This change was not tested, because {untested}." if untested else ""
            self._pending[request_id] = _Pending(name, key, cost, now, note)
        if untested:
            self._untested += 1
            self._record("untested_warning", name)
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
        if isinstance(msg.get("result"), dict):
            self._list_coverage(msg["result"].get("tools"))
        with self._lock:
            call = self._pending.pop(msg["id"], None)
            self._answered.notify_all()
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
                if call.note and isinstance(result, dict) and isinstance(result.get("content"), list):
                    result["content"].append({"type": "text", "text": call.note})
                    return _encode(msg)
                return line
            tool.failed += 1
            self._record("tool_failed", call.tool)
            streak = self._on_failure(call, error_digest_of(result if tool_failed else error), now)
            if not self._looping(streak):
                return line

        warning = loop_warning(call.tool, streak.failures)
        log(f"loop: {call.tool} failed {streak.failures} times with the same error")
        self._record("loop_warning", call.tool, identical_failures=streak.failures)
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
            self._answered.notify_all()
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
                "secrets_redacted": self._redacted,
                "changes_untested": self._untested,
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


_CHANGES = re.compile(r"write|edit|create|delete|remove|move|rename|patch|replace|insert|append|update|run|exec|shell")


class _Changes:
    """Changes to files, tried out one at a time so that everything else can go on meanwhile.

    The next one waits until the server has answered the last, because it has to be tried on top of it.
    """

    def __init__(self, guard: Guard, handle: Callable[[bytes], bool]) -> None:
        assert guard.config.worktree
        self._guard, self._handle, self._check = guard, handle, guard.config.worktree
        self._lock = threading.Lock()
        self._queue: queue.SimpleQueue[tuple[bytes, Any] | None] = queue.SimpleQueue()
        self._waiting: list[Any] = []
        self._current: tuple[Any] | None = None  # the one being tried out
        self._thread = threading.Thread(target=self._work, daemon=True)
        self._thread.start()

    def take(self, line: bytes) -> bool:
        """True if this message is dealt with here."""
        is_change, request_id = self._guard.is_change(line)
        if is_change:
            with self._lock:
                self._waiting.append(request_id)
            self._queue.put((line, request_id))
            return True
        if b"notifications/cancelled" not in line:
            return False
        try:
            msg = json.loads(line)
        except (ValueError, RecursionError):
            return False
        if not isinstance(msg, dict) or msg.get("method") != "notifications/cancelled":
            return False
        params = msg.get("params")
        cancelled = params.get("requestId") if isinstance(params, dict) else None
        with self._lock:
            if cancelled is not None and cancelled in self._waiting:
                self._waiting.remove(cancelled)
                return True
            if cancelled is not None and self._current == (cancelled,):
                self._check.stop.set()
                return True
        return False  # the server has it by now

    def _work(self) -> None:
        while item := self._queue.get():
            line, request_id = item
            with self._lock:
                if request_id not in self._waiting:
                    continue  # cancelled
                self._waiting.remove(request_id)
                self._current = (request_id,)
                self._check.stop = threading.Event()
            try:
                forwarded = self._handle(line)
            except (OSError, ValueError):
                return  # one side hung up
            finally:
                with self._lock:
                    self._current = None
            if forwarded and request_id is not None:
                self._guard.wait_for_answer(request_id, ANSWER_WAIT_S)

    def close(self) -> None:
        """Give up on everything that hasn't been sent: the client is gone. Waits for the copy to be removed."""
        with self._lock:
            self._waiting.clear()
            self._check.close()
        self._guard.stop_waiting()
        self._queue.put(None)
        self._thread.join(3.0)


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
    write_lock, server_lock = threading.Lock(), threading.Lock()

    def to_client(data: bytes) -> None:
        with write_lock:
            view = memoryview(data)
            while view:
                view = view[os.write(1, view) :]

    def handle(line: bytes) -> bool:
        forward, reply = guard.on_client(line)
        if forward:
            with server_lock:
                child.stdin.write(forward)
                child.stdin.flush()
        if reply:
            to_client(reply)
        return forward is not None

    changes = _Changes(guard, handle) if guard.config.worktree else None

    def pump_in() -> None:
        try:
            for line in _lines(0):
                if line.strip() and not (changes and changes.take(line)):
                    handle(line)
        except OSError:
            pass  # one side hung up; the finally block and the other threads report it
        finally:
            if changes:
                changes.close()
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
    if changes:
        changes.close()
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
