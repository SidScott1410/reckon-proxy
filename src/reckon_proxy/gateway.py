"""A local HTTP gateway for the Anthropic Messages, OpenAI Chat Completions, OpenAI Responses and Gemini APIs.

It holds no credentials: the client's own headers go through to the provider and are never logged or stored.
Requests and replies pass through unchanged, apart from two edits to requests (a loop warning, and asking OpenAI
to report Chat Completions streaming usage) and the usage chunk that the second one adds, which is taken out again.
"""

from __future__ import annotations

import http.client
import itertools
import json
import queue
import re
import signal
import socketserver
import sqlite3
import ssl
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal
from http.server import BaseHTTPRequestHandler
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from . import __version__
from .ledger import SharedOverBudget, StateDB
from .mcp_wrapper import digest, error_digest_of, log, loop_warning
from .pricing import (
    PRICES_AS_OF,
    Charge,
    Price,
    PriceBook,
    Usage,
    anthropic_charges,
    cost,
    google_charges,
    key,
    openai_charges,
    responses_charges,
)
from .router import Router, assess
from .secrets import SecretGuard

ANTHROPIC, OPENAI, RESPONSES, GOOGLE = "anthropic", "openai", "openai-responses", "google"
METERED = {
    "/v1/messages": ANTHROPIC,
    "/v1/chat/completions": OPENAI,
    "/v1/responses": RESPONSES,
    "/v1/responses/compact": RESPONSES,
}
FREE_POSTS = {"/v1/messages/count_tokens": ANTHROPIC}
# Gemini has the model in the path. Its other methods, such as batches and stored caches, are billed in other ways.
_GEMINI = re.compile(
    r"(/v1(?:beta|alpha)?/models/)([A-Za-z0-9][\w.-]*)(:generateContent|:streamGenerateContent|:countTokens)", re.ASCII
)
_GEMINI_QUERY = frozenset(("key", "alt", "$alt", "prettyPrint", "$prettyPrint", "quotaUser"))

UPSTREAM_TIMEOUT_S = 600.0  # between bytes, and the official SDKs' own default
HOP_BY_HOP = frozenset(
    "connection keep-alive proxy-authenticate proxy-authorization proxy-connection te trailer transfer-encoding "
    "upgrade host content-length accept-encoding expect".split()
)
# Google would take the first as another method, and leave the token counts out of the reply for the second.
_NEVER_SENT = frozenset(("x-http-method-override", "x-goog-fieldmask"))
_CREDENTIALS = frozenset(("authorization", "x-api-key", "api-key", "x-goog-api-key", "cookie"))
_CHARS_PER_TOKEN = 4  # only for estimates; what is charged comes from the provider's own counts
_IMAGE_TOKENS = 1600
_SHARE_EVERY_S = 0.5  # how often a running stream's cost so far goes to the shared ledger
LOOPBACK = ("127.0.0.1", "localhost", "::1")


@dataclass
class Config:
    book: PriceBook = field(default_factory=PriceBook)
    budget_usd: Decimal | None = None
    max_repeats: int = 3  # 0 turns loop detection off
    on_loop: str = "warn"  # or "block"
    anthropic_upstream: str = "https://api.anthropic.com"
    openai_upstream: str = "https://api.openai.com"
    google_upstream: str = "https://generativelanguage.googleapis.com"
    keys: dict[str, str] = field(default_factory=dict, repr=False)  # by provider, used in place of the client's
    secrets: SecretGuard | None = None
    reserve_output: bool = False  # hold the longest reply a request allows, not only its input
    state: StateDB | None = None  # a budget shared with other processes, in place of budget_usd
    router: Router | None = None


# Loops. The API is stateless, so every request carries the whole conversation and the loop can be read from it.


@dataclass
class _Turn:
    """A tool call, or the result of one."""

    index: int  # of the message or item it is in
    call_id: Any
    name: str = ""
    args: Any = None
    holder: dict[str, Any] | None = None  # for a result, the block, message or item that has it
    field: str = "content"  # and where in there
    failed: bool = False


@dataclass
class Failure:
    """A failed tool result that is at least the `max_repeats`th identical one in a row."""

    tool: str
    args_digest: str
    error_digest: str
    count: int
    latest: bool  # nobody, model or person, has said anything since
    holder: dict[str, Any]
    field: str


_LOOKS_FAILED = re.compile(
    r"\s*(?:\W{0,3}(?:error|fail(?:ed|ure)?|fatal|exception|traceback)\b"
    r"|[\w.]*(?:error|exception):"
    r"|(?:command |process )?exit(?:ed)?(?: with)?(?: code| status)?:? *-?[1-9]"
    r"|\{[^{}]{0,200}?\"exit_code\": ?-?[1-9]"
    r"|\{\s*\"(?:error|is_?error)\"\s*:\s*(?!null|false|\"\"))",
    re.IGNORECASE,
)
# What Codex CLI puts above a command's output, and above a script's in the code mode its newer models use
_CODEX_HEADER = re.compile(r"(?:Chunk ID: \w+\n|Script completed\n)?Wall time:? [\d.]+ seconds\n(?:Output:\n+)?")


_GEMINI_EXIT = re.compile(r"^Exit Code: -?[1-9]", re.MULTILINE)  # Gemini CLI puts it below a command's output


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _field(value: Any, name: str) -> Any:
    """Google takes every name in two spellings, `functionCall` and `function_call`."""
    if not isinstance(value, dict):
        return None
    return value[name] if name in value else value.get(re.sub(r"[A-Z]", lambda m: "_" + m[0].lower(), name))


def _text(content: Any) -> str:
    if isinstance(content, list):
        return "\n".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
    return content if isinstance(content, str) else ""


def _looks_failed(content: Any) -> bool:
    text = _text(content)
    return text.startswith("Script failed\n") or bool(_LOOKS_FAILED.match(_CODEX_HEADER.sub("", text, count=1)))


def _without_cache_marks(value: Any) -> Any:
    """Clients move `cache_control` to the newest block every turn, which doesn't make it a different error."""
    if isinstance(value, dict):
        return {k: _without_cache_marks(v) for k, v in value.items() if k != "cache_control"}
    return [_without_cache_marks(v) for v in value] if isinstance(value, list) else value


def _arguments(raw: Any) -> Any:
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except (ValueError, RecursionError):
            pass
    return raw


def _anthropic_turns(index: int, message: dict[str, Any]) -> Iterator[_Turn]:
    for block in _list(message.get("content")):
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_use":
            yield _Turn(index, block.get("id"), str(block.get("name")), block.get("input"))
        elif block.get("type") == "tool_result":
            yield _Turn(index, block.get("tool_use_id"), holder=block, failed=block.get("is_error") is True)


def _chat_turns(index: int, message: dict[str, Any]) -> Iterator[_Turn]:
    if message.get("role") == "tool":
        # There is no error flag, so a failure is a result that opens like one.
        yield _Turn(index, message.get("tool_call_id"), holder=message, failed=_looks_failed(message.get("content")))
    for call in _list(message.get("tool_calls")):
        if isinstance(call, dict):
            function = call.get("function")
            function = function if isinstance(function, dict) else {}
            yield _Turn(index, call.get("id"), str(function.get("name")), _arguments(function.get("arguments")))


