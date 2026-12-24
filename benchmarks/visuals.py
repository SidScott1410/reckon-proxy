"""Draw the README's images from the numbers in benchmarks/results, so that they can't drift apart.

    python benchmarks/visuals.py          # writes assets/*.svg, and social-preview.png if Chrome is installed
"""

import json
import re
import shutil
import subprocess
import tempfile
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
CANVAS, CARD, INNER, LINE = "#0d1117", "#161b22", "#21262d", "#30363d"
TEXT, QUIET, ACCENT, STOP = "#e6edf3", "#9da7b1", "#257de0", "#f0883e"
SANS = "-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif"
MONO = "ui-monospace,SFMono-Regular,Menlo,Consolas,'Liberation Mono',monospace"

NAME = "reckon-proxy"
TITLE = "Transport-Level Economic Control Plane for AI Agents"
RECKON_MCP = ("v0.7.0", "924")  # its own repo's version and test count, for the diagram of both tools
TAGLINE = "Enforce hard budgets. Break tool loops. Vault API keys. Block leaked secrets."


def load(name):
    return json.loads((ROOT / f"benchmarks/results/{name}.json").read_text())


def text(x, y, value, size=16, fill=TEXT, weight=400, anchor="start", mono=False):
    font = f' font-family="{MONO}"' if mono else ""
    return (
        f'<text x="{x:g}" y="{y:g}" font-size="{size}" fill="{fill}" font-weight="{weight}" '
        f'text-anchor="{anchor}"{font}>{escape(str(value))}</text>'
    )


def rect(x, y, w, h, fill=CARD, stroke=LINE, rx=14):
    edge = f' stroke="{stroke}"' if stroke else ""
    return f'<rect x="{x:g}" y="{y:g}" width="{w:g}" height="{h:g}" rx="{rx}" fill="{fill}"{edge}/>'


def line(x1, y1, x2, y2, stroke=LINE, width=1, extra=""):
    return f'<path d="M{x1:g} {y1:g}L{x2:g} {y2:g}" stroke="{stroke}" stroke-width="{width}" {extra}/>'


def svg(width, height, label, *parts, corner=18):
    label = escape(label, quote=True)
    return "\n".join([
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}" '
        f'role="img" aria-label="{label}" font-family="{SANS}">',
        f"<title>{label}</title>",
        f'<defs><marker id="a" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" '
        f'orient="auto-start-reverse"><path d="M0 0L10 5L0 10z" fill="{ACCENT}"/></marker></defs>',
        rect(0, 0, width, height, CANVAS, None, corner), *parts, "</svg>\n",
    ])  # fmt: skip


def mark(x, y, scale=1.0):
    """The opened loop with a needle, as on reckon-mcp."""
    return (
        f'<g transform="translate({x} {y}) scale({scale})" fill="none" stroke-width="14.88" stroke-linecap="round">'
        f'<path d="M58.26 -21.21A62 62 0 1 1 16.05 -59.89" stroke="{TEXT}"/>'
        f'<path d="M0 0L51.59 -55.32" stroke="{ACCENT}"/><circle r="12.4" fill="{ACCENT}"/></g>'
    )


def hero():
    return svg(
        1200, 260, f"{NAME}: {TITLE}. {TAGLINE}", mark(130, 134), text(240, 104, NAME, 64, weight=700),
        text(240, 150, TITLE, 27), text(240, 190, TAGLINE, 20, QUIET),
    )  # fmt: skip


def metrics(measured, fuzz, broken, tests):
    race, charge = measured["race"], measured["charge"]
    assert race["calls_per_race"] == [142] and race["races_over_cap"] == 0
    assert fuzz["crashes"] == 0 and fuzz["parts_with_holds_left"] == 0
    return [
        ("Shared budget ledger", f"{charge['median_ms']:.2f} ms", "per atomic SQLite charge",
         [(f"Calls, {race['processes']} processes", str(race["calls_per_race"][0])),
          ("Spent, $1.00 cap", f"${race['highest_total_usd']:.3f}")],
         [f"{race['races']} races, none over the cap.", f"Median of {charge['charges']:,} charges,",
          f"{charge['p99_ms']:.2f} ms at p99. {measured['machine']['cpu']}."]),
        ("Malformed input", f"{fuzz['cases']:,}", "fuzz cases",
         [("Crashes", str(fuzz["crashes"])), ("Budget holds left behind", str(fuzz["parts_with_holds_left"]))],
         ["Requests, provider replies,", "streams and tool calls,", "from a fixed seed."]),
        ("Deliberate regressions", f"{broken['caught']}/{broken['injected']}", "caught by the tests",
         [("Tests", str(tests)), ("Python", "3.11 to 3.14")],
         ["Budget, routing, secret, policy", "and HTTP code, broken one", "piece at a time."]),
        ("Runtime dependencies", "0", "to install or audit",
         [("MCP servers", "stdio, HTTP"), ("Model APIs", "HTTP and SSE")],
         ["Python 3.11 or newer, and its", "standard library: sqlite3, ast,", "http.server, hmac."]),
    ]  # fmt: skip


