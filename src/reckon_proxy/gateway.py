"""A local HTTP gateway for the Anthropic Messages, OpenAI Chat Completions and OpenAI Responses APIs.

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
import ssl
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from http.server import BaseHTTPRequestHandler
from typing import Any
from urllib.parse import urlsplit

from . import __version__
from .mcp_wrapper import digest, error_digest_of, log, loop_warning
from .pricing import (
    PRICES_AS_OF,
    Charge,
    Price,
    PriceBook,
    Usage,
    anthropic_charges,
    cost,
    key,
    openai_charges,
    responses_charges,
)

ANTHROPIC, OPENAI, RESPONSES = "anthropic", "openai", "openai-responses"
METERED = {
    "/v1/messages": ANTHROPIC,
    "/v1/chat/completions": OPENAI,
    "/v1/responses": RESPONSES,
    "/v1/responses/compact": RESPONSES,
}
FREE_POSTS = {"/v1/messages/count_tokens": ANTHROPIC}

UPSTREAM_TIMEOUT_S = 600.0  # between bytes, and the official SDKs' own default
_HOP_BY_HOP = frozenset(
    "connection keep-alive proxy-authenticate proxy-authorization proxy-connection te trailer transfer-encoding "
    "upgrade host content-length accept-encoding expect".split()
)
_CHARS_PER_TOKEN = 4  # only for estimates; what is charged comes from the provider's own counts
_IMAGE_TOKENS = 1600


@dataclass
class Config:
    book: PriceBook = field(default_factory=PriceBook)
    budget_usd: Decimal | None = None
    max_repeats: int = 3  # 0 turns loop detection off
    on_loop: str = "warn"  # or "block"
    anthropic_upstream: str = "https://api.anthropic.com"
    openai_upstream: str = "https://api.openai.com"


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


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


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


_TURNS = {ANTHROPIC: _anthropic_turns, OPENAI: _chat_turns, RESPONSES: _responses_turns}


def _spoke(message: dict[str, Any]) -> bool:
    """Whether the model or the person says something here, rather than only tool results on their way back.

    After a refusal Claude Code puts the person's next message in the same turn as the results. It also adds
    reminders of its own there, which don't count.
    """
    role, content = message.get("role"), message.get("content")
    if role == "user":
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else [{"text": content}]
        return any(
            b.get("type") != "tool_result" and not str(b.get("text")).lstrip().startswith("<system-reminder>")
            for b in blocks
        )
    return role == "assistant" or message.get("type") in ("reasoning", *_RESPONSES_CALLS)


def find_loops(api: str, body: dict[str, Any], max_repeats: int) -> list[Failure]:
    messages = body.get("input" if api == RESPONSES else "messages")
    if max_repeats <= 0 or not isinstance(messages, list):
        return []
    last_spoke = max((i for i, m in enumerate(messages) if isinstance(m, dict) and _spoke(m)), default=-1)
    turns = (t for i, m in enumerate(messages) if isinstance(m, dict) for t in _TURNS[api](i, m))
    calls: dict[str, tuple[str, str]] = {}
    streaks: dict[tuple[str, str], tuple[str, int]] = {}
    found = []
    for turn in turns:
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
        elif isinstance(content, list):
            kind = "input_text" if loop.field == "output" else "text"
            loop.holder[loop.field] = [*content, {"type": kind, "text": warning}]
        else:
            loop.holder[loop.field] = f"{content}\n\n{warning}" if content else warning


# Money.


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
            if "data" in value and (value.get("type") == "base64" or "format" in value):  # an image, or audio
                images += 1
                return 0
            return sum(len(k) + size(v) for k, v in value.items())
        return sum(size(v) for v in value) if isinstance(value, list) else 4

    chars = sum(size(body.get(k)) for k in ("system", "instructions", "tools", "messages", "input") if k in body)
    return chars // _CHARS_PER_TOKEN + images * _IMAGE_TOKENS


class OverBudget(Exception):
    pass


@dataclass
class _Model:
    requests: int = 0
    usage: Usage = field(default_factory=Usage)
    usd: Decimal = Decimal(0)


class Ledger:
    """What was spent, and what requests still in flight have cost so far or are expected to."""

    def __init__(self, config: Config, clock: Callable[[], float] = time.monotonic) -> None:
        self.config = config
        self._clock = clock
        self._lock = threading.Lock()
        self._ids = itertools.count()
        self._held: dict[int, tuple[str, list[Charge], bool]] = {}  # model, charges, are they final
        self._models: dict[str, _Model] = {}
        self._loops: dict[tuple[str, str, str], int] = {}
        self._spent = Decimal(0)
        self._started = clock()
        self._started_at = datetime.now(UTC)
        self.requests = {"forwarded": 0, "upstream_errors": 0, "estimated": 0, "unpriced": 0}
        self.blocked = {"budget": 0, "loop": 0, "unpriced": 0, "unsupported": 0}

    def _committed(self) -> Decimal:
        return self._spent + sum((c.usd for _, charges, _ in self._held.values() for c in charges), Decimal(0))

    def open(self, model: str, price: Price | None, prompt_tokens: int) -> int:
        """Hold the estimated input cost and return a ticket, or raise OverBudget."""
        usage = Usage(input=prompt_tokens)
        usd = cost(price, usage) if price else Decimal(0)
        with self._lock:
            budget, committed = self.config.budget_usd, self._committed()
            if budget is not None and (committed >= budget or committed + usd > budget):
                self.blocked["budget"] += 1
                state = "is used up" if committed >= budget else "can't cover this request"
                raise OverBudget(
                    f"the ${budget} budget set for this reckon-proxy gateway {state}: ${committed:.4f} is spent or "
                    f"in flight, and this request needs at least about ${usd:.4f} for its input. The user set this "
                    "limit on their own machine. It is not a provider rate limit, so retrying won't help."
                )
            self.requests["forwarded"] += 1
            ticket = next(self._ids)
            self._held[ticket] = (model, [Charge(model, usage, usd, exact=False)], False)
            return ticket

    def update(self, ticket: int, charges: list[Charge], final: bool) -> None:
        """Replace the hold with what the provider has reported so far."""
        with self._lock:
            if ticket in self._held and charges:
                self._held[ticket] = (self._held[ticket][0], charges, final)

    def cancel(self, ticket: int) -> None:
        """The provider refused the request, so it costs nothing."""
        with self._lock:
            if self._held.pop(ticket, None):
                self.requests["upstream_errors"] += 1

    def settle(self, ticket: int, charges: list[Charge] | None = None, estimated: bool = False) -> Decimal:
        """Turn a hold into spend. Without charges, whatever was held is what gets charged."""
        with self._lock:
            return self._settle(ticket, charges, estimated)

    def _settle(self, ticket: int, charges: list[Charge] | None, estimated: bool) -> Decimal:
        held = self._held.pop(ticket, None)
        if held is None:
            return Decimal(0)
        model, so_far, _ = held
        charges = charges or so_far
        for charge in charges:
            name = model if key(charge.model) == key(model) else charge.model  # replies name the dated snapshot
            entry = self._models.setdefault(name, _Model())
            entry.usage += charge.usage
            entry.usd += charge.usd
        self._models.setdefault(model, _Model()).requests += 1
        usd = sum((c.usd for c in charges), Decimal(0))
        self._spent += usd
        if self.config.book.get(model) is None:
            self.requests["unpriced"] += 1
        elif estimated or not all(c.exact for c in charges):
            self.requests["estimated"] += 1
        return usd

    def close(self) -> None:
        """Settle requests that are still running at shutdown for what is known so far."""
        with self._lock:
            for ticket, (_, _, final) in list(self._held.items()):
                self._settle(ticket, None, estimated=not final)

    def saw_loops(self, loops: list[Failure]) -> None:
        with self._lock:
            for loop in loops:
                k = (loop.tool, loop.args_digest, loop.error_digest)
                self._loops[k] = max(loop.count, self._loops.get(k, 0))

    def held(self, ticket: int) -> list[Charge]:
        with self._lock:
            return list(self._held.get(ticket, ("", [], False))[1])

    def refused(self, reason: str) -> None:
        with self._lock:
            self.blocked[reason] += 1

    @property
    def spent(self) -> Decimal:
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
            return {
                "schema": "reckon-proxy/gateway-receipt/v1",
                "proxy_version": __version__,
                "started_at": self._started_at.isoformat(timespec="seconds"),
                "duration_s": round(self._clock() - self._started, 3),
                "exit_reason": exit_reason,
                "prices_as_of": PRICES_AS_OF,
                "budget_usd": None if cfg.budget_usd is None else float(cfg.budget_usd),
                "spent_usd": float(self._spent),
                "requests": {**self.requests, "blocked": dict(self.blocked)},
                "models": models,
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
        self._chars = 0
        self.final = False  # the provider has reported its closing counts

    def message(self, body: Any) -> None:
        """A whole reply, or an object shaped like one."""
        if isinstance(body, dict):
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

    def event(self, data: Any) -> None:
        if not isinstance(data, dict):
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
                if name not in ("type", "role", "id", "signature"):
                    self._count(value)
        elif isinstance(delta, list):
            for item in delta:
                self._count(item)

    def charges(self) -> list[Charge]:
        """Charges for the counts so far. Empty until the provider has reported any."""
        if not self._raw:
            return []
        raw = self._raw
        if not self.final:  # cut off mid-reply: go by the text that did arrive
            name = "completion_tokens" if self.api == OPENAI else "output_tokens"
            so_far = raw.get(name) if isinstance(raw.get(name), int) else 0
            raw = {**raw, name: max(so_far, self._chars // _CHARS_PER_TOKEN)}
        if self.api == ANTHROPIC:
            return anthropic_charges(self._book, self._model, raw)
        if self.api == RESPONSES:
            return responses_charges(self._book, self._model, raw, self._tier, self._items, self._tools)
        return openai_charges(self._book, self._model, raw, self._tier)

    def with_guess(self, held: list[Charge]) -> list[Charge]:
        """For OpenAI, which reports nothing until the end: the estimated input plus the text that arrived."""
        price = self._book.get(self._model)
        guess = Usage(output=self._chars // _CHARS_PER_TOKEN)
        return [*held, Charge(self._model, guess, cost(price, guess) if price else Decimal(0), exact=False)]


def _sse(response: http.client.HTTPResponse) -> Iterator[bytes]:
    """Whole events, each ending in its blank line, as soon as they are complete."""
    event = b""
    while line := response.readline():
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


# HTTP.

_KINDS = {404: "not_found_error", 429: "rate_limit_error"}


def error_body(api: str, status: int, code: str, message: str) -> dict[str, Any]:
    kind = _KINDS.get(status, "invalid_request_error" if status < 500 else "api_error")
    if api == ANTHROPIC:
        return {"type": "error", "error": {"type": kind, "message": f"reckon-proxy: {message}", "code": code}}
    if api == RESPONSES and status == 429:
        # Codex CLI shows only "exceeded retry limit" for a 429, except for this pair, which it reads as a gateway's
        # own spending limit: it stops and shows the message as written.
        return {"error": {"type": "usage_limit_reached", "code": "spend_limit_reached", "reason": code,
                          "message": f"reckon-proxy: {message}"}}  # fmt: skip
    return {"error": {"type": kind, "message": f"reckon-proxy: {message}", "code": code, "param": None}}


def make_handler(ledger: Ledger) -> type[BaseHTTPRequestHandler]:
    config = ledger.config
    openai = urlsplit(config.openai_upstream)
    upstreams = {ANTHROPIC: urlsplit(config.anthropic_upstream), OPENAI: openai, RESPONSES: openai}
    tls = ssl.create_default_context()

    class Handler(BaseHTTPRequestHandler):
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

        def _refuse(self, api: str, status: int, code: str, message: str) -> None:
            """Our own errors. Marked as not worth retrying, because SDKs retry a 429 by default.

            There is no Retry-After, because Codex CLI and others would sit and wait for however long it says.
            """
            log(f"refused ({status} {code}): {message}")
            body = json.dumps(error_body(api, status, code, message)).encode()
            headers = [("Content-Type", "application/json"), ("x-should-retry", "false")]
            self._send(status, headers, body)

        # requests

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

        def _connect(self, api: str, body: bytes) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
            url = upstreams[api]
            if url.scheme == "https":
                conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                    url.hostname or "", url.port, timeout=UPSTREAM_TIMEOUT_S, context=tls
                )
            else:
                conn = http.client.HTTPConnection(url.hostname or "", url.port, timeout=UPSTREAM_TIMEOUT_S)
            self.sent = False
            try:
                conn.putrequest(self.command, url.path.rstrip("/") + self.path, skip_accept_encoding=True)
                dropped = _HOP_BY_HOP | {h.strip().lower() for h in self.headers.get("Connection", "").split(",")}
                for name, value in self.headers.items():
                    if name.lower() not in dropped:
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

        @staticmethod
        def _headers(response: http.client.HTTPResponse) -> list[tuple[str, str]]:
            dropped = _HOP_BY_HOP | {h.strip().lower() for h in (response.getheader("Connection") or "").split(",")}
            return [(k, v) for k, v in response.getheaders() if k.lower() not in dropped]

        def _pass_through(self, api: str, body: bytes = b"") -> None:
            try:
                conn, response = self._connect(api, body)
                with closing(conn):
                    data = response.read()
            except (OSError, http.client.HTTPException) as exc:
                return self._refuse(api, 502, "upstream_unreachable", f"could not reach the provider: {exc}")
            self._send(response.status, self._headers(response), data)

        def _from_a_web_page(self) -> bool:
            """Browsers name the page a request came from. No website has any business spending this budget."""
            origin = urlsplit(self.headers.get("Origin") or "")
            return origin.scheme in ("http", "https") and origin.hostname not in ("127.0.0.1", "localhost", "::1")

        def _unsupported(self) -> None:
            self.close_connection = True  # there may be a body, which nothing here reads
            self._refuse(OPENAI, 405, "unsupported_method", f"{self.command} is not supported, only GET and POST")

        do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _unsupported

        def do_GET(self) -> None:
            if self.headers.get("Upgrade", "").lower() == "websocket":
                # 426 is what makes Codex CLI go on over plain HTTP
                return self._refuse(OPENAI, 426, "no_websockets", "WebSockets can't be metered here, use HTTP")
            claude = self.headers.get("anthropic-version") or self.headers.get("x-api-key")
            self._pass_through(ANTHROPIC if claude or self.path.startswith("/api/") else OPENAI)

        do_HEAD = do_GET

        def do_POST(self) -> None:
            path = urlsplit(self.path).path
            api = METERED.get(path) or FREE_POSTS.get(path)
            try:
                raw = self._read_body()
            except ValueError:
                self.close_connection = True
                return self._refuse(api or OPENAI, 400, "bad_request", "could not read the request body")
            if self._from_a_web_page():
                return self._refuse(api or OPENAI, 403, "web_page", "requests from web pages are not accepted")
            if api is None:
                ledger.refused("unsupported")
                return self._refuse(
                    ANTHROPIC if self.headers.get("anthropic-version") else OPENAI,
                    404,
                    "unsupported_endpoint",
                    f"{path} can't be metered yet, so it isn't forwarded. Supported: {', '.join(METERED)}",
                )
            if path in FREE_POSTS:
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
            if not isinstance(body, dict) or not isinstance(body.get("model"), str):
                return self._refuse(api, 400, "bad_request", "the body must be a JSON object with a model")
            try:
                self._metered(api, body, raw)
            except RecursionError:  # raised while reading the request, before anything is held or sent
                self._refuse(api, 400, "bad_request", "the body is nested too deeply")

        def _metered(self, api: str, body: dict[str, Any], raw: bytes) -> None:
            model = body["model"]
            price = config.book.get(model)
            if price is None and config.budget_usd is not None:
                ledger.refused("unpriced")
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

            # A stream from OpenAI only reports usage when asked to.
            options = body.get("stream_options")
            options = options if isinstance(options, dict) else {}
            asked = api == OPENAI and body.get("stream") is True and not options.get("include_usage")
            if asked:
                body["stream_options"] = {**options, "include_usage": True}
            if loops or asked:
                raw = json.dumps(body, separators=(",", ":")).encode()

            try:
                ticket = ledger.open(model, price, estimate_prompt_tokens(body))
            except OverBudget as exc:
                return self._refuse(api, 429, "budget_exhausted", str(exc))
            meter = Meter(api, config.book, model, body.get("tools"))
            try:
                conn, response = self._connect(api, raw)
            except (OSError, http.client.HTTPException) as exc:
                if self.sent:  # it may have run, and been billed, without us hearing back
                    ledger.settle(ticket, estimated=True)
                else:
                    ledger.cancel(ticket)
                return self._refuse(api, 502, "upstream_unreachable", f"could not reach the provider: {exc}")
            with closing(conn):
                self._relay(response, meter, ticket, hide_usage=asked)

        def _relay(self, response: http.client.HTTPResponse, meter: Meter, ticket: int, hide_usage: bool) -> None:
            if response.status >= 300:
                ledger.cancel(ticket)  # first, so a client that has gone away can't leave the hold behind
                try:
                    data = response.read()
                except (OSError, http.client.HTTPException):
                    data = b""
                return self._send(response.status, self._headers(response), data)
            if "text/event-stream" in (response.getheader("Content-Type") or ""):
                return self._stream(response, meter, ticket, hide_usage)
            try:
                data = response.read()
            except (OSError, http.client.HTTPException):
                ledger.settle(ticket, estimated=True)
                self.close_connection = True
                return
            try:
                meter.message(json.loads(data))
            except (ValueError, RecursionError):
                pass
            self._settle(ticket, meter)
            self._send(response.status, self._headers(response), data)

        def _stream(self, response: http.client.HTTPResponse, meter: Meter, ticket: int, hide_usage: bool) -> None:
            complete = False
            try:
                self.send_response_only(response.status)
                for name, value in self._headers(response):
                    self.send_header(name, value)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for event in _sse(response):
                    data = _data(event)
                    meter.event(data)
                    ledger.update(ticket, meter.charges(), meter.final)
                    if hide_usage and isinstance(data, dict) and data.get("usage") and not data.get("choices"):
                        continue  # the client didn't ask for this chunk, and may not expect one without choices
                    self.wfile.write(b"%x\r\n%b\r\n" % (len(event), event))
                complete = True
                self.wfile.write(b"0\r\n\r\n")
            except (OSError, http.client.HTTPException):
                pass  # either side hung up; closing the connection tells the other
            finally:
                self.close_connection = self.close_connection or not complete
                self._settle(ticket, meter)

        def _settle(self, ticket: int, meter: Meter) -> None:
            charges = meter.charges()
            if not charges:
                charges = meter.with_guess(ledger.held(ticket))
            usd = ledger.settle(ticket, charges, estimated=not meter.final)
            cap = "" if config.budget_usd is None else f" of ${config.budget_usd}"
            names = ", ".join(dict.fromkeys(c.model for c in charges))
            log(f"{names}: ${usd:.4f}{'' if meter.final else ' (estimated)'} | total ${ledger.spent:.4f}{cap}")

    return Handler


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64

    def handle_error(self, request: Any, client_address: Any) -> None:
        if not isinstance(sys.exception(), OSError):  # a client hanging up is not worth a traceback
            super().handle_error(request, client_address)


def serve(port: int, ledger: Ledger) -> str:
    """Serve on loopback until a signal arrives. Returns the signal's name."""
    events: queue.SimpleQueue[int] = queue.SimpleQueue()
    with Server(("127.0.0.1", port), make_handler(ledger)) as server:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, lambda signum, _frame: events.put(signum))
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_address[1]}"
        log(f"listening on {url}")
        log(f"  Anthropic: ANTHROPIC_BASE_URL={url}")
        log(f"  OpenAI:    OPENAI_BASE_URL={url}/v1")
        log(f"  Codex CLI: codex -c openai_base_url={url}/v1")
        reason = signal.Signals(events.get()).name
        server.shutdown()
    ledger.close()
    return reason
