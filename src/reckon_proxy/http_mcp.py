"""`wrap` for MCP servers that are reached over HTTP: the same Guard, behind a local HTTP address.

Three versions of the transport are in use. In the one from 2026-07-28 every request is a POST that is answered on its
own connection. The ones before it have sessions, and can finish an answer on a later GET. The first one (2024-11-05)
takes messages at a second address and answers all of them on one long GET.

Clients number their own requests, and two of them can use the same number at the same time. The Guard therefore sees
a number of ours for each request, and the client's own number is put back on the way out.
"""

from __future__ import annotations

import base64
import binascii
import http.client
import itertools
import json
import select
import socket
import ssl
import threading
from collections.abc import Callable
from contextlib import closing
from http.server import BaseHTTPRequestHandler
from typing import Any
from urllib.parse import urljoin, urlsplit

from .gateway import HOP_BY_HOP, UPSTREAM_TIMEOUT_S, LocalHandler, is_local, read_sse, run_server
from .mcp_wrapper import POLICY, SERVER_GONE, Guard, _encode, _error, log
from .secrets import SecretGuard

_NAMED_BY = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri"}  # what Mcp-Name repeats
_MOST_BODY = 64 * 1024 * 1024
_MOST_OPEN = 10_000  # requests of sessions that went away without an answer


def _plain(value: str) -> str:
    """A header value as text. What doesn't fit in a header is sent as =?base64?...?="""
    if value.startswith("=?base64?") and value.endswith("?="):
        try:
            return base64.b64decode(value[9:-2], validate=True).decode()
        except (binascii.Error, ValueError):
            pass
    return value


def _header_value(text: str) -> str:
    if text.isascii() and text.isprintable() and text == text.strip() and not text.startswith("=?"):
        return text
    return f"=?base64?{base64.b64encode(text.encode()).decode()}?="


def _load(raw: bytes) -> Any:
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        return None


class Bridge:
    """Which of our numbers stands for which request of which client."""

    def __init__(self, guard: Guard) -> None:
        self.guard = guard
        self._numbers = itertools.count(1)
        self._lock = threading.Lock()
        self._open: dict[tuple[str, str], str] = {}  # (session, the client's id) -> ours
        # Where servers of the first version want their messages, and how to answer them: only on the GET
        self.endpoints: dict[str, Callable[[bytes], None]] = {}

    def number(self, session: str, client_id: Any) -> str:
        with self._lock:
            ours = f"http-{next(self._numbers)}"
            if session:
                self._open[session, json.dumps(client_id)] = ours
                while len(self._open) > _MOST_OPEN:
                    self._open.pop(next(iter(self._open)))
        return ours

    def close(self, session: str, client_id: Any) -> None:
        with self._lock:
            self._open.pop((session, json.dumps(client_id)), None)

    def _ours(self, session: str, client_id: Any) -> str | None:
        with self._lock:
            return self._open.pop((session, json.dumps(client_id)), None)

    def reply(self, message: Any, session: str, waiting: dict[str, str]) -> tuple[Any, bool]:
        """What to tell the client instead, and whether it is different. `waiting` is this connection's requests."""
        if isinstance(message, list):  # one of the older versions allows several answers at once
            parts = [self.reply(m, session, waiting) for m in message]
            return [m for m, _ in parts], any(changed for _, changed in parts)
        if not isinstance(message, dict) or "method" in message or "id" not in message:
            return message, False
        theirs = message["id"]
        ours = waiting.pop(json.dumps(theirs), None)
        kept = self._ours(session, theirs) if session else None
        ours = ours or kept
        if ours is None:
            return message, False
        line = _encode({**message, "id": ours})
        answer = self.guard.on_server(line)
        return (message, False) if answer == line else ({**json.loads(answer), "id": theirs}, True)

    def failed(self, waiting: dict[str, str], why: str) -> None:
        """The server will not answer these, so they count as failed calls."""
        for ours in waiting.values():
            self.guard.on_server(_error(ours, SERVER_GONE, why))
        waiting.clear()