def benchmark_card(cards, version):
    label = f"{NAME} {version} benchmark card. " + " ".join(f"{c[0]}: {c[1]} {c[2]}." for c in cards)
    parts = [
        text(40, 68, NAME, 38, weight=700), rect(290, 40, 72, 34, ACCENT, None, 17),
        text(326, 63, version, 18, "#ffffff", 600, "middle"),
        text(40, 106, "Measured on local mocks, with no paid API calls", 22, QUIET),
    ]  # fmt: skip
    for i, (title, value, unit, rows, notes) in enumerate(cards):
        x = 40 + 284 * i
        parts += [
            rect(x, 140, 268, 400), text(x + 20, 176, title, 18, QUIET, 600),
            text(x + 20, 242, value, 48, weight=700, mono=True), text(x + 20, 276, unit, 17),
        ]  # fmt: skip
        for j, (name, number) in enumerate(rows):
            y = 326 + 48 * j
            parts.append(text(x + 20, y, name, 16, QUIET))
            parts.append(text(x + 248, y, number, 16, weight=600, anchor="end", mono=True))
            parts.append(line(x + 20, y + 16, x + 248, y + 16))
        parts += [text(x + 20, 446 + 24 * j, note, 16, QUIET) for j, note in enumerate(notes)]
    rerun = "Rerun every number: python benchmarks/measure.py, fuzz.py and regressions.py"
    parts.append(text(40, 574, rerun, 16, QUIET))
    return svg(1200, 600, label, *parts)


def architecture():
    def column(x, title, cards):
        out = [rect(x, 206, 340, 360), text(x + 20, 238, title, 19, weight=700, mono=True)]
        for i, (name, detail, mono) in enumerate(cards):
            y = 256 + 76 * i
            out += [rect(x + 20, y, 300, 62, INNER, LINE, 10), text(x + 36, y + 26, name, 18, weight=600, mono=mono)]
            out.append(text(x + 36, y + 48, detail, 15, QUIET))
        return out

    def arrow(x1, y1, x2, y2, both=False):
        start = ' marker-start="url(#a)"' if both else ""
        return line(x1, y1, x2, y2, ACCENT, 2, f'marker-end="url(#a)"{start}')

    parts = [
        text(40, 48, "One control plane on two wires", 26, weight=700),
        rect(40, 72, 1120, 60, ACCENT, None, 10),
        text(600, 110, "Your agents: Claude Code, Codex CLI, any MCP client or SDK", 22, "#ffffff", 700, "middle"),
        *column(40, "wrap and wrap-http", [
            ("Secrets", "block or mask before forwarding", False),
            ("Policy", "tools, paths, AST checks on code", False),
            ("Loops", "warn or stop on repeated failures", False),
            ("Budget", "charged as each call goes out", False),
        ]),
        *column(430, "--state-db", [
            ("SQLite WAL ledger", "one cap, one lock per decision", False),
            ("Append-only events", "names and costs, never content", False),
            ("reckon-proxy status", "read or change the budget", True),
            ("reckon-proxy ui", "live page on 127.0.0.1:4811", True),
        ]),
        *column(820, "gateway", [
            ("Three model APIs", "Anthropic, OpenAI, Google Gemini", False),
            ("Secrets and loops", "the whole conversation is checked", False),
            ("Budget and routing", "held first; easy tasks go cheaper", False),
            ("--upstream-key-env", "swaps a dummy key for the real one", True),
        ]),
        arrow(210, 134, 210, 202), text(224, 174, "tool calls, over stdio or HTTP", 15, QUIET),
        arrow(990, 134, 990, 202), text(976, 174, "model calls, HTTP and SSE", 15, QUIET, anchor="end"),
        arrow(384, 400, 426, 400, True), arrow(774, 400, 816, 400, True),
        arrow(210, 568, 210, 626), text(224, 602, "allowed calls only", 15, QUIET),
        arrow(990, 568, 990, 626), text(976, 602, "allowed calls only", 15, QUIET, anchor="end"),
        arrow(600, 568, 600, 626),
        rect(40, 630, 340, 76), text(210, 662, "Your MCP server", 18, weight=600, anchor="middle"),
        text(210, 686, "a local process, or a remote URL", 15, QUIET, anchor="middle"),
        rect(430, 630, 340, 76), text(600, 662, "Receipt", 18, weight=600, anchor="middle"),
        text(600, 686, "JSON, signed with your key if you set one", 15, QUIET, anchor="middle"),
        rect(820, 630, 340, 76), text(990, 662, "Anthropic, OpenAI and Google", 18, weight=600, anchor="middle"),
        text(990, 686, "called directly, over TLS", 15, QUIET, anchor="middle"),
    ]  # fmt: skip
    label = (
        "Architecture. Agents send tool calls through wrap or wrap-http, and model calls through gateway. "
        "Both check every call and share one SQLite ledger, which status and a local page read. Only allowed calls "
        "reach the MCP server or the provider."
    )
    return svg(1200, 746, label, *parts)