# The Responses API: which field of each kind of call holds what was asked for
_RESPONSES_CALLS = {
    "function_call": "arguments", "custom_tool_call": "input", "shell_call": "action", "apply_patch_call": "operation",
}  # fmt: skip


def _responses_turns(index: int, item: dict[str, Any]) -> Iterator[_Turn]:
    kind, call_id, output = str(item.get("type")), item.get("call_id"), item.get("output")
    if kind in _RESPONSES_CALLS:
        yield _Turn(index, call_id, str(item.get("name") or kind), _arguments(item.get(_RESPONSES_CALLS[kind])))
        return
    if kind in ("function_call_output", "custom_tool_call_output"):
        failed = _looks_failed(output)
    elif kind == "apply_patch_call_output":
        failed = item.get("status") == "failed"
    elif kind == "shell_call_output" and isinstance(output, list):
        outcomes = [part.get("outcome") for part in output if isinstance(part, dict)]
        failed = any(isinstance(o, dict) and (o.get("type") == "timeout" or o.get("exit_code")) for o in outcomes)
    else:
        return
    yield _Turn(index, call_id, holder=item, field="output", failed=failed)


def _gemini_failed(response: Any) -> bool:
    if not isinstance(response, dict):
        return False
    texts = [v for v in response.values() if isinstance(v, str)]
    return bool(response.get("error")) or any(_LOOKS_FAILED.match(t) or _GEMINI_EXIT.search(t) for t in texts)


def _gemini_turns(contents: list[Any]) -> Iterator[_Turn]:
    """Ids are optional here, so a result without one belongs to the oldest open call of the same name."""
    waiting: dict[str, list[str]] = {}
    for index, content in enumerate(contents):
        for part in _list(_field(content, "parts")):
            call, result = _field(part, "functionCall"), _field(part, "functionResponse")
            if isinstance(call, dict):
                name = str(call.get("name"))
                call_id = call["id"] if isinstance(call.get("id"), str) else f"#{index}.{len(waiting.get(name, []))}"
                waiting.setdefault(name, []).append(call_id)
                yield _Turn(index, call_id, name, call.get("args"))
            elif isinstance(result, dict):
                open_calls = waiting.get(str(result.get("name")), [])
                call_id = result.get("id")
                if call_id not in open_calls:
                    call_id = open_calls[0] if open_calls else None
                if call_id is not None:
                    open_calls.remove(call_id)
                failed = _gemini_failed(result.get("response"))
                yield _Turn(index, call_id, holder=result, field="response", failed=failed)


_TURNS = {ANTHROPIC: _anthropic_turns, OPENAI: _chat_turns, RESPONSES: _responses_turns}


def _spoke(message: dict[str, Any]) -> bool:
    """Whether the model or the person says something here, rather than only tool results on their way back.

    After a refusal Claude Code puts the person's next message in the same turn as the results. It also adds
    reminders of its own there, which don't count.
    """
    role, content = message.get("role"), message.get("content")
    if "parts" in message:
        parts = _list(message["parts"])
        return role == "model" or any(_field(part, "functionResponse") is None for part in parts)
    if role == "user":
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else [{"text": content}]
        return any(
            b.get("type") != "tool_result" and not str(b.get("text")).lstrip().startswith("<system-reminder>")
            for b in blocks
        )
    return role == "assistant" or message.get("type") in ("reasoning", *_RESPONSES_CALLS)


def _messages(api: str, body: dict[str, Any]) -> Any:
    return body.get({RESPONSES: "input", GOOGLE: "contents"}.get(api, "messages"))


def _tool_turns(api: str, messages: list[Any]) -> Iterator[_Turn]:
    if api == GOOGLE:
        return _gemini_turns(messages)
    return (t for i, m in enumerate(messages) if isinstance(m, dict) for t in _TURNS[api](i, m))


def find_loops(api: str, body: dict[str, Any], max_repeats: int) -> list[Failure]:
    messages = _messages(api, body)
    if max_repeats <= 0 or not isinstance(messages, list):
        return []
    last_spoke = max((i for i, m in enumerate(messages) if isinstance(m, dict) and _spoke(m)), default=-1)
    calls: dict[str, tuple[str, str]] = {}
    streaks: dict[tuple[str, str], tuple[str, int]] = {}
    found = []
    for turn in _tool_turns(api, messages):
        if not isinstance(turn.call_id, str):
            continue
        if turn.holder is None:
            calls[turn.call_id] = (turn.name, digest(turn.args or {}))
            continue
        call = calls.get(turn.call_id)
        if call is None:
            continue
        if not turn.failed:
            streaks.pop(call, None)
            continue
        error = error_digest_of(_without_cache_marks(turn.holder.get(turn.field)))
        previous, count = streaks.get(call, ("", 0))
        count = count + 1 if previous == error else 1
        streaks[call] = (error, count)
        if count >= max_repeats:
            found.append(Failure(*call, error, count, turn.index > last_spoke, turn.holder, turn.field))
    return found


def add_warnings(loops: list[Failure]) -> None:
    """Add the warning to every looping result, old ones included.

    Clients resend the history without our edit. Claude checks that the turns before a thinking block haven't
    changed, and prompt caches need the same prefix, so each warning has to come back in the same place every turn.
    """
    for loop in loops:
        warning, content = loop_warning(loop.tool, loop.count), loop.holder.get(loop.field)
        if loop.holder.get("type") == "shell_call_output" and isinstance(content, list):
            # Its parts have a fixed shape, so the warning goes where an error would.
            last = next(part for part in reversed(content) if isinstance(part, dict))
            last["stderr"] = f"{last.get('stderr') or ''}\n\n{warning}".lstrip()
        elif isinstance(content, dict) or loop.field == "response":  # Gemini: an object with any keys
            loop.holder[loop.field] = {**(content if isinstance(content, dict) else {}), "warning": warning}
        elif isinstance(content, list):
            kind = "input_text" if loop.field == "output" else "text"
            loop.holder[loop.field] = [*content, {"type": kind, "text": warning}]
        else:
            loop.holder[loop.field] = f"{content}\n\n{warning}" if content else warning


# Text that agents put in the person's messages themselves
_INJECTED = ("<system-reminder>", "<environment_context>", "<user_instructions>", "<session_context>", "# AGENTS.md")


@dataclass
class History:
    """What the router looks at."""

    said: list[str]  # each message a person typed
    turns: int  # messages by the model
    failures: int  # tool results that report a failure


def read_history(api: str, body: dict[str, Any]) -> History:
    messages = _messages(api, body)
    if isinstance(messages, str):
        return History([messages], 0, 0)
    said, turns = [], 0
    for message in _list(messages):
        if not isinstance(message, dict):
            continue
        if message.get("role") in ("assistant", "model"):
            turns += 1
        elif message.get("role", "user" if api == GOOGLE else None) == "user":
            content = message.get("parts") if api == GOOGLE else message.get("content")
            blocks = content if isinstance(content, list) else [{"text": content}]
            texts = [b["text"] for b in blocks if isinstance(b, dict) and isinstance(b.get("text"), str)]
            said.append("\n".join(t for t in texts if not t.lstrip().startswith(_INJECTED)))
    failures = sum(turn.failed for turn in _tool_turns(api, _list(messages)))
    return History([text for text in said if text.strip()], turns, failures)


