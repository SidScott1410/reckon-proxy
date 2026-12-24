"""An MCP server over HTTP, on loopback, in the three versions of the transport that are in use."""

import json
import queue
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class HttpMcp:
    def __init__(self):
        self.requests: list[dict] = []
        self.stream = False  # answer a POST with events
        self.version = "new"  # or "sessions", or "first"
        self.cut = ""  # "ids": end the reply early and finish it on a GET. "short": just end it
        self.status = 200
        self.headers: dict[str, str] = {}
        self.stall = threading.Event()
        self.hung_up = threading.Event()
        self.endpoint = "/messages?sessionId=s1"
        self.later: queue.SimpleQueue = queue.SimpleQueue()  # what a GET delivers
        mock = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def note(self, body):
                mock.requests.append({"method": self.command, "path": self.path, "headers": dict(self.headers),
                                      "body": body})  # fmt: skip

            def start(self, status, **headers):
                self.send_response(status)
                for name, value in {**headers, **mock.headers}.items():
                    self.send_header(name.replace("_", "-"), value)

            def reply(self, status, body=b"", **headers):
                self.start(status, Content_Length=str(len(body)), **headers)
                self.end_headers()
                self.wfile.write(body)

            def events(self):
                self.start(200, Content_Type="text/event-stream", Transfer_Encoding="chunked")
                self.end_headers()

            def event(self, data, *fields):
                text = data if isinstance(data, str) else json.dumps(data)
                raw = "".join(f"{f}\n" for f in (*fields, f"data: {text}", "")).encode()
                self.wfile.write(b"%x\r\n%b\r\n" % (len(raw), raw))

            def do_DELETE(self):
                self.note(None)
                self.reply(200)

            def do_GET(self):
                self.note(None)
                if mock.version == "new":
                    return self.reply(405)
                self.events()
                if mock.version == "first":
                    self.event(mock.endpoint, "event: endpoint")
                while (message := mock.later.get()) is not None:
                    self.event(message, "event: message")
                self.wfile.write(b"0\r\n\r\n")

            def do_POST(self):
                message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                self.note(message)
                if mock.status != 200:
                    return self.reply(mock.status, b"no")
                if "id" not in message or "method" not in message:
                    return self.reply(202)
                answer = {"jsonrpc": "2.0", "id": message["id"], **self.work(message)}
                if mock.version == "first":
                    self.reply(202, b"Accepted")
                    return mock.later.put(answer)
                if not mock.stream:
                    session = {"Mcp_Session_Id": "s1"} if mock.version == "sessions" else {}
                    return self.reply(200, json.dumps(answer).encode(), Content_Type="application/json", **session)
                self.events()
                fields = ("id: 7", "event: message") if mock.cut == "ids" else ("event: message",)
                self.event({"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progress": 1}}, *fields)
                if mock.stall.is_set():
                    if not self.connection.recv(1):  # blocks until the other side hangs up
                        mock.hung_up.set()
                    return
                if mock.cut == "ids":
                    mock.later.put(answer)
                elif not mock.cut:
                    self.event(answer, *fields)
                self.wfile.write(b"0\r\n\r\n")

            def work(self, message):
                params = message.get("params") or {}
                if message["method"] != "tools/call":
                    return {"result": {"tools": []}}
                failed = params["name"] == "fail"
                text = "boom" if failed else json.dumps(params.get("arguments"))
                error = {"isError": True} if failed else {}
                return {"result": {"content": [{"type": "text", "text": text}], **error}}

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.handle_error = lambda *args: None
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def close(self):
        self.later.put(None)
        self.server.shutdown()
        self.server.server_close()