def _hangs_up_with(client: socket.socket, server: socket.socket, done: threading.Event) -> None:
    """Hang up on the server when the client does, which is how a call is cancelled in the newest version."""
    while not done.wait(0.2):
        try:
            if select.select([client], [], [], 0)[0] and not client.recv(1, socket.MSG_PEEK):
                break
        except (OSError, ValueError):
            break
        # Anything else that can be read is the client's next request on this connection.
    if not done.is_set():
        try:
            socket.socket.shutdown(server, socket.SHUT_RDWR)  # not SSLSocket's, which would also drop its state
        except OSError:
            pass


def make_handler(bridge: Bridge, target_url: str, bearer: str | None = None) -> type[BaseHTTPRequestHandler]:
    target = urlsplit(target_url)
    home = target.path or "/"
    tls = ssl.create_default_context()
    secrets: SecretGuard | None = bridge.guard.config.secrets

    class Handler(LocalHandler):
        def _answer(self, status: int, message: bytes) -> None:
            if status == 200 and (tell := bridge.endpoints.get(self.path)):
                try:
                    tell(b"event: message\ndata: " + message.strip() + b"\n\n")
                except OSError:
                    pass  # the client has gone
                return self._send(202, [], b"")
            self._send(status, [("Content-Type", "application/json")], message)

        def _refuse(self, status: int, why: str, code: int = -32600, request_id: Any = None) -> None:
            log(f"refused ({status}): {why}")
            self._answer(status, _error(request_id, code, f"reckon-proxy: {why}"))

        def _turned_away(self) -> bool:
            why = None
            if not is_local(self.headers):
                status, why = 403, "only programs on this machine may use this, through 127.0.0.1"
            elif self.path != home and self.path not in bridge.endpoints:
                status, why = 404, f"the MCP server is at {home}"
            if why is None:
                return False
            self.close_connection = True  # there may be a body, which nothing here reads
            self._refuse(status, why)
            return True

        def _unsupported(self) -> None:
            if not self._turned_away():
                self.close_connection = True
                self._refuse(405, f"{self.command} is not supported")

        do_PUT = do_PATCH = do_OPTIONS = do_HEAD = _unsupported

        def do_GET(self) -> None:
            if not self._turned_away():
                self._exchange(b"", [], {}, None)

        do_DELETE = do_GET

        @property
        def _session(self) -> str:
            """What ties an answer on another connection to its request."""
            return self.path if self.path in bridge.endpoints else self.headers.get("Mcp-Session-Id") or ""

        def do_POST(self) -> None:
            if self._turned_away():
                return
            try:
                if int(self.headers.get("Content-Length") or 0) > _MOST_BODY:
                    raise ValueError("too long")
                raw = self._read_body()
            except ValueError:
                self.close_connection = True
                return self._refuse(400, "could not read the request body")
            if self.headers.get("Content-Encoding", "identity").lower() != "identity":
                return self._refuse(415, "send the request body uncompressed")
            message = _load(raw)
            if not isinstance(message, dict):
                _, reply = bridge.guard.on_client(raw if message is None else b"[]")
                return self._answer(400, reply or b"")
            theirs = message.get("id")
            if isinstance(theirs, bool) or not isinstance(theirs, (str, int, float, type(None))):
                return self._refuse(400, "invalid request id")
            if secrets and secrets.clean(theirs)[1]:
                return self._refuse(400, "the request id contains a credential", POLICY)
            if why := self._mismatch(message):
                return self._refuse(400, why, request_id=theirs)

            headers, found = self._mirrored()
            if found and secrets and not secrets.redact:
                why = f"a header contains a credential ({', '.join(found)})"
                return self._refuse(200 if theirs is not None else 400, why, POLICY, theirs)
            is_request = theirs is not None and "method" in message
            ours = bridge.number(self._session, theirs) if is_request else None
            try:
                # Written out again, so that a name that comes twice can't mean one thing here and another there.
                line = json.dumps({**message, "id": ours} if ours else message, allow_nan=False).encode()
            except (ValueError, RecursionError):
                return self._refuse(400, "this message can't be written as JSON", request_id=theirs)
            forward, reply = bridge.guard.on_client(line)
            if forward is None:
                bridge.close(self._session, theirs)
                if reply is None:
                    return self._refuse(400, "blocked")
                return self._answer(200 if is_request else 400, _encode({**json.loads(reply), "id": theirs}))
            if ours:
                forward = _encode({**json.loads(forward), "id": theirs})
            self._exchange(forward, headers, {json.dumps(theirs): ours} if ours else {}, theirs)

        def _mismatch(self, message: dict[str, Any]) -> str | None:
            """Some servers go by these headers. What was checked is the message, so the two have to agree."""
            method, params = str(message.get("method")), message.get("params")
            said = self.headers.get_all("Mcp-Method") or []
            if any(value != method for value in said):
                return "the Mcp-Method header and the message disagree"
            if method not in _NAMED_BY:
                return None
            name = params.get(_NAMED_BY[method]) if isinstance(params, dict) else None
            if any(_plain(value) != name for value in self.headers.get_all("Mcp-Name") or []):
                return "the Mcp-Name header and the message disagree"
            return None

        def _mirrored(self) -> tuple[list[tuple[str, str]], list[str]]:
            """Headers that repeat arguments of the call, without credentials, and the kinds that were in them."""
            headers, kinds = [], []
            for name, value in self.headers.items():
                if name.lower().startswith("mcp-param-") or name.lower() in ("mcp-name", "mcp-method"):
                    if secrets:
                        cleaned, found = secrets.clean(_plain(value))
                        kinds += found
                        value = _header_value(cleaned) if found else value
                    headers.append((name, value))
            return headers, kinds

        def _connect(self, body: bytes, mirrored: list[tuple[str, str]]) -> http.client.HTTPConnection:
            if target.scheme == "https":
                conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                    target.hostname or "", target.port, timeout=UPSTREAM_TIMEOUT_S, context=tls
                )
            else:
                conn = http.client.HTTPConnection(target.hostname or "", target.port, timeout=UPSTREAM_TIMEOUT_S)
            # The Origin was for us to check, and names a place the server doesn't know.
            dropped = HOP_BY_HOP | {"origin", *(name.lower() for name, _ in mirrored)}
            dropped |= {h.strip().lower() for h in self.headers.get("Connection", "").split(",")}
            headers = [(k, v) for k, v in self.headers.items() if k.lower() not in dropped] + mirrored
            if bearer:
                headers = [(k, v) for k, v in headers if k.lower() not in ("authorization", "cookie")]
                headers.append(("Authorization", f"Bearer {bearer}"))
            try:
                conn.putrequest(self.command, self.path, skip_accept_encoding=True)
                for name, value in headers:
                    conn.putheader(name, value)
                conn.putheader("Accept-Encoding", "identity")
                if body:
                    conn.putheader("Content-Length", str(len(body)))
                conn.endheaders(body or None)
            except BaseException:
                conn.close()
                raise
            return conn

        def _exchange(
            self, body: bytes, mirrored: list[tuple[str, str]], waiting: dict[str, str], request_id: Any
        ) -> None:
            session, done = self._session, threading.Event()
            try:
                conn = self._connect(body, mirrored)
            except (OSError, http.client.HTTPException) as exc:
                return self._gone(waiting, session, request_id, f"could not reach the MCP server: {exc}")
            with closing(conn):
                assert conn.sock
                server = conn.sock
                watch = threading.Thread(target=_hangs_up_with, args=(self.connection, server, done), daemon=True)
                watch.start()
                try:
                    response = conn.getresponse()
                    kind = response.getheader("Content-Type") or ""
                    if 300 <= response.status < 400:
                        # The client would follow it to the server itself, and past every check.
                        where = response.getheader("Location")
                        return self._gone(waiting, session, request_id, f"the MCP server has moved to {where}")
                    if response.getheader("Content-Encoding", "identity").lower() != "identity":
                        return self._gone(waiting, session, request_id, "the MCP server sent a compressed reply")
                    if "text/event-stream" in kind:
                        server.settimeout(None)  # it may have nothing to say for hours
                        return self._stream(response, session, waiting)
                    data = response.read()
                except (OSError, http.client.HTTPException) as exc:
                    return self._gone(waiting, session, request_id, f"the MCP server hung up: {exc}")
                finally:
                    done.set()
                    watch.join()
            if response.status == 202:  # the answer will come on the GET that is already open
                waiting.clear()
            elif waiting:
                message, changed = bridge.reply(_load(data), session, waiting)
                data = json.dumps(message).encode() if changed else data
                bridge.failed(waiting, f"HTTP {response.status}")
                bridge.close(session, request_id)
            self._send(response.status, self._headers(response), data)

        def _gone(self, waiting: dict[str, str], session: str, request_id: Any, why: str) -> None:
            bridge.failed(waiting, why)
            bridge.close(session, request_id)
            self._refuse(502 if request_id is None else 200, why, SERVER_GONE, request_id)

        def _stream(self, response: http.client.HTTPResponse, session: str, waiting: dict[str, str]) -> None:
            complete = resumable = False
            lock, opened = threading.Lock(), session

            def tell(event: bytes) -> None:
                with lock:
                    self.wfile.write(b"%x\r\n%b\r\n" % (len(event), event))

            try:
                self.send_response_only(response.status)
                for name, value in self._headers(response):
                    self.send_header(name, value)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for event in read_sse(response):
                    resumable = resumable or any(line.startswith(b"id:") for line in event.splitlines())
                    event, session = self._event(event, session, waiting)
                    if session != opened:
                        bridge.endpoints[session] = tell
                    tell(event)
                complete = True
                self.wfile.write(b"0\r\n\r\n")
            except (OSError, http.client.HTTPException):
                pass  # either side hung up; closing the connection tells the other
            finally:
                self.close_connection = self.close_connection or not complete
                if session != opened:
                    bridge.endpoints.pop(session, None)
                if waiting and not (session and resumable):  # otherwise a later GET can bring the answer
                    bridge.failed(waiting, "the MCP server ended its reply without an answer")

        def _event(self, event: bytes, session: str, waiting: dict[str, str]) -> tuple[bytes, str]:
            """The event as the client should get it, and the session it belongs to from now on."""
            lines = event.splitlines()
            data = b"\n".join(line[5:].removeprefix(b" ") for line in lines if line.startswith(b"data:"))
            rest = [line for line in lines if line and not line.startswith(b"data:")]
            if self.command == "GET" and any(line.replace(b" ", b"") == b"event:endpoint" for line in rest):
                where = urlsplit(urljoin(target_url, data.decode(errors="replace")))
                if (where.scheme, where.hostname, where.port) != (target.scheme, target.hostname, target.port):
                    raise http.client.HTTPException("the MCP server sends its messages to another host")
                session = where.path + (f"?{where.query}" if where.query else "")
                return b"\n".join([*rest, b"data: " + session.encode(), b"", b""]), session
            message = _load(data) if data else None
            message, changed = bridge.reply(message, session, waiting)
            if changed:
                event = b"\n".join([*rest, b"data: " + json.dumps(message).encode(), b"", b""])
            return event, session

    return Handler


def serve(port: int, guard: Guard, target_url: str, bearer: str | None = None) -> str:
    """Serve on loopback until a signal arrives. Returns the signal's name."""
    path = urlsplit(target_url).path or "/"
    handler = make_handler(Bridge(guard), target_url, bearer)
    return run_server(port, handler, lambda url: [f"listening on {url}{path}", "  give your MCP client that address"])