# Money.


_PROMPT_FIELDS = "system instructions tools messages input contents systemInstruction system_instruction".split()


def estimate_prompt_tokens(body: dict[str, Any]) -> int:
    """About how many tokens the prompt holds. Base64 is counted as images, not as text."""
    images = 0

    def size(value: Any) -> int:
        nonlocal images
        if isinstance(value, str):
            if value.startswith("data:"):
                images += 1
                return 0
            return len(value)
        if isinstance(value, dict):
            kinds = ("format", "mimeType", "mime_type")
            if "data" in value and (value.get("type") == "base64" or any(k in value for k in kinds)):  # image or audio
                images += 1
                return 0
            return sum(len(k) + size(v) for k, v in value.items())
        return sum(size(v) for v in value) if isinstance(value, list) else 4

    chars = sum(size(body[k]) for k in _PROMPT_FIELDS if k in body)
    return chars // _CHARS_PER_TOKEN + images * _IMAGE_TOKENS


def max_output_tokens(body: dict[str, Any]) -> int:
    """The longest reply this request allows, or 0 if it doesn't say."""
    limits = [body.get(k) for k in ("max_tokens", "max_completion_tokens", "max_output_tokens")]
    copies = body.get("n") if isinstance(body.get("n"), int) else 1
    if gemini := _field(body, "generationConfig"):
        limits.append(_field(gemini, "maxOutputTokens"))
        candidates = _field(gemini, "candidateCount")
        copies = candidates if isinstance(candidates, int) else copies
    return max((n for n in limits if isinstance(n, int) and n > 0), default=0) * max(copies or 1, 1)


class OverBudget(Exception):
    pass


@dataclass
class _Model:
    requests: int = 0
    usage: Usage = field(default_factory=Usage)
    usd: Decimal = Decimal(0)


@dataclass
class _Hold:
    model: str
    charges: list[Charge]
    final: bool = False
    at_least: Decimal = Decimal(0)  # kept back until the request is settled, even if it has cost less so far
    shared: int | None = None  # its number in the state database
    shared_at: float = 0.0
    shared_usd: Decimal = Decimal(0)

    @property
    def usd(self) -> Decimal:
        return max(self.at_least, sum((c.usd for c in self.charges), Decimal(0)))


class Ledger:
    """What was spent, and what requests still in flight have cost so far or are expected to."""

    def __init__(self, config: Config, clock: Callable[[], float] = time.monotonic) -> None:
        self.config = config
        self._clock = clock
        self._lock = threading.Lock()
        self._ids = itertools.count()
        self._held: dict[int, _Hold] = {}
        self._models: dict[str, _Model] = {}
        self._loops: dict[tuple[str, str, str], int] = {}
        self._spent = Decimal(0)
        self._started = clock()
        self._started_at = datetime.now(UTC)
        self.requests = {"forwarded": 0, "upstream_errors": 0, "estimated": 0, "unpriced": 0}
        self.blocked = {"budget": 0, "loop": 0, "unpriced": 0, "unsupported": 0, "secret": 0}
        self.redacted = 0
        self.routing = {"routed": 0, "fell_back": 0, "escalated": 0}
        self._saved = Decimal(0)

    def _committed(self) -> Decimal:
        return self._spent + sum((hold.usd for hold in self._held.values()), Decimal(0))

    def _share(self, what: str, action: Callable[[StateDB], None]) -> None:
        """Tell the shared ledger. If that fails, the hold already written there still counts."""
        if self.config.state:
            try:
                action(self.config.state)
            except sqlite3.Error as exc:
                log(f"could not write {what} to the state database: {exc}")

    def record(self, kind: str, name: str, **details: Any) -> None:
        self._share("an event", lambda state: state.record(kind, name, **details))

    def has_budget(self) -> bool:
        if self.config.state:
            return self.config.state.balance().budget is not None
        return self.config.budget_usd is not None

    def open(self, model: str, price: Price | None, prompt_tokens: int, max_output: int = 0) -> int:
        """Hold the estimated input cost and return a ticket, or raise OverBudget."""
        usage = Usage(input=prompt_tokens)
        usd = cost(price, usage) if price else Decimal(0)
        at_least = cost(price, Usage(input=prompt_tokens, output=max_output)) if price and max_output else usd
        hold = _Hold(model, [Charge(model, usage, usd, exact=False)], at_least=at_least if max_output else Decimal(0))
        with self._lock:
            try:
                if self.config.state:
                    hold.shared = self.config.state.reserve(model, at_least)
                    hold.shared_usd = at_least
                else:
                    budget, committed = self.config.budget_usd, self._committed()
                    if budget is not None and (committed >= budget or committed + at_least > budget):
                        raise SharedOverBudget(committed, budget)
            except SharedOverBudget as over:
                self.blocked["budget"] += 1
                self.record("budget_block", model)
                budget, committed = over.budget, over.committed
                state = "is used up" if committed >= budget else "can't cover this request"
                whose = "shared through --state-db" if self.config.state else "set for this reckon-proxy gateway"
                needs = "with the longest reply it allows" if max_output else "for its input"
                raise OverBudget(
                    f"the ${budget.normalize():f} budget {whose} {state}: ${committed:.4f} is spent or "
                    f"in flight, and this request needs at least about ${at_least:.4f} {needs}. The user set this "
                    "limit on their own machine. It is not a provider rate limit, so retrying won't help."
                ) from None
            self.requests["forwarded"] += 1
            ticket = next(self._ids)
            self._held[ticket] = hold
            return ticket

    def update(self, ticket: int, charges: list[Charge], final: bool) -> None:
        """Replace the hold with what the provider has reported so far."""
        with self._lock:
            hold = self._held.get(ticket)
            if hold is None or not charges:
                return
            hold.charges, hold.final = charges, final
            # Often enough that a crash loses little, and not on every word of the reply.
            now = time.monotonic()
            if hold.shared is not None and hold.usd != hold.shared_usd and now - hold.shared_at >= _SHARE_EVERY_S:
                number, hold.shared_at, hold.shared_usd = hold.shared, now, hold.usd
                self._share("a cost so far", lambda state: state.update(number, hold.usd))

    def cancel(self, ticket: int) -> None:
        """The provider refused the request, so it costs nothing."""
        with self._lock:
            if hold := self._held.pop(ticket, None):
                self.requests["upstream_errors"] += 1
                if (number := hold.shared) is not None:
                    self._share("a refund", lambda state: state.release(number))

    def settle(
        self,
        ticket: int,
        charges: list[Charge] | None = None,
        estimated: bool = False,
        saved: tuple[str, Decimal] | None = None,
    ) -> Decimal:
        """Turn a hold into spend. Without charges, whatever was held is what gets charged.

        `saved` is for a routed request: the model it was meant for, and how much more the same tokens cost there.
        """
        with self._lock:
            return self._settle(ticket, charges, estimated, saved)

    def _settle(
        self, ticket: int, charges: list[Charge] | None, estimated: bool, saved: tuple[str, Decimal] | None = None
    ) -> Decimal:
        hold = self._held.pop(ticket, None)
        if hold is None:
            return Decimal(0)
        model = hold.model
        charges = charges or hold.charges
        parts = []
        for charge in charges:
            name = model if key(charge.model) == key(model) else charge.model  # replies name the dated snapshot
            tokens = {"input_tokens": charge.usage.prompt, "output_tokens": charge.usage.output}
            parts.append((name, charge.usd, {**tokens, "estimated": estimated or not charge.exact}))
            entry = self._models.setdefault(name, _Model())
            entry.usage += charge.usage
            entry.usd += charge.usd
        self._models.setdefault(model, _Model()).requests += 1
        usd = sum((c.usd for c in charges), Decimal(0))
        if saved:
            self.routing["routed"] += 1
            self._saved += saved[1]
            parts[0][2].update(routed_from=saved[0], saved_usd=float(saved[1]))
        self._spent += usd
        if (number := hold.shared) is not None:
            self._share("a cost", lambda state: state.settle(number, parts))
        if self.config.book.get(model) is None:
            self.requests["unpriced"] += 1
        elif estimated or not all(c.exact for c in charges):
            self.requests["estimated"] += 1
        return usd

    def close(self) -> None:
        """Settle requests that are still running at shutdown for what is known so far."""
        with self._lock:
            for ticket, hold in list(self._held.items()):
                self._settle(ticket, None, estimated=not hold.final)

    def saw_loops(self, loops: list[Failure]) -> None:
        with self._lock:
            for loop in loops:
                k = (loop.tool, loop.args_digest, loop.error_digest)
                self._loops[k] = max(loop.count, self._loops.get(k, 0))

    def held(self, ticket: int) -> list[Charge]:
        with self._lock:
            hold = self._held.get(ticket)
            return list(hold.charges) if hold else []

    def count(self, what: str) -> None:
        with self._lock:
            self.routing[what] += 1

    def refused(self, reason: str) -> None:
        with self._lock:
            self.blocked[reason] += 1

    @property
    def spent(self) -> Decimal:
        if self.config.state:
            return self.config.state.balance().committed
        with self._lock:
            return self._committed()

    def receipt(self, exit_reason: str) -> dict[str, Any]:
        """Totals only. No prompt, reply, tool argument or credential is ever kept."""
        cfg = self.config
        with self._lock:
            models = {}
            for name, m in sorted(self._models.items()):
                price = cfg.book.get(name)
                models[name] = {
                    "requests": m.requests,
                    "input_tokens": m.usage.input,
                    "cache_read_tokens": m.usage.cache_read,
                    "cache_write_short_tokens": m.usage.write_short,
                    "cache_write_long_tokens": m.usage.write_long,
                    "output_tokens": m.usage.output,
                    "web_searches": m.usage.web_searches,
                    "cost_usd": float(m.usd),
                    "price_source": price.source if price else None,
                }
            routing = (
                {"policy": cfg.router.policy, **self.routing, "saved_usd": float(self._saved)} if cfg.router else None
            )
            return {
                "schema": "reckon-proxy/gateway-receipt/v1",
                "proxy_version": __version__,
                "started_at": self._started_at.isoformat(timespec="seconds"),
                "duration_s": round(self._clock() - self._started, 3),
                "exit_reason": exit_reason,
                "prices_as_of": PRICES_AS_OF,
                "budget_usd": None if cfg.budget_usd is None else float(cfg.budget_usd),
                "spent_usd": float(self._spent),
                "requests": {**self.requests, "blocked": dict(self.blocked), "secrets_redacted": self.redacted},
                "models": models,
                "routing": routing,
                "loops": [
                    {"tool": tool, "args_sha256": args[:16], "identical_failures": count}
                    for (tool, args, _), count in self._loops.items()
                ],
            }


