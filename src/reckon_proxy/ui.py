"""A page on this machine that shows the shared ledger as it changes. It only reads.

Names in the ledger come from agents and MCP servers, so the page treats them as text and never as markup, and its
content policy lets nothing run or load except its own script.
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler
from typing import Any
from urllib.parse import parse_qs, urlsplit

from . import __version__, receipt
from .gateway import is_local, run_server
from .ledger import StateDB

POLL_S = 0.5
RECHECK_S = 5.0  # a killed process changes nothing in the file, so look for those now and then


def export(state: StateDB) -> dict[str, Any]:
    """The totals as a receipt, signed if there is a key."""
    body = {
        **state.snapshot(),
        "schema": "reckon-proxy/state-receipt/v1",
        "proxy_version": __version__,
        "exported_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    return receipt.sign(body, os.environ.get(receipt.KEY_ENV))


def make_handler(state: StateDB) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True

        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _head(self, status: int, kind: str, *headers: tuple[str, str]) -> None:
            self.send_response_only(status)
            for name, value in (
                ("Content-Type", kind),
                ("Cache-Control", "no-store"),
                ("X-Content-Type-Options", "nosniff"),
                ("Cross-Origin-Resource-Policy", "same-origin"),
                ("Referrer-Policy", "no-referrer"),
                *headers,
            ):
                self.send_header(name, value)

        def _send(self, status: int, kind: str, body: bytes, *headers: tuple[str, str]) -> None:
            self._head(status, kind, *headers, ("Content-Length", str(len(body))))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, value: Any, *headers: tuple[str, str]) -> None:
            self._send(status, "application/json", json.dumps(value, indent=2).encode() + b"\n", *headers)

        def _refuse_method(self) -> None:
            self.close_connection = True  # there may be a body, which nothing here reads
            self._json(405, {"error": "this only answers GET"}, ("Allow", "GET"))

        do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_HEAD = _refuse_method

        def do_GET(self) -> None:
            if not is_local(self.headers):
                self.close_connection = True
                return self._json(403, {"error": "open this through 127.0.0.1, on this machine"})
            url = urlsplit(self.path)
            try:
                if url.path == "/":
                    self._page()
                elif url.path == "/api/state":
                    self._json(200, state.snapshot())
                elif url.path == "/api/events":
                    self._events(url.query)
                elif url.path == "/api/receipt":
                    name = f"reckon-receipt-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}.json"
                    self._json(200, export(state), ("Content-Disposition", f'attachment; filename="{name}"'))
                else:
                    self._json(404, {"error": "not found"})
            except sqlite3.Error as exc:
                self.close_connection = True
                self._json(503, {"error": f"the state database can't be read: {exc}"})

        def _page(self) -> None:
            nonce = secrets.token_urlsafe(16)
            policy = (
                f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; connect-src 'self'; "
                "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
            )
            page = PAGE.replace("{{nonce}}", nonce).encode()
            self._send(200, "text/html; charset=utf-8", page, ("Content-Security-Policy", policy))

        def _events(self, query: str) -> None:
            """Server-sent events: `ledger` for each ledger event, and `state` for the totals when they change."""
            wanted = self.headers.get("Last-Event-ID") or parse_qs(query).get("after", [""])[0]
            after = int(wanted) if wanted.isascii() and wanted.isdigit() and len(wanted) < 19 else -1
            self.close_connection = True
            self._head(200, "text/event-stream; charset=utf-8", ("Connection", "close"))
            self.end_headers()
            shown, checked, version = "", 0.0, -1
            while True:
                now = time.monotonic()
                if now - checked >= RECHECK_S:
                    state.recover()
                    checked = now
                    self.wfile.write(b": still here\n\n")  # fails once the page is closed, which ends this thread
                events = state.events(after)
                after = events[-1]["id"] if events else max(after, 0)
                out = [f"id: {e['id']}\nevent: ledger\ndata: {json.dumps(e)}\n\n" for e in events]
                if (current := state.version()) != version or checked == now:
                    version = current
                    totals = json.dumps(state.snapshot())
                    if totals != shown:
                        out.append(f"event: state\ndata: {totals}\n\n")
                        shown = totals
                if out:
                    self.wfile.write("".join(out).encode())
                self.wfile.flush()
                time.sleep(POLL_S)

    return Handler


def serve(port: int, state: StateDB) -> str:
    return run_server(port, make_handler(state), lambda url: [f"control plane for {state.path}: {url}"])


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>reckon-proxy</title>
<style nonce="{{nonce}}">
:root {
  color-scheme: dark;
  --ground: #14171a; --raised: #1b1f23; --line: #2c3237; --text: #e4e7e9; --quiet: #98a2a9;
  --spent: #5fb3a1; --held: #d9a441; --stop: #ec7a6b;
  --mono: ui-monospace, "SF Mono", Menlo, Consolas, monospace;
}
* { box-sizing: border-box; }
body {
  margin: 0; background: var(--ground); color: var(--text);
  font: 14px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif;
}
main { max-width: 1240px; margin: 0 auto; padding: 24px 28px 48px; }
header { display: flex; align-items: center; gap: 12px; margin-bottom: 28px; }
h1 { font-size: 15px; font-weight: 600; margin: 0; }
#link { color: var(--quiet); font-size: 13px; margin-right: auto; }
#link::before {
  content: ""; display: inline-block; width: 7px; height: 7px; border-radius: 50%;
  background: var(--stop); margin-right: 7px;
}
#link.live::before { background: var(--spent); }
a.button {
  color: var(--text); text-decoration: none; border: 1px solid var(--line); border-radius: 6px;
  padding: 6px 12px; background: var(--raised); font-size: 13px;
}
a.button:hover { border-color: var(--quiet); }
a.button:focus-visible { outline: 2px solid var(--spent); outline-offset: 2px; }
#total { font-size: 40px; line-height: 1.1; font-weight: 600; font-variant-numeric: tabular-nums; }
#total small { font-size: 17px; font-weight: 400; color: var(--quiet); }
.gauge {
  display: flex; height: 14px; margin: 16px 0 10px; background: var(--raised);
  border: 1px solid var(--line); border-radius: 4px; overflow: hidden;
}
.gauge div { width: 0; transition: width .3s; }
#bar-spent { background: var(--spent); }
#bar-held { background: var(--held); }
.legend { display: flex; flex-wrap: wrap; gap: 4px 22px; color: var(--quiet); font-size: 13px; }
.legend b { color: var(--text); font-weight: 500; font-variant-numeric: tabular-nums; }
.key { display: inline-block; width: 9px; height: 9px; border-radius: 2px; margin-right: 6px; }
.key.spent { background: var(--spent); }
.key.held { background: var(--held); }
#stops {
  display: flex; flex-wrap: wrap; gap: 8px 28px; margin: 24px 0 28px; padding: 14px 0;
  border: solid var(--line); border-width: 1px 0;
}
#stops div { color: var(--quiet); font-size: 13px; }
#stops b {
  color: var(--text); font-size: 17px; font-weight: 600; margin-right: 6px; font-variant-numeric: tabular-nums;
}
#stops .hit b { color: var(--stop); }
.columns { display: grid; grid-template-columns: minmax(0, 11fr) minmax(0, 9fr); gap: 36px; }
@media (max-width: 860px) { .columns { grid-template-columns: minmax(0, 1fr); } main { padding: 18px 16px 36px; } }
@media (prefers-reduced-motion: reduce) { .gauge div { transition: none; } }
h2 { font-size: 13px; font-weight: 600; margin: 0 0 8px; }
section + section { margin-top: 28px; }
table { width: 100%; border-collapse: collapse; font-size: 13px; table-layout: fixed; }
th { text-align: left; font-weight: 400; color: var(--quiet); padding: 4px 8px 6px 0; }
td { padding: 6px 8px 6px 0; border-top: 1px solid var(--line); overflow-wrap: anywhere; vertical-align: top; }
.n { text-align: right; font-variant-numeric: tabular-nums; }
th.n:last-child, td.n:last-child { padding-right: 0; }
td.name { font-family: var(--mono); font-size: 12px; }
td.quiet { color: var(--quiet); font-variant-numeric: tabular-nums; }
tr.stop .what { color: var(--stop); }
tr.warn .what { color: var(--held); }
.w-time { width: 74px; } .w-cost { width: 78px; } .w-count { width: 56px; } .w-what { width: 34%; }
.empty { color: var(--quiet); padding: 10px 0; border-top: 1px solid var(--line); }
</style>
</head>
<body>
<main>
<header>
  <h1>reckon-proxy</h1>
  <span id="link" role="status">Connecting</span>
  <a class="button" href="/api/receipt" download>Export receipt</a>
</header>
<div id="total">$0.00</div>
<div class="gauge" id="gauge" role="meter" aria-label="Budget used" aria-valuemin="0" aria-valuemax="100">
  <div id="bar-spent"></div><div id="bar-held"></div>
</div>
<div class="legend">
  <span><i class="key spent"></i>Spent <b id="spent"></b></span>
  <span><i class="key held"></i>On hold <b id="held"></b></span>
  <span id="routing" title="The same tokens at the prices of the models asked for, less what they cost" hidden>
    Saved by routing <b id="saved"></b></span>
  <span>Left <b id="left"></b></span>
  <span>Running <b id="running"></b></span>
</div>
<div id="stops"></div>
<div class="columns">
  <section>
    <h2>Events</h2>
    <table>
      <thead><tr>
        <th class="w-time">Time</th><th class="w-what">What</th><th>Model or tool</th><th class="n w-cost">Cost</th>
      </tr></thead>
      <tbody id="events"></tbody>
    </table>
    <div class="empty" id="no-events">Nothing yet. Start wrap or gateway with this --state-db.</div>
  </section>
  <div>
    <section><h2>Models</h2><div id="models"></div></section>
    <section><h2>MCP tools</h2><div id="tools"></div></section>
  </div>
</div>
</main>
<script nonce="{{nonce}}">
"use strict";
const $ = id => document.getElementById(id);
const usd = v => (v < 0 ? "-$" : "$") + Math.abs(v).toFixed(Math.abs(v) >= 1 || v === 0 ? 2 : 4);
const KINDS = {
  model_call: ["Model call"], model_step: ["Hidden model step"], tool_call: ["Tool call"],
  tool_failed: ["Tool failed"], recovered: ["Counted after a crash", "warn"], correction: ["Correction"],
  budget_set: ["Budget set"], loop_warning: ["Loop warning", "warn"], loop_block: ["Loop blocked", "stop"],
  secret_block: ["Secret blocked", "stop"], secret_redacted: ["Secret masked", "warn"],
  code_block: ["Unsafe code blocked", "stop"],
  verify_block: ["Failed in a worktree", "stop"], untested_warning: ["Change not tested", "warn"],
  policy_block: ["Policy blocked", "stop"],
  routed: ["Sent to a cheaper model"], route_escalated: ["Back to the model asked for", "warn"],
  route_fallback: ["Cheaper model failed", "warn"],
  budget_block: ["Over budget", "stop"], unpriced_block: ["No price, blocked", "stop"],
};
const STOPS = [["budget_block", "over budget"], ["loop_warning", "loop warnings"], ["loop_block", "loops blocked"],
  ["secret_block", "secrets blocked"], ["secret_redacted", "secrets masked"], ["code_block", "unsafe code blocked"],
  ["verify_block", "failed changes blocked"], ["untested_warning", "changes not tested"],
  ["policy_block", "policy blocks"]];

function el(tag, text, cls) {
  const e = document.createElement(tag);
  if (text !== undefined) e.textContent = text;
  if (cls) e.className = cls;
  return e;
}

function detail(e) {
  const d = e.details;
  if (e.kind === "budget_set") return usd(d.budget_usd);
  if (d.asked_for) return `${e.name} for ${d.asked_for}: ${d.why}`;
  if (d.was) return `${e.name}, was ${d.was}: ${d.why}`;
  if (d.to) return `${e.name} ${d.why}, now ${d.to}`;
  if (d.tool) return `${d.tool}, ${d.identical_failures} times`;
  if (d.identical_failures) return `${e.name}, ${d.identical_failures} times`;
  if (d.kinds) return `${e.name}: ${d.kinds.join(", ")}`;
  if (d.input_tokens !== undefined)
    return `${e.name}, ${d.input_tokens.toLocaleString()} in, ${d.output_tokens.toLocaleString()} out` +
      (d.estimated ? " (estimated)" : "") + (d.routed_from ? `, saved about ${usd(d.saved_usd)}` : "");
  return e.name;
}

let last = 0;
function addEvent(e) {
  if (e.id <= last) return;
  last = e.id;
  const [label, tone] = KINDS[e.kind] || [e.kind];
  const row = el("tr", undefined, tone);
  row.append(
    el("td", new Date(e.at * 1000).toLocaleTimeString([], {hour12: false}), "quiet"), el("td", label, "what"),
    el("td", detail(e), "name"), el("td", e.cost_usd ? usd(e.cost_usd) : "", "n"));
  $("events").prepend(row);
  while ($("events").rows.length > 200) $("events").lastChild.remove();
  $("no-events").hidden = true;
}

function breakdown(id, rows, none) {
  if (!rows.length) return $(id).replaceChildren(el("div", none, "empty"));
  const table = el("table"), head = el("tr"), body = el("tbody"), thead = el("thead");
  head.append(el("th", "Name"), el("th", "Calls", "n w-count"), el("th", "Failed", "n w-count"),
    el("th", "Blocked", "n w-count"), el("th", "Cost", "n w-cost"));
  thead.append(head);
  for (const r of rows) {
    const row = el("tr");
    row.append(el("td", r.name, "name"), el("td", r.calls, "n"), el("td", r.failed, "n"), el("td", r.blocked, "n"),
      el("td", usd(r.cost_usd), "n"));
    body.append(row);
  }
  table.append(thead, body);
  $(id).replaceChildren(table);
}

function show(s) {
  const used = s.spent_usd + s.reserved_usd, cap = s.budget_usd;
  $("total").replaceChildren(usd(used), el("small", cap === null ? " used, no budget set" : ` of ${usd(cap)}`));
  const scale = Math.max(cap ?? used, used) || 1;
  $("bar-spent").style.width = 100 * s.spent_usd / scale + "%";
  $("bar-held").style.width = 100 * s.reserved_usd / scale + "%";
  $("gauge").setAttribute("aria-valuenow", Math.round(100 * used / scale));
  $("spent").textContent = usd(s.spent_usd);
  $("held").textContent = usd(s.reserved_usd);
  $("routing").hidden = !s.routing.requests;
  $("saved").textContent = `about ${usd(s.routing.saved_usd)}`;
  $("left").textContent = cap === null ? "no limit" : usd(Math.max(0, cap - used));
  const count = kind => s.sessions.filter(x => x.kind === kind).length;
  $("running").textContent = `${count("gateway")} gateway, ${count("wrap")} wrap`;
  $("stops").replaceChildren(...STOPS.map(([kind, label]) => {
    const n = s.events[kind] || 0, item = el("div", undefined, n ? "hit" : "");
    item.append(el("b", n), label);
    return item;
  }));
  breakdown("models", s.models, "No model calls yet.");
  breakdown("tools", s.tools, "No tool calls yet.");
}

const source = new EventSource("/api/events");
const status = (text, live) => { $("link").textContent = text; $("link").className = live ? "live" : ""; };
source.onopen = () => status("Live", true);
source.onerror = () => status("Not connected, trying again", false);
source.addEventListener("ledger", m => addEvent(JSON.parse(m.data)));
source.addEventListener("state", m => show(JSON.parse(m.data)));
</script>
</body>
</html>
"""
