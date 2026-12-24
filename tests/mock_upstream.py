"""A stand-in for the Anthropic, OpenAI and Gemini APIs, on loopback. It records what it was sent."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CLAUDE_USAGE = {
    "input_tokens": 1000,
    "cache_creation_input_tokens": 3000,
    "cache_creation": {"ephemeral_5m_input_tokens": 1000, "ephemeral_1h_input_tokens": 2000},
    "cache_read_input_tokens": 50_000,
}
RESPONSES_USAGE = {
    "input_tokens": 10_000, "input_tokens_details": {"cached_tokens": 6000, "cache_write_tokens": 2000},
    "output_tokens": 500, "output_tokens_details": {"reasoning_tokens": 300}, "total_tokens": 10_500,
}  # fmt: skip
GPT_USAGE = {"prompt_tokens": 10_000, "completion_tokens": 500, "prompt_tokens_details": {"cached_tokens": 8000}}
GEMINI_USAGE = {
    "promptTokenCount": 10_000, "cachedContentTokenCount": 6000, "candidatesTokenCount": 300,
    "thoughtsTokenCount": 200, "totalTokenCount": 10_500, "serviceTier": "standard",
}  # fmt: skip


class Upstream:
    def __init__(self):
        self.requests: list[dict] = []
        self.usage: dict = {}  # merged into the usage of the next replies
        self.item: dict | None = None  # an output item the Responses API streams but leaves out of the final reply
        self.extra: dict = {}  # merged into the next Responses API replies
        self.status = 200
        self.failing: dict[str, int] = {}  # by model, a status to answer with. 0 hangs up, -1 breaks off a stream
        self.stall = threading.Event()  # when set, streams stop after their first text and wait
        upstream = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                upstream.requests.append({"path": self.path, "headers": dict(self.headers), "body": None})
                self.reply({"data": []})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                upstream.requests.append({"path": self.path, "headers": dict(self.headers), "body": body})
                model = body.get("model") or self.path.rpartition("/")[2].partition(":")[0]
                status = upstream.failing.get(model, upstream.status)
                if status == 0:  # hang up without answering
                    self.close_connection = True
                    return
                if status == -1:
                    self.start_stream()
                    self.raw(b'data: {"type": "ping"}\n\n')
                    self.close_connection = True
                    return
                if status != 200:
                    return self.reply({"type": "error", "error": {"type": "overloaded_error"}}, status)
                if "count_tokens" in self.path:
                    return self.reply({"input_tokens": 7})
                if ":countTokens" in self.path:
                    return self.reply({"totalTokens": 7})
                if ":generateContent" in self.path or ":streamGenerateContent" in self.path:
                    return self.gemini_reply()
                claude = self.path.startswith("/v1/messages")
                if self.path.startswith("/v1/responses"):
                    return self.responses_reply(body)
                if body.get("stream"):
                    return self.claude_stream(body) if claude else self.gpt_stream(body)
                if claude:
                    usage = {**CLAUDE_USAGE, "output_tokens": 200, **upstream.usage}
                    self.reply({"type": "message", "model": body["model"], "content": [], "usage": usage})
                else:
                    self.reply({"model": body["model"], "choices": [], "usage": {**GPT_USAGE, **upstream.usage},
                                "service_tier": body.get("service_tier", "default")})

            def reply(self, body, status=200):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("request-id", "req_mock")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def start_stream(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()

            def raw(self, data: bytes):
                # split mid-event, as a network would
                for part in (data[:9], data[9:]):
                    if part:
                        self.wfile.write(b"%x\r\n%b\r\n" % (len(part), part))

            def claude_stream(self, body):
                self.start_stream()
                start = {**CLAUDE_USAGE, "output_tokens": 1, **upstream.usage}
                events = [
                    {"type": "message_start", "message": {"model": body["model"], "usage": start}},
                    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                    {"type": "ping"},
                    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "h" * 400}},
                    {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 200}},
                    {"type": "message_stop"},
                ]
                for event in events:
                    if event["type"] == "message_delta":
                        self.wait()
                    self.raw(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
                self.wfile.write(b"0\r\n\r\n")

            def gpt_stream(self, body):
                self.start_stream()
                with_usage = (body.get("stream_options") or {}).get("include_usage")
                extra = {"usage": None} if with_usage else {}
                chunks = [{"choices": [{"index": 0, "delta": {"content": "h" * 400}}], **extra}]
                if with_usage:
                    chunks.append({"choices": [], "usage": {**GPT_USAGE, **upstream.usage}})
                for i, chunk in enumerate(chunks):
                    if i:
                        self.wait()
                    self.raw(f"data: {json.dumps(chunk)}\n\n".encode())
                self.raw(b"data: [DONE]\n\n")
                self.wfile.write(b"0\r\n\r\n")

            def responses_reply(self, body):
                usage = {**RESPONSES_USAGE, **upstream.usage}
                done = {"object": "response", "model": body["model"], "status": "completed", "output": [],
                        "service_tier": "default", "usage": usage, **upstream.extra}  # fmt: skip
                if not body.get("stream"):
                    return self.reply(done)
                self.start_stream()
                events = [
                    {"type": "response.created", "response": {**done, "usage": None, "service_tier": "auto"}},
                    {"type": "response.output_text.delta", "delta": "h" * 400},
                    {"type": f"response.{done['status']}", "response": done},
                ]
                if upstream.item:
                    events.insert(1, {"type": "response.output_item.done", "item": upstream.item})
                for i, event in enumerate(events):
                    if i == len(events) - 1:
                        self.wait()
                    self.raw(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
                self.wfile.write(b"0\r\n\r\n")

            def gemini_reply(self):
                def piece(usage, **candidate):
                    content = {"role": "model", "parts": [{"text": "h" * 400}]}
                    return {"candidates": [{"content": content, **candidate}], "usageMetadata": usage, **upstream.extra}

                usage = {**GEMINI_USAGE, **upstream.usage}
                if ":generateContent" in self.path:
                    return self.reply(piece(usage, finishReason="STOP"))
                early = {k: v for k, v in usage.items() if k in ("promptTokenCount", "cachedContentTokenCount")}
                pieces = [piece(early), piece(usage, finishReason="STOP")]
                sse = "alt=sse" in self.path
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream" if sse else "application/json; charset=UTF-8")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for i, data in enumerate(pieces):
                    if i:
                        self.wait()
                    if sse:
                        self.raw(f"data: {json.dumps(data)}\r\n\r\n".encode())
                    else:  # one array, pretty-printed, that is sent bit by bit
                        self.raw((",\r\n" if i else "[").encode() + json.dumps(data, indent=2).encode() + b"\n")
                if not sse:
                    self.raw(b"]\r\n\r\n")
                self.wfile.write(b"0\r\n\r\n")

            def wait(self):
                deadline = time.monotonic() + 10
                while upstream.stall.is_set() and time.monotonic() < deadline:
                    time.sleep(0.01)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.handle_error = lambda *args: None  # clients hang up on purpose in these tests
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def close(self):
        self.stall.clear()
        self.server.shutdown()
        self.server.server_close()