# Reading usage out of replies.


class Meter:
    """Follows one reply and knows what it has cost so far."""

    def __init__(self, api: str, book: PriceBook, model: str, tools: Any = None) -> None:
        self.api, self._book, self._model, self._tools = api, book, model, tools
        self._items: list[Any] = []  # what the Responses API has produced, for the hosted tools billed per call
        self._raw: dict[str, Any] = {}
        self._tier: Any = None
        self._chars = self._searches = 0
        self.final = False  # the provider has reported its closing counts

    def message(self, body: Any) -> None:
        """A whole reply, or an object shaped like one."""
        if self.api == GOOGLE:
            self._gemini(body)
            self.final = bool(self._raw)
        elif isinstance(body, dict):
            if self.api == ANTHROPIC and isinstance(body.get("model"), str):
                self._model = body["model"] or self._model
            self._tier = body.get("service_tier") or self._tier
            if isinstance(body.get("usage"), dict):
                self._raw.update({k: v for k, v in body["usage"].items() if v is not None})
                self.final = True
            if self.api == RESPONSES:
                self._raw.update({"tool_usage": body["tool_usage"]} if self._raw and body.get("tool_usage") else {})
                output = body.get("output")
                if isinstance(output, list) and len(output) >= len(self._items):
                    self._items = output

    def _gemini(self, body: Any) -> None:
        """A whole reply or one piece of a stream, which look the same. Counts are cumulative."""
        if not isinstance(body, dict):
            return
        if isinstance(body.get("usageMetadata"), dict):
            self._raw.update({k: v for k, v in body["usageMetadata"].items() if v is not None})
        for candidate in _list(body.get("candidates")):
            if not isinstance(candidate, dict):
                continue
            content, grounding = candidate.get("content"), candidate.get("groundingMetadata")
            self._count(content.get("parts") if isinstance(content, dict) else None)
            if isinstance(grounding, dict):
                chunks = _list(grounding.get("groundingChunks"))
                queries = len(_list(grounding.get("webSearchQueries")))
                maps = any(isinstance(chunk, dict) and "maps" in chunk for chunk in chunks)
                self._searches = max(self._searches, queries + maps, 1 if chunks else 0)

    def event(self, data: Any) -> None:
        if not isinstance(data, dict):
            return
        if self.api == GOOGLE:
            self._gemini(data)
            done = any(isinstance(c, dict) and c.get("finishReason") for c in _list(data.get("candidates")))
            self.final = bool(self._raw) and (self.final or done or bool(data.get("promptFeedback")))
            return
        if self.api == OPENAI:
            self.message(data)
            for choice in _list(data.get("choices")):
                self._count(choice.get("delta") if isinstance(choice, dict) else None)
        elif self.api == RESPONSES:
            self.message(data.get("response"))  # on created, completed, incomplete and failed
            self._count(data.get("delta"))
            if data.get("type") == "response.output_item.done":
                self._items.append(data.get("item"))
        elif data.get("type") == "message_start":
            self.message(data.get("message"))
            self.final = False
        elif data.get("type") == "message_delta":
            self.message({"usage": data.get("usage")})  # cumulative, so later counts replace earlier ones
        elif data.get("type") == "content_block_delta":
            self._count(data.get("delta"))

    def _count(self, delta: Any) -> None:
        if isinstance(delta, str):
            self._chars += len(delta)
        elif isinstance(delta, dict):
            for name, value in delta.items():
                if name not in ("type", "role", "id", "signature", "thoughtSignature", "inlineData"):
                    self._count(value)
        elif isinstance(delta, list):
            for item in delta:
                self._count(item)

    def charges(self, model: str | None = None) -> list[Charge]:
        """Charges for the counts so far. Empty until the provider has reported any.

        With a model, what the same tokens would have cost there.
        """
        if not self._raw:
            return []
        raw, model = self._raw, model or self._model
        if model != self._model and isinstance(raw.get("iterations"), list):
            steps = [{**e, "model": model} if isinstance(e, dict) and e.get("model") == self._model else e
                     for e in raw["iterations"]]  # fmt: skip
            raw = {**raw, "iterations": steps}
        if not self.final and self.api == GOOGLE:
            thought = raw.get("thoughtsTokenCount") if isinstance(raw.get("thoughtsTokenCount"), int) else 0
            said = raw.get("candidatesTokenCount") if isinstance(raw.get("candidatesTokenCount"), int) else 0
            raw = {**raw, "candidatesTokenCount": max(said, self._chars // _CHARS_PER_TOKEN - thought)}
        elif not self.final:  # cut off mid-reply: go by the text that did arrive
            name = "completion_tokens" if self.api == OPENAI else "output_tokens"
            so_far = raw.get(name) if isinstance(raw.get(name), int) else 0
            raw = {**raw, name: max(so_far, self._chars // _CHARS_PER_TOKEN)}
        if self.api == GOOGLE:
            return google_charges(self._book, model, raw, self._searches)
        if self.api == ANTHROPIC:
            return anthropic_charges(self._book, model, raw)
        if self.api == RESPONSES:
            return responses_charges(self._book, model, raw, self._tier, self._items, self._tools)
        return openai_charges(self._book, model, raw, self._tier)

    def with_guess(self, held: list[Charge]) -> list[Charge]:
        """For OpenAI, which reports nothing until the end: the estimated input plus the text that arrived."""
        price = self._book.get(self._model)
        guess = Usage(output=self._chars // _CHARS_PER_TOKEN)
        return [*held, Charge(self._model, guess, cost(price, guess) if price else Decimal(0), exact=False)]


def read_lines(response: http.client.HTTPResponse) -> Iterator[bytes]:
    """Lines as they arrive. Unlike `readline`, this raises when a chunked reply breaks off."""
    parts: list[bytes] = []
    while chunk := response.read1(65536):
        *complete, rest = chunk.split(b"\n")
        for piece in complete:
            yield b"".join([*parts, piece, b"\n"])
            parts = []
        if rest:
            parts.append(rest)
    if parts:
        yield b"".join(parts)


def read_sse(response: http.client.HTTPResponse) -> Iterator[bytes]:
    """Whole events, each ending in its blank line, as soon as they are complete."""
    event = b""
    for line in read_lines(response):
        event += line
        if line in (b"\n", b"\r\n"):
            yield event
            event = b""
    if event:
        yield event


def _data(event: bytes) -> Any:
    data = b"\n".join(line[5:].strip() for line in event.splitlines() if line.startswith(b"data:"))
    try:
        return json.loads(data)
    except (ValueError, RecursionError):
        return None  # a comment, or [DONE]


def _events(response: http.client.HTTPResponse) -> Iterator[tuple[bytes, Any]]:
    return ((event, _data(event)) for event in read_sse(response))


_BRACKETS = re.compile(rb'"(?:[^"\\]|\\.)*+"|[{}\[\]]')


def _elements(response: http.client.HTTPResponse) -> Iterator[tuple[bytes, Any]]:
    """What Gemini streams without `alt=sse`: one JSON array, passed on whenever an element of it is complete."""
    piece, depth = b"", 0
    for line in read_lines(response):
        piece += line
        closed = False
        for match in _BRACKETS.finditer(line):  # a JSON string can't contain a line break
            token = match[0]
            if token in b"{[":
                depth += 1
            elif token in b"}]":
                depth -= 1
                closed = closed or depth == 1
        if closed and depth <= 1:
            yield from _element(piece)
            piece = b""
    if piece:
        yield from _element(piece)


def _element(piece: bytes) -> Iterator[tuple[bytes, Any]]:
    try:
        found = json.loads(b"[" + piece.strip(b"[], \r\n\t") + b"]")
    except (ValueError, RecursionError):
        found = []
    for data in found[:-1]:
        yield b"", data
    yield piece, found[-1] if found else None


# HTTP.


def host_name(value: str | None) -> str | None:
    """The name in a Host header or an origin, without its port."""
    try:
        return urlsplit(value if value and "://" in value else f"//{value or ''}").hostname
    except ValueError:
        return None


def is_local(headers: Any) -> bool:
    """Whether a request was meant for this machine and didn't come from a website.

    A page can point its own domain at 127.0.0.1 and then read the replies, but the Host header still says the domain.
    Apps that aren't websites, such as editors, may send an Origin with a scheme of their own.
    """
    origin = headers.get("Origin")
    foreign = origin is not None and host_name(origin) not in LOOPBACK
    return host_name(headers.get("Host")) in LOOPBACK and not (
        foreign and (origin == "null" or urlsplit(origin).scheme in ("http", "https", ""))
    )


_KINDS = {404: "not_found_error", 429: "rate_limit_error"}


_GOOGLE_STATUS = {
    400: "FAILED_PRECONDITION", 403: "PERMISSION_DENIED", 404: "NOT_FOUND", 502: "UNAVAILABLE", 503: "UNAVAILABLE",
}  # fmt: skip


def error_body(api: str, status: int, code: str, message: str) -> dict[str, Any]:
    if api == GOOGLE:
        # Gemini CLI gives up, rather than trying again, when a message says "spending cap".
        cap = " (This is a spending cap.)" if code == "budget_exhausted" else ""
        info = {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": code.upper(), "domain": "reckon-proxy"}
        name = _GOOGLE_STATUS.get(status, "INVALID_ARGUMENT")
        text = f"reckon-proxy: {message}{cap}"
        return {"error": {"code": status, "message": text, "status": name, "details": [info]}}
    kind = _KINDS.get(status, "invalid_request_error" if status < 500 else "api_error")
    if api == ANTHROPIC:
        return {"type": "error", "error": {"type": kind, "message": f"reckon-proxy: {message}", "code": code}}
    if api == RESPONSES and status == 429:
        # Codex CLI shows only "exceeded retry limit" for a 429, except for this pair, which it reads as a gateway's
        # own spending limit: it stops and shows the message as written.
        return {"error": {"type": "usage_limit_reached", "code": "spend_limit_reached", "reason": code,
                          "message": f"reckon-proxy: {message}"}}  # fmt: skip
    return {"error": {"type": kind, "message": f"reckon-proxy: {message}", "code": code, "param": None}}


def _credential(api: str, key: str) -> tuple[str, str]:
    name = {ANTHROPIC: "x-api-key", GOOGLE: "x-goog-api-key"}.get(api)
    return (name, key) if name else ("Authorization", f"Bearer {key}")


def _without_key(path: str) -> str:
    """Google also takes a key in the URL."""
    path, _, query = path.partition("?")
    rest = "&".join(part for part in query.split("&") if part and next(iter(parse_qsl(part)), ("",))[0] != "key")
    return f"{path}?{rest}" if rest else path


class LocalHandler(BaseHTTPRequestHandler):
    """What both HTTP proxies need."""

    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def log_message(self, format: str, *args: Any) -> None:
        pass  # the default logs every request line; `log` says what matters

    # replies

    def _send(self, status: int, headers: list[tuple[str, str]], body: bytes) -> None:
        self.send_response_only(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _read_body(self) -> bytes:
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            parts = []
            while size := int(self.rfile.readline().split(b";")[0], 16):
                parts.append(self.rfile.read(size))
                self.rfile.readline()
            while self.rfile.readline().strip():
                pass  # trailers
            return b"".join(parts)
        length = int(self.headers.get("Content-Length") or 0)
        if length < 0:
            raise ValueError("negative length")
        return self.rfile.read(length)

    @staticmethod
    def _headers(response: http.client.HTTPResponse) -> list[tuple[str, str]]:
        dropped = HOP_BY_HOP | {h.strip().lower() for h in (response.getheader("Connection") or "").split(",")}
        return [(k, v) for k, v in response.getheaders() if k.lower() not in dropped]


@dataclass
class _Attempt:
    """One way to answer a request: the cheaper model first, then the one that was asked for."""

    model: str
    raw: bytes
    path: str
    server: str | None = None  # not the provider, but a server named in --route-target
    routed_from: str | None = None
    conversation: str = ""


_FOR_SERVERS = frozenset(("content-type", "accept", "user-agent"))  # nothing that could identify an account


def make_handler(ledger: Ledger) -> type[BaseHTTPRequestHandler]:
    config = ledger.config
    openai = urlsplit(config.openai_upstream)
    upstreams = {ANTHROPIC: urlsplit(config.anthropic_upstream), OPENAI: openai, RESPONSES: openai}
    upstreams[GOOGLE] = urlsplit(config.google_upstream)
    tls = ssl.create_default_context()

    class Handler(LocalHandler):
        def _refuse(self, api: str, status: int, code: str, message: str) -> None:
            """Our own errors. Marked as not worth retrying, because SDKs retry a 429 by default.

            There is no Retry-After, because Codex CLI and others would sit and wait for however long it says.
            """
            if api == GOOGLE and status == 429:
                status = 400  # Google's libraries try a 429 again and don't look at x-should-retry
            log(f"refused ({status} {code}): {message}")
            body = json.dumps(error_body(api, status, code, message)).encode()
            headers = [("Content-Type", "application/json"), ("x-should-retry", "false")]
            self._send(status, headers, body)

        # requests

        def _connect(
            self, api: str, body: bytes, path: str | None = None, server: str | None = None
        ) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
            url, path = urlsplit(server) if server else upstreams[api], path or self.path
            if url.scheme == "https":
                conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                    url.hostname or "", url.port, timeout=UPSTREAM_TIMEOUT_S, context=tls
                )
            else:
                conn = http.client.HTTPConnection(url.hostname or "", url.port, timeout=UPSTREAM_TIMEOUT_S)
            self.sent = False
            try:
                dropped = HOP_BY_HOP | _NEVER_SENT
                dropped |= {h.strip().lower() for h in self.headers.get("Connection", "").split(",")}
                # Only where it is needed, so that a client without a key can't use ours to look around the account.
                known = self.command == "POST" or urlsplit(path).path.startswith(("/v1/models", "/v1beta/models"))
                known = known and not server
                key = config.keys.get(OPENAI if api == RESPONSES else api) if known else None
                if key and api == GOOGLE:
                    path = _without_key(path)
                conn.putrequest(self.command, url.path.rstrip("/") + path, skip_accept_encoding=True)
                if key:
                    dropped |= _CREDENTIALS
                    conn.putheader(*_credential(api, key))
                for name, value in self.headers.items():
                    if name.lower() not in dropped and (not server or name.lower() in _FOR_SERVERS):
                        conn.putheader(name, value)
                conn.putheader("Accept-Encoding", "identity")  # usage can't be read from a compressed reply
                if body or self.command == "POST":
                    conn.putheader("Content-Length", str(len(body)))
                conn.endheaders(body or None)
                self.sent = True
                return conn, conn.getresponse()
            except BaseException:
                conn.close()
                raise

        def _pass_through(self, api: str, body: bytes = b"") -> None:
            try:
                conn, response = self._connect(api, body)
                with closing(conn):
                    data = response.read()
            except (OSError, http.client.HTTPException) as exc:
                return self._refuse(api, 502, "upstream_unreachable", f"could not reach the provider: {exc}")
            self._send(response.status, self._headers(response), data)

        def _is_foreign(self, api: str) -> bool:
            """No website has any business spending this budget, or reading what comes back."""
            if is_local(self.headers):
                return False
            self.close_connection = True  # there may be a body, which nothing here reads
            self._refuse(api, 403, "not_local", "only programs on this machine may use this, through 127.0.0.1")
            return True

        def _unsupported(self) -> None:
            if self._is_foreign(OPENAI):
                return
            self.close_connection = True  # there may be a body, which nothing here reads
            self._refuse(OPENAI, 405, "unsupported_method", f"{self.command} is not supported, only GET and POST")

        do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _unsupported

        def do_GET(self) -> None:
            if self._is_foreign(OPENAI):
                return
            if self.headers.get("Upgrade", "").lower() == "websocket":
                # 426 is what makes Codex CLI go on over plain HTTP
                return self._refuse(OPENAI, 426, "no_websockets", "WebSockets can't be metered here, use HTTP")
            if self.path.startswith(("/v1beta/", "/v1alpha/")) or self.headers.get("x-goog-api-key"):
                return self._pass_through(GOOGLE)
            claude = self.headers.get("anthropic-version") or self.headers.get("x-api-key")
            self._pass_through(ANTHROPIC if claude or self.path.startswith("/api/") else OPENAI)

        do_HEAD = do_GET

        def do_POST(self) -> None:
            url = urlsplit(self.path)
            path, gemini = url.path, _GEMINI.fullmatch(url.path)
            api = GOOGLE if gemini else METERED.get(path) or FREE_POSTS.get(path)
            free = path in FREE_POSTS or bool(gemini and gemini[3] == ":countTokens")
            if self._is_foreign(api or OPENAI):
                return
            try:
                raw = self._read_body()
            except ValueError:
                self.close_connection = True
                return self._refuse(api or OPENAI, 400, "bad_request", "could not read the request body")
            if api is None:
                ledger.refused("unsupported")
                google = path.startswith(("/v1beta/", "/v1alpha/")) or self.headers.get("x-goog-api-key")
                return self._refuse(
                    GOOGLE if google else ANTHROPIC if self.headers.get("anthropic-version") else OPENAI,
                    404,
                    "unsupported_endpoint",
                    f"{path} can't be metered yet, so it isn't forwarded. Supported: {', '.join(METERED)}, "
                    "and generateContent and streamGenerateContent under /v1beta/models/",
                )
            if gemini and (why := self._hides_usage(url.query)):
                ledger.refused("unsupported")
                return self._refuse(api, 400, "unsupported_option", why)
            if free and config.secrets is None:
                return self._pass_through(api, raw)
            if api == RESPONSES and self.headers.get("ChatGPT-Account-ID"):
                ledger.refused("unsupported")
                return self._refuse(
                    api, 400, "chatgpt_login",
                    "Codex is signed in with a ChatGPT plan, which has no per-token bill to meter. "
                    "Sign in with an API key (codex login --with-api-key) or run Codex without the gateway.",
                )  # fmt: skip
            if self.headers.get("Content-Encoding", "identity").lower() != "identity":
                return self._refuse(api, 415, "compressed_request", "send the request body uncompressed")
            try:
                body = json.loads(raw)
            except (ValueError, RecursionError):
                body = None
            model = gemini[2] if gemini else body.get("model") if isinstance(body, dict) else None
            if not isinstance(body, dict) or not isinstance(model, str):
                return self._refuse(api, 400, "bad_request", "the body must be a JSON object with a model")
            try:
                if config.secrets:
                    cleaned, found = config.secrets.clean(body)
                    if found:
                        model = model if gemini else cleaned["model"]  # it is logged
                        if not config.secrets.redact:
                            return self._refuse_secret(api, model, found)
                        body, raw = cleaned, json.dumps(cleaned, separators=(",", ":")).encode()
                        ledger.redacted += 1
                        ledger.record("secret_redacted", model, kinds=found)
                        log(f"masked before sending: {', '.join(found)}")
                if free:
                    return self._pass_through(api, raw)
                self._metered(api, model, body, raw)
            except sqlite3.Error as exc:  # nothing has been sent, because the hold comes first
                self._refuse(api, 503, "state_db_unavailable", f"the shared budget can't be read or updated: {exc}")
            except RecursionError:  # raised while reading the request, before anything is held or sent
                self._refuse(api, 400, "bad_request", "the body is nested too deeply")

        @staticmethod
        def _hides_usage(query: str) -> str | None:
            """Google can leave fields out of a reply or send it in a binary form, and then its cost can't be read."""
            for name, value in parse_qsl(query, keep_blank_values=True):
                if name not in _GEMINI_QUERY:
                    return f"the URL parameter '{name}' isn't supported, because it could hide what the reply costs"
                if name in ("alt", "$alt") and value.partition(";")[0] not in ("json", "sse"):
                    return "only alt=json and alt=sse can be metered"
            return None

        def _refuse_secret(self, api: str, model: str, found: list[str]) -> None:
            ledger.refused("secret")
            ledger.record("secret_block", model, kinds=found)
            self._refuse(
                api, 400, "secret",
                f"not sent, because the conversation contains a credential ({', '.join(found)}). It will be in every "
                "later request too: start a new conversation or go back to before it, "
                "or restart the gateway with --redact-secrets to have it masked.",
            )  # fmt: skip

        def _metered(self, api: str, model: str, body: dict[str, Any], raw: bytes) -> None:
            price = config.book.get(model)
            if price is None and ledger.has_budget():
                ledger.refused("unpriced")
                ledger.record("unpriced_block", model)
                return self._refuse(
                    api, 400, "unknown_price",
                    f"there is no price for '{model}', so the budget can't cover it. "
                    f"Restart the gateway with --price {model}=IN,OUT (dollars per million tokens).",
                )  # fmt: skip

            if api == RESPONSES and body.get("background"):
                ledger.refused("unsupported")
                return self._refuse(
                    api, 400, "unsupported_option",
                    "background responses finish after the reply, so their cost can't be metered. Leave it off.",
                )  # fmt: skip

            loops = find_loops(api, body, config.max_repeats)
            ledger.saw_loops(loops)
            again = [loop for loop in loops if loop.latest and loop.count > config.max_repeats]
            if again and config.on_loop == "block":
                ledger.refused("loop")
                ledger.record("loop_block", model, tool=again[-1].tool, identical_failures=again[-1].count)
                # Claude Code reports a 403 as a failed login, and resends without earlier thinking after a 400.
                return self._refuse(
                    api, 429, "loop",
                    f"stopped, because '{again[-1].tool}' has failed {again[-1].count} times in a row with the same "
                    "arguments and the same error, and a warning didn't change that. Send a new message to go on.",
                )  # fmt: skip
            if loops:
                add_warnings(loops)
                for loop in loops:
                    if loop.latest:
                        log(f"loop: {loop.tool} failed {loop.count} times with the same error")
                        ledger.record("loop_warning", model, tool=loop.tool, identical_failures=loop.count)

            attempts = self._route(api, model, body, bool(loops))

            # A stream from OpenAI only reports usage when asked to.
            options = body.get("stream_options")
            options = options if isinstance(options, dict) else {}
            asked = api == OPENAI and body.get("stream") is True and not options.get("include_usage")
            if asked:
                body["stream_options"] = {**options, "include_usage": True}
            for attempt in attempts:
                if attempt.model != model and api != GOOGLE:
                    attempt.raw = json.dumps({**body, "model": attempt.model}, separators=(",", ":")).encode()
                elif loops or asked:
                    attempt.raw = json.dumps(body, separators=(",", ":")).encode()
                else:
                    attempt.raw = raw
            prompt, longest = estimate_prompt_tokens(body), max_output_tokens(body) if config.reserve_output else 0
            for attempt in attempts:
                if self._attempt(api, attempt, prompt, longest, body.get("tools"), asked):
                    return

        def _route(self, api: str, model: str, body: dict[str, Any], stuck: bool) -> list[_Attempt]:
            """What to try, in order. Everything but the last may fail without the client hearing about it."""
            asked_for = _Attempt(model, b"", self.path)
            router = config.router
            if router is None:
                return [asked_for]
            if api in (OPENAI, RESPONSES) and model in router.urls:
                asked_for.server = router.urls[model]
                return [asked_for]
            if api == RESPONSES and (body.get("store") is not False or body.get("previous_response_id")):
                return [asked_for]  # later requests may leave out the history, and then there is nothing to go by
            if api == GOOGLE and _field(body, "cachedContent"):
                return [asked_for]  # a stored cache belongs to one model
            history = read_history(api, body)
            found = assess(history.said, history.turns, history.failures, router.policy)
            if stuck:
                found = replace(found, level="hard", why="it was going in circles")
            conversation = digest([model, history.said[:1]])
            target = router.choose(model, found, conversation, servers=api == OPENAI)
            before = router.moved(conversation, target)
            if target == model:
                if before:  # it was somewhere cheaper until now
                    ledger.count("escalated")
                    ledger.record("route_escalated", model, was=before, **found.details())
                    log(f"routing: back to {model}, because of {found.why}")
                return [asked_for]
            if before is not None:
                ledger.record("routed", target, asked_for=model, **found.details())
                log(f"routing: {target} instead of {model} ({found.level}: {found.why})")
            path = self.path
            if api == GOOGLE:
                url = urlsplit(path)
                path = _GEMINI.sub(lambda m: m[1] + target + m[3], url.path) + (f"?{url.query}" if url.query else "")
            return [_Attempt(target, b"", path, router.urls.get(target), model, conversation), asked_for]

        def _attempt(self, api: str, attempt: _Attempt, prompt: int, longest: int, tools: Any, asked: bool) -> bool:
            """False if a cheaper model failed before the client was sent anything, so the next one can try."""
            price = config.book.get(attempt.model)
            try:
                ticket = ledger.open(attempt.model, price, prompt, longest)
            except OverBudget as exc:
                self._refuse(api, 429, "budget_exhausted", str(exc))
                return True
            meter = Meter(api, config.book, attempt.model, tools)
            try:
                conn, response = self._connect(api, attempt.raw, attempt.path, attempt.server)
            except (OSError, http.client.HTTPException) as exc:
                if self.sent:  # it may have run, and been billed, without us hearing back
                    ledger.settle(ticket, estimated=True)
                else:
                    ledger.cancel(ticket)
                if attempt.routed_from:
                    return self._fall_back(attempt, "could not be reached")
                self._refuse(api, 502, "upstream_unreachable", f"could not reach the provider: {exc}")
                return True
            with closing(conn):
                if attempt.routed_from and response.status >= 300:
                    ledger.cancel(ticket)
                    return self._fall_back(attempt, f"answered {response.status}")
                self._relay(response, meter, ticket, attempt, hide_usage=asked)
            return True

        def _fall_back(self, attempt: _Attempt, why: str) -> bool:
            """Remember that the cheaper model failed. The rest of the conversation stays away from it."""
            assert config.router and attempt.routed_from
            config.router.turned_down(attempt.conversation)
            config.router.moved(attempt.conversation, attempt.routed_from)
            ledger.count("fell_back")
            ledger.record("route_fallback", attempt.model, to=attempt.routed_from, why=why)
            log(f"routing: {attempt.model} {why}, so this conversation goes to {attempt.routed_from}")
            return False

        def _relay(
            self, response: http.client.HTTPResponse, meter: Meter, ticket: int, attempt: _Attempt, hide_usage: bool
        ) -> None:
            if response.status >= 300:
                ledger.cancel(ticket)  # first, so a client that has gone away can't leave the hold behind
                try:
                    data = response.read()
                except (OSError, http.client.HTTPException):
                    data = b""
                return self._send(response.status, self._headers(response), data)
            if "text/event-stream" in (response.getheader("Content-Type") or ""):
                return self._stream(response, _events(response), meter, ticket, attempt, hide_usage)
            if meter.api == GOOGLE and ":stream" in self.path:
                return self._stream(response, _elements(response), meter, ticket, attempt, hide_usage)
            try:
                data = response.read()
            except (OSError, http.client.HTTPException):
                ledger.settle(ticket, estimated=True)
                if attempt.routed_from:
                    self._fall_back(attempt, "broke off its reply")
                self.close_connection = True
                return
            try:
                meter.message(json.loads(data))
            except (ValueError, RecursionError):
                pass
            self._settle(ticket, meter, ledger.held(ticket), attempt)
            self._send(response.status, self._headers(response), data)

        def _stream(
            self,
            response: http.client.HTTPResponse,
            events: Iterator[tuple[bytes, Any]],
            meter: Meter,
            ticket: int,
            attempt: _Attempt,
            hide_usage: bool,
        ) -> None:
            complete = reading = False
            held = ledger.held(ticket)
            try:
                self.send_response_only(response.status)
                for name, value in self._headers(response):
                    self.send_header(name, value)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                reading = True
                for event, data in events:
                    reading = False
                    meter.event(data)
                    ledger.update(ticket, meter.charges() or meter.with_guess(held), meter.final)
                    # The client didn't ask for that last chunk, and may not expect one without choices.
                    hidden = hide_usage and isinstance(data, dict) and data.get("usage") and not data.get("choices")
                    if event and not hidden:  # an empty chunk would end the reply
                        self.wfile.write(b"%x\r\n%b\r\n" % (len(event), event))
                    reading = True
                complete, reading = True, False
                self.wfile.write(b"0\r\n\r\n")
            except (OSError, http.client.HTTPException):
                pass  # either side hung up; closing the connection tells the other
            finally:
                self.close_connection = self.close_connection or not complete
                self._settle(ticket, meter, held, attempt)
                if reading and attempt.routed_from:  # too late for this reply, but not for the next
                    self._fall_back(attempt, "broke off its reply")

        def _settle(self, ticket: int, meter: Meter, held: list[Charge], attempt: _Attempt) -> None:
            charges = meter.charges() or meter.with_guess(held)
            saved = None
            if attempt.routed_from:
                there = sum((c.usd for c in meter.charges(attempt.routed_from)), Decimal(0))
                here = sum((c.usd for c in meter.charges()), Decimal(0))
                saved = (attempt.routed_from, there - here)
            usd = ledger.settle(ticket, charges, estimated=not meter.final, saved=saved)
            cap = "" if config.budget_usd is None else f" of ${config.budget_usd}"
            try:
                total = f"${ledger.spent:.4f}{cap}"
            except sqlite3.Error as exc:
                total = f"unknown ({exc})"
            names = ", ".join(dict.fromkeys(c.model for c in charges))
            log(f"{names}: ${usd:.4f}{'' if meter.final else ' (estimated)'} | total {total}")

    return Handler


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64

    def handle_error(self, request: Any, client_address: Any) -> None:
        if not isinstance(sys.exception(), OSError):  # a client hanging up is not worth a traceback
            super().handle_error(request, client_address)


def run_server(port: int, handler: type[BaseHTTPRequestHandler], announce: Callable[[str], list[str]]) -> str:
    """Serve on loopback until a signal arrives. Returns the signal's name."""
    events: queue.SimpleQueue[int] = queue.SimpleQueue()
    with Server(("127.0.0.1", port), handler) as server:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, lambda signum, _frame: events.put(signum))
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
        for line in announce(f"http://127.0.0.1:{server.server_address[1]}"):
            log(line)
        reason = signal.Signals(events.get()).name
        server.shutdown()
    return reason


def serve(port: int, ledger: Ledger) -> str:
    def announce(url: str) -> list[str]:
        return [
            f"listening on {url}",
            f"  Anthropic: ANTHROPIC_BASE_URL={url}",
            f"  OpenAI:    OPENAI_BASE_URL={url}/v1",
            f"  Codex CLI: codex -c openai_base_url={url}/v1",
            f"  Gemini:    GOOGLE_GEMINI_BASE_URL={url}",
        ]

    reason = run_server(port, make_handler(ledger), announce)
    ledger.close()
    return reason