def two_tier(tiers):
    """Both reckon tools as one system. `tiers` is the (version, tests) pair of reckon-mcp, then of reckon-proxy."""

    def arrow(x, y1, y2, label):
        return line(x, y1, x, y2, ACCENT, 2, 'marker-end="url(#a)"') + text(x + 14, (y1 + y2) / 2 + 5, label, 16, QUIET)

    def tier(x, title, summary, build, cards):
        out = [rect(x, 160, 530, 346), text(x + 24, 196, title, 22, weight=700), text(x + 24, 224, summary, 16, QUIET),
               text(x + 506, 196, f"{build[0]} · {build[1]} tests", 15, QUIET, anchor="end")]  # fmt: skip
        for i, (name, detail) in enumerate(cards):
            left, top = x + 24 + 246 * (i % 2), 242 + 82 * (i // 2)
            out += [rect(left, top, 236, 70, INNER, LINE, 10), text(left + 14, top + 29, name, 18, weight=600),
                    text(left + 14, top + 52, detail, 15, QUIET)]  # fmt: skip
        return out

    def target(x, title, detail):
        return [rect(x, 560, 530, 72), text(x + 265, 591, title, 18, weight=600, anchor="middle"),
                text(x + 265, 615, detail, 15, QUIET, anchor="middle")]  # fmt: skip

    parts = [
        text(40, 46, "One runtime, two tiers: a signal the agent can use, and a limit it can't argue with", 24,
             weight=700),
        rect(40, 68, 1120, 48, ACCENT, None, 10),
        text(600, 99, "Autonomous agent", 20, "#ffffff", 700, "middle"),
        arrow(200, 120, 156, "every tool call"), arrow(400, 156, 120, "brief, or stop"),
        arrow(770, 120, 156, "tool and model calls"), arrow(1030, 156, 120, "refusal"),
        *tier(40, "Tier 1: reckon-mcp", "In the loop of Claude Code. Works by informing the model.", tiers[0], [
            ("Outcome ledger", "useful work or loop waste"), ("Circuit breaker", "third identical failure"),
            ("Repo memory", "past traps become rules"), ("Verified delegation", "checked by your command"),
            ("Security gate", "path, pattern, AST layers"), ("Reachability gate", "is the new code used?"),
        ]),
        *tier(630, "Tier 2: reckon-proxy", "On the wire. Holds without the model's cooperation.", tiers[1], [
            ("Atomic budget", "hold, send, then settle"), ("Loop refusal", "identical failures stop"),
            ("Credential vault", "the agent holds a dummy"), ("Secret and AST checks", "before a call is sent"),
            ("Worktree check", "tried in a throwaway copy"), ("Routing", "never to a dearer model"),
        ]),
        arrow(305, 510, 556, "bounded tasks"), arrow(895, 510, 556, "allowed calls only"),
        *target(40, "Haiku or Sonnet worker", "turn, cost and time caps"),
        *target(630, "MCP servers and model APIs", "Anthropic, OpenAI, Gemini"),
        text(40, 666, "Each tier runs on its own, and they work together. Tier 1 reads session transcripts; "
             "tier 2 keeps a SQLite ledger.", 16, QUIET),
    ]  # fmt: skip
    label = (
        "Two-tier architecture. Tier 1, reckon-mcp, watches every tool call from inside the session and answers with a "
        "brief or a stop: outcome ledger, circuit breaker, repo memory, verified delegation, security gate, "
        "reachability gate. Tier 2, reckon-proxy, stands between the agent and its MCP servers and model APIs and "
        "refuses calls that break a rule: atomic budget, loop refusal, credential vault, secret and AST checks, "
        "worktree check, routing."
    )
    return svg(1200, 690, label, *parts)


def evidence(measured):
    race, points = measured["race"], measured["race"]["plotted_race"]
    span = points[-1][0] * 1.02
    left, right, top, bottom = 100, 650, 170, 440

    def x(ms):
        return left + (right - left) * ms / span

    def y(usd):
        return bottom - (bottom - top) * usd / 1.1

    spenders = len({p[1] for p in points})
    parts = [
        text(40, 54, "The cap holds, the cost is small, and refused means refused", 28, weight=700),
        text(40, 84, "Plotted from benchmarks/results, which the scripts in the repo regenerate.", 18, QUIET),
        text(40, 130, f"{race['processes']} processes race for $1.00", 20, weight=600),
        text(40, 154, f"Total spent after each of {len(points)} calls at $0.007", 16, QUIET),
    ]  # fmt: skip
    for usd in (0, 0.25, 0.5, 0.75):
        parts.append(line(left, y(usd), right, y(usd)))
        parts.append(text(left - 10, y(usd) + 5, f"${usd:.2f}", 15, QUIET, anchor="end"))
    parts += [line(left, y(1), right, y(1), STOP, 2, 'stroke-dasharray="6 5"'),
              text(left - 10, y(1) + 5, "$1.00", 15, STOP, 600, "end"),
              text(left, y(1) - 9, "Cap", 15, STOP, 600)]  # fmt: skip
    total, path = 0, []
    for ms, _, usd in points:
        path.append(f"{'L' if path else 'M'}{x(ms):.1f} {y(total):.1f}V{y(total + usd):.1f}")
        total += usd
    parts.append(f'<path d="{"".join(path)}" fill="none" stroke="{ACCENT}" stroke-width="3"/>')
    parts.append(f'<circle cx="{x(points[-1][0]):.1f}" cy="{y(total):.1f}" r="6" fill="{ACCENT}"/>')
    parts.append(text(right, y(0.32), f"${total:.3f}, then all refused", 16, weight=600, anchor="end"))
    parts.append(text(40, 482, f"Who spent, and when: {spenders} of {race['processes']} got calls in", 16, QUIET))
    for ms, who, _ in points:
        parts.append(f'<circle cx="{x(ms):.1f}" cy="{502 + who * 13}" r="3.5" fill="{ACCENT}"/>')
    parts.append(text(left, 680, "0 ms", 15, QUIET))
    parts.append(text(right, 680, f"{points[-1][0]:.0f} ms", 15, QUIET, anchor="end"))
    parts.append(line(700, 118, 700, 690))

    big = measured["gateway"]["large"]
    parts += [text(740, 130, "Time the gateway adds to a request", 20, weight=600),
              text(740, 154, f"{big['bytes'] / 1e6:.1f} MB conversation, median of {big['repeats']}", 16, QUIET),
              ]  # fmt: skip
    everything = "state_db_block_secrets"
    rows = [("Default", "default"), ("With --state-db", "state_db"), ("And --block-secrets", everything)]
    longest = max(big["added_ms"][key] for _, key in rows)
    for i, (name, key) in enumerate(rows):
        ms, at = big["added_ms"][key], 186 + 52 * i
        parts += [text(740, at, name, 16), text(1160, at, f"{ms:.0f} ms", 16, weight=600, anchor="end", mono=True)]
        parts.append(rect(740, at + 10, 420, 10, CARD, None, 5))
        parts.append(rect(740, at + 10, 420 * ms / longest, 10, ACCENT, None, 5))
    small = measured["gateway"]["small"]["added_ms"][everything]
    parts.append(text(740, 344, f"On a 2 KB request, all of it together adds {small:.1f} ms.", 16, QUIET))

    refused = measured["refusals"]["wrap"]
    sent, reached = sum(r["sent"] for r in refused.values()), measured["refusals"]["reached_the_server"]
    parts += [line(740, 372, 1160, 372), text(740, 412, "What happens to calls that break a rule", 20, weight=600),
              text(740, 436, f"{sent} calls sent to a real wrap process", 16, QUIET),
              text(740, 474, "Rule", 15, QUIET), text(1000, 474, "Code", 15, QUIET, anchor="end"),
              text(1160, 474, "Refused", 15, QUIET, anchor="end")]  # fmt: skip
    for i, (rule, r) in enumerate(refused.items()):
        at = 502 + 30 * i
        parts += [line(740, at - 20, 1160, at - 20), text(740, at, rule.capitalize(), 16),
                  text(1000, at, r["code"], 16, QUIET, anchor="end", mono=True),
                  text(1160, at, f"{r['refused']} of {r['sent']}", 16, weight=600, anchor="end", mono=True),
                  ]  # fmt: skip
    parts += [line(740, 632, 1160, 632), text(740, 662, "Reached the server", 18, weight=700),
              text(1160, 662, str(reached), 22, weight=700, anchor="end", mono=True)]  # fmt: skip
    label = (
        f"Three charts. {race['processes']} processes racing for $1.00 made {len(points)} calls and stopped at "
        f"${total:.3f}. The gateway adds {big['added_ms']['default']:.0f} ms to a {big['bytes'] / 1e6:.1f} MB "
        f"request, "
        f"or {longest:.0f} ms with secret blocking. Of {sent} calls that broke a rule, {reached} reached the server."
    )
    return svg(1200, 710, label, *parts)


def social(cards):
    parts = [mark(150, 210, 1.15), text(270, 190, NAME, 78, weight=700), text(272, 240, TITLE, 30),
             text(272, 282, TAGLINE, 23, QUIET)]  # fmt: skip
    for i, (_, value, unit, *_) in enumerate(cards):
        x = 64 + 292 * i
        parts += [rect(x, 380, 276, 160), text(x + 22, 458, value, 46, weight=700, mono=True)]
        unit = {"0": "runtime dependencies", "82,500": "fuzz cases, 0 crashes"}.get(value, unit)
        parts.append(text(x + 22, 504, unit, 19, QUIET))
    return svg(1280, 640, f"{NAME}: {TITLE}", *parts, corner=0)


def chrome():
    mac = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    return next(filter(None, map(shutil.which, ("google-chrome", "chromium", mac))), None)


def render(markup, width, height, out):
    with tempfile.TemporaryDirectory() as folder:
        page = Path(folder) / "page.html"
        page.write_text(f"<!doctype html><style>body{{margin:0}}svg{{display:block}}</style>{markup}")
        subprocess.run(
            [chrome(), "--headless", f"--user-data-dir={folder}/profile", "--no-first-run", "--hide-scrollbars",
             "--force-device-scale-factor=1", f"--window-size={width},{height}", f"--screenshot={out}", page.as_uri()],
            check=True, capture_output=True, timeout=30,
        )  # fmt: skip


if __name__ == "__main__":
    measured = load("measure")
    collected = subprocess.run(
        [shutil.which("pytest", path=str(ROOT / ".venv/bin")) or "pytest", "--collect-only", "-q"],
        cwd=ROOT, capture_output=True, text=True,
    ).stdout  # fmt: skip
    tests = int(re.search(r"(\d+) tests? collected", collected)[1])
    cards = metrics(measured, load("fuzz"), load("regressions"), tests)
    ASSETS.mkdir(exist_ok=True)
    (ASSETS / "hero.svg").write_text(hero())
    (ASSETS / "benchmark-card.svg").write_text(benchmark_card(cards, "v" + measured["version"].rsplit(".", 1)[0]))
    (ASSETS / "architecture.svg").write_text(architecture())
    (ASSETS / "two-tier.svg").write_text(two_tier([RECKON_MCP, ("v" + measured["version"], str(tests))]))
    (ASSETS / "evidence.svg").write_text(evidence(measured))
    if chrome():
        render(social(cards), 1280, 640, ASSETS / "social-preview.png")
