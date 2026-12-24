<p align="center"><img src="https://raw.githubusercontent.com/SidScott1410/reckon-proxy/main/assets/hero.svg" alt="reckon-proxy: Transport-Level Economic Control Plane for AI Agents. Enforce hard budgets. Break tool loops. Vault API keys. Block leaked secrets." width="100%"></p>

<p align="center">
<a href="https://github.com/SidScott1410/reckon-proxy/actions/workflows/ci.yml"><img src="https://github.com/SidScott1410/reckon-proxy/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
<img src="https://img.shields.io/badge/python-3.11%20to%203.14-257de0" alt="Python 3.11 to 3.14">
<img src="https://img.shields.io/badge/dependencies-0-257de0" alt="No dependencies">
<a href="https://github.com/SidScott1410/reckon-proxy/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-257de0" alt="Apache 2.0"></a>
</p>

<p align="center"><a href="#install">Install</a> · <a href="#one-runtime-two-tiers">Two tiers</a> · <a href="#the-evidence">Evidence</a> · <a href="#how-it-compares">Comparison</a> · <a href="#limits">Limits</a> · <a href="#roadmap">Roadmap</a> · <a href="https://github.com/SidScott1410/reckon-proxy/blob/main/THESIS.md">Thesis</a> · <a href="https://github.com/SidScott1410/reckon-mcp/blob/main/papers/README.md">Papers</a> · <a href="https://github.com/SidScott1410/reckon-proxy/blob/main/docs/HOW-IT-WORKS.md">How it works</a></p>

**Your agent can ignore advice. It can't ignore a call that never goes through.**

reckon-proxy sits on the wire between an agent and what it calls: its MCP servers and its model API. It checks each call before it leaves, and refuses the ones that break a budget, a policy or a loop limit you set. One command, any client, nothing else to install.

```bash
uvx reckon-proxy wrap --budget-usd 2.00 --max-repeats 3 -- npx -y @modelcontextprotocol/server-filesystem .
```

Everything after `--` is the server you already run. The agent sees the same tools and gets the same replies, until a call would break a rule.

![Benchmark card: 0.05 ms per atomic SQLite charge, 82,500 fuzz cases with no crash, 69 of 69 deliberate regressions caught, 0 runtime dependencies](https://raw.githubusercontent.com/SidScott1410/reckon-proxy/main/assets/benchmark-card.svg)

## The thesis

**A limit the agent can talk itself out of isn't a limit.** A warning in the context window works when the model reads it, believes it and acts on it. That's often enough, and [reckon-mcp](https://github.com/SidScott1410/reckon-mcp) is built on it. A budget, a credential or a forbidden path needs something that holds when the model does none of those, so it belongs outside the model, on the connection. [Read the full thesis](https://github.com/SidScott1410/reckon-proxy/blob/main/THESIS.md).

| What goes wrong | What reckon-proxy does |
|---|---|
| 💸 **Several agents spend from one wallet** | `--state-db` gives them one cap, checked and charged in a single locked transaction |
| 🔁 **The same call fails again and again** | A warning on the third identical failure, and with `--on-loop block` a refusal of the fourth |
| 🔑 **The agent holds your real API key** | `--upstream-key-env` keeps the key in the gateway and gives the agent a dummy |
| 🤫 **A credential ends up in a prompt or tool call** | `--block-secrets` refuses it before it's sent, and `--redact-secrets` masks it |
| 🧨 **The agent writes `eval` or `shell=True`** | `--code-policy` parses the Python in each write and refuses the unsafe ones |
| 🪙 **An expensive model does the small jobs** | `--route-policy` sends tasks that look small to a cheaper model, and goes back if it struggles |

## One runtime, two tiers

![Two-tier architecture. Tier 1, reckon-mcp, watches every tool call inside a Claude Code session and answers with a brief or a stop. Tier 2, reckon-proxy, stands between any agent and its MCP servers and model APIs, and refuses the calls that break a rule](https://raw.githubusercontent.com/SidScott1410/reckon-proxy/main/assets/two-tier.svg)

An agent needs a signal it can use and a limit it can't argue with. [reckon-mcp](https://github.com/SidScott1410/reckon-mcp) is the signal. reckon-proxy is the limit. Each runs on its own, and they work together.

| | **Tier 1: [reckon-mcp](https://github.com/SidScott1410/reckon-mcp)** | **Tier 2: reckon-proxy** |
|---|---|---|
| **Where it acts** | in the loop, inside a Claude Code session | on the wire, in front of any MCP client or model API |
| **How it acts** | informs the agent, briefs it, delegates for it | refuses the call before it leaves |
| **Cost** | **89.4% lower** on bounded work sent straight to cheaper models: $1.82 against $17.13, 30 of 30 solved by both | **$0.994 of a $1.00 cap** spent by 12 racing processes, never over in 20 races |
| **Speed** | **8.1 turns against 15.0** with repo memory, and **51.5% lower cost** per solved task (30 sessions, one repo, p < 0.0001) | **0.05 ms** per atomic SQLite WAL charge, median of 2,000 |
| **Safety** | **23 of 28** risky changes caught on a blind set, **0 of 28** false alarms | **125 of 125** rule-breaking calls refused, **0** reached the server |
| **Runaways** | **3 of 3** testless runaway sessions ended by call-graph reachability, **0 of 99** others (offline replay) | identical failures warned about at the third and, with `--on-loop block`, refused at the fourth |
| **Hardening** | **924** tests | **571** tests, **82,500** fuzz cases with 0 crashes, 69 of 69 deliberate regressions caught |
| **Release** | v0.7.0, [`reckon-runtime`](https://pypi.org/project/reckon-runtime/) on PyPI | v0.5.0, [`reckon-proxy`](https://pypi.org/project/reckon-proxy/) on PyPI |

[Conditions for tier 1](https://github.com/SidScott1410/reckon-mcp/blob/main/README.md#the-evidence) and [for tier 2](#the-evidence), which is measured on local mocks.

**Two papers set out the case and the evidence.** [The Oversight Tax](https://github.com/SidScott1410/reckon-mcp/blob/main/papers/01-the-oversight-tax-positioning.md) names what it costs to supervise an agent and commits to five dated predictions. [Reckon: Methodology and Results](https://github.com/SidScott1410/reckon-mcp/blob/main/papers/02-reckon-methodology-and-results.md) specifies both tiers, reports 442 live runs and every replay, and shows how to reproduce the numbers for $0.00.

## See it work

![Replay: a GitHub token is blocked, three identical test failures bring a loop warning and the fourth is refused, a model call and a tool call share one budget until it runs out, and status shows the totals](https://raw.githubusercontent.com/SidScott1410/reckon-proxy/main/assets/demo.gif)

<sub>The agent's calls are scripted, and the server and provider are local mocks. The proxies, refusals and totals are real. Run it yourself, in a checkout with the dev install below: `python demo/replay.py`.</sub>

## Architecture

![Agents send tool calls through wrap or wrap-http and model calls through gateway. Both check each call and share one SQLite ledger, which status and a local page read. Only allowed calls reach the MCP server or the provider.](https://raw.githubusercontent.com/SidScott1410/reckon-proxy/main/assets/architecture.svg)

`wrap` stands in front of one local MCP server, and `wrap-http` in front of a remote one. `gateway` stands in front of Anthropic, OpenAI and Google Gemini. Use any of them alone, or give them the same `--state-db`. [How each part works](https://github.com/SidScott1410/reckon-proxy/blob/main/docs/HOW-IT-WORKS.md).

## The evidence

![Twelve processes racing for one dollar stop at $0.994; the gateway adds 7 ms to a 3.5 MB request, or 42 ms with secret blocking; of 125 calls that broke a rule, none reached the server](https://raw.githubusercontent.com/SidScott1410/reckon-proxy/main/assets/evidence.svg)

| What we tested | Result | Conditions |
|---|---|---|
| [Shared cap](https://github.com/SidScott1410/reckon-proxy/blob/main/docs/BENCHMARKS.md#the-race-for-one-dollar) | **142 calls, $0.994 of $1.00, never over** | 12 processes, $0.007 a call, 20 races |
| [Cost of a charge](https://github.com/SidScott1410/reckon-proxy/blob/main/docs/BENCHMARKS.md#the-cost-of-a-charge) | **0.05 ms** median, 0.08 ms at p99 | 2,000 charges from one process, nobody else waiting |
| [Gateway latency](https://github.com/SidScott1410/reckon-proxy/blob/main/docs/BENCHMARKS.md#latency) | **0.3 ms** on 2 KB, **7 ms** on 3.5 MB. With `--block-secrets`, 0.6 ms and 42 ms | Added to a local mock that answers at once, median of 30 |
| [`wrap` latency](https://github.com/SidScott1410/reckon-proxy/blob/main/docs/BENCHMARKS.md#latency) | **0.02 ms** a call, 0.08 ms with the shared ledger, secret and code checks on. `wrap-http`: 0.2 ms and 0.3 ms | 500 small calls each |
| [Refusals](https://github.com/SidScott1410/reckon-proxy/blob/main/docs/BENCHMARKS.md#refusals) | **125 of 125 refused, 0 reached the server** | 25 for each of five rules |
| [Worktree check](https://github.com/SidScott1410/reckon-proxy/blob/main/docs/BENCHMARKS.md#the-worktree-check) | **0.09 s** with 50 files, **0.25 s** with 2,000 | Added to the time your own command takes, median of 10 |
| [Malformed input](https://github.com/SidScott1410/reckon-proxy/blob/main/docs/BENCHMARKS.md#malformed-input) | **82,500 cases, 0 crashes, 0 budget holds left** | Fixed seed. Writing it found two bugs in v0.3.0, and one in `wrap-http` before its release |
| [Deliberate regressions](https://github.com/SidScott1410/reckon-proxy/blob/main/docs/BENCHMARKS.md#deliberate-regressions) | **69 of 69 caught** by the 571 tests | Our own choice of what to break |

One Apple M4, local mocks, no paid calls. The scripts and raw results are [in the repo](https://github.com/SidScott1410/reckon-proxy/tree/main/benchmarks). These numbers establish enforcement: the cap holds and a refused call never leaves. What that does for finished work and total spend is the next milestone, in live sessions registered in advance.

## How it compares

| | reckon-proxy | [reckon-mcp](https://github.com/SidScott1410/reckon-mcp) | Provider dashboards |
|---|---|---|---|
| **Where it sits** | on the wire, outside the agent | inside a Claude Code session | at the provider |
| **How it acts** | refuses the call | tells the agent, and can delegate the work | refuses requests over a limit |
| **Spending cap** | per session, or one budget for every agent that shares a file | an opt-in budget for one session | per month, for an [organization, project](https://developers.openai.com/api/docs/guides/spend-limits) or [workspace](https://platform.claude.com/docs/en/manage-claude/workspaces) |
| **Covers** | Anthropic, OpenAI, Gemini and MCP tools together | Claude Code | its own models |
| **Loops** | identical failures, warn or refuse | identical failures and patching in circles, with a brief on the cause | no |
| **Secrets and unsafe code** | checked before the call goes out | delegated changes are scanned | not before you send them |
| **Built-in shell and edits** | loops only, through `gateway` | **yes** | no |
| **Holds if the agent goes around it** | no, it must be configured to use the proxy | no | **yes** |

They work together. Keep the provider's limit as the backstop, and if you use Claude Code, run both of ours.

## Install

Python 3.11 or newer, on macOS or Linux. `uvx` needs no install step, or use `pip install reckon-proxy`.

### In front of an MCP server

**Claude Code**

```bash
claude mcp add fs -- uvx reckon-proxy wrap --budget-usd 2 -- npx -y @modelcontextprotocol/server-filesystem .
```

**Cursor**, in `.cursor/mcp.json`. Other clients that use an `mcpServers` block take the same entry.

```json
{
  "mcpServers": {
    "fs": {
      "command": "uvx",
      "args": ["reckon-proxy", "wrap", "--budget-usd", "2", "--",
               "npx", "-y", "@modelcontextprotocol/server-filesystem", "."]
    }
  }
}
```

**Codex CLI**, in `~/.codex/config.toml`

```toml
[mcp_servers.fs]
command = "uvx"
args = ["reckon-proxy", "wrap", "--budget-usd", "2", "--",
        "npx", "-y", "@modelcontextprotocol/server-filesystem", "."]
```

Add `--block-secrets`, `--code-policy`, `--on-loop block`, `--deny-tools 'delete_*'` or `--allow-paths 'src/**'` as you need them. MCP has no field for price, so give tools one with `--cost web_search=0.01`. Without it each call counts as $0.01, a placeholder and not an estimate of your bill.

To try each file change before it's made, give `wrap` a command that has to pass:

```bash
claude mcp add fs -- uvx reckon-proxy wrap --worktree-check --verify-cmd "pytest -q" -- npx -y @modelcontextprotocol/server-filesystem .
```

The change is applied in a throwaway git worktree and the command runs there. If that breaks something that worked before, the call is refused with the failing output, and your files stay as they were. [What it can't catch](https://github.com/SidScott1410/reckon-proxy/blob/main/docs/HOW-IT-WORKS.md#trying-a-change-first).

**A remote server**, over Streamable HTTP or the older SSE transport:

```bash
reckon-proxy wrap-http --target-url https://mcp.example.com/mcp --port 4812 --budget-usd 2 --block-secrets
```

Then give the client the local address: `claude mcp add --transport http remote http://127.0.0.1:4812/mcp`. [More on `wrap-http`](https://github.com/SidScott1410/reckon-proxy/blob/main/docs/HOW-IT-WORKS.md#wrap-http-remote-mcp-servers).

### In front of the model API

```bash
reckon-proxy gateway --budget-usd 5 --upstream-key-env ANTHROPIC_API_KEY
```

Then, in another terminal, start the agent with a dummy key:

```bash
ANTHROPIC_API_KEY=sk-reckon-local ANTHROPIC_BASE_URL=http://127.0.0.1:4810 claude
```

OpenAI clients take `OPENAI_BASE_URL=http://127.0.0.1:4810/v1`, and Gemini CLI takes `GOOGLE_GEMINI_BASE_URL=http://127.0.0.1:4810`. [Codex CLI and other setups](https://github.com/SidScott1410/reckon-proxy/blob/main/docs/HOW-IT-WORKS.md#connecting-clients).

### Small tasks on a cheaper model

```bash
reckon-proxy gateway --route-policy auto --state-db ~/.reckon.db
```

Before it forwards a request, the gateway looks at how long the task is, how many files and how much code it names, whether it touches security, and how many turns and failures there have been. Easy tasks go to Haiku and medium ones to Sonnet, with similar pairs for OpenAI and Google. Choose your own, or a model on your machine for Chat Completions clients:

```bash
reckon-proxy gateway --route-policy conservative --route-target easy=qwen3-coder,http://127.0.0.1:11434/v1
```

If the cheaper model fails, loops or takes too long, the conversation goes back to the model you asked for and stays there. It's opt-in: **the mechanism is tested, and the quality of the cheaper model's work is the next thing to measure**. [How it decides](https://github.com/SidScott1410/reckon-proxy/blob/main/docs/HOW-IT-WORKS.md#routing-to-a-cheaper-model).

### One budget for both

```bash
reckon-proxy gateway --state-db ~/.reckon.db --budget-usd 5
```

```bash
claude mcp add fs -- uvx reckon-proxy wrap --state-db ~/.reckon.db -- npx -y @modelcontextprotocol/server-filesystem .
```

See where it stands, or watch it live at `http://127.0.0.1:4811`:

```bash
reckon-proxy status --state-db ~/.reckon.db
```

```bash
reckon-proxy ui --state-db ~/.reckon.db
```

What would the same traffic cost on rented GPUs?

```bash
reckon-proxy estimate --state-db ~/.reckon.db
```

It compares cost, not quality, and most of its numbers come from data sheets. [How it works](https://github.com/SidScott1410/reckon-proxy/blob/main/docs/HOW-IT-WORKS.md#the-same-traffic-on-gpus).

## Limits

- **It's a guardrail, not a sandbox.** It checks what a call says, not what the server does with it. Code that sets out to hide its purpose will get past the code policy, and an encoded or split-up key has no shape to recognize.
- **`--worktree-check` runs the agent's code as you**, before you've seen it. A worktree protects your files from a bad edit, not your machine from bad code.
- **Routing goes by what a task looks like.** The rules are simple guesses. A hard task in a short message can go to a model that isn't up to it, and a wrong answer that raises no error isn't noticed.
- **`wrap` sees one MCP server.** An agent's built-in shell and editor don't go through MCP. `gateway` sees their results, so it catches their loops, but it can't stop the command itself.
- **A model's reply can pass the cap.** Its length isn't known in advance, so a request already accepted runs to the end and the next one is refused. `--reserve-output` closes that gap by holding the cost of the longest reply allowed.
- **A dummy key isn't isolation.** Any program on this machine can use the gateway while it runs, and an agent running as the same user could still find the real key.
- **A refusal is enforced. A loop warning is advice.** What a warning does to an agent's behavior through the proxy is part of the planned live trial.
- **Tested with** mock servers and providers, the official MCP, `anthropic` and `openai` Python SDKs, headless Claude Code, and headless Codex CLI 0.180 through `gateway`. Cursor, Gemini CLI, and Codex CLI with `wrap`, are untested, and so is Google's real API.

[Every limit, with the reasons](https://github.com/SidScott1410/reckon-proxy/blob/main/docs/HOW-IT-WORKS.md#limits).

## Roadmap

| Version | What | Status |
|---|---|---|
| **v0.1.0** | `wrap`: the stdio proxy on this page | built |
| **v0.2.0** | `gateway`: an HTTP proxy for the Anthropic and OpenAI APIs, with real token prices | built |
| **v0.2.1** | The Responses API, for Codex CLI | built |
| **v0.3.0** | One budget for `wrap` and `gateway`, key vaulting, secret blocking, code policy, and a local page | built |
| **v0.3.1** | Two fixes to the shared budget, and faster secret scanning | built |
| **v0.4.0** | File changes tried in a throwaway git worktree, and GPU costs from [berth-placement](https://pypi.org/project/berth-placement/)'s formulas | built |
| **v0.5.0** | Gemini, remote MCP servers over HTTP, and sending small tasks to a cheaper model | built |
| **Next** | Measure whether routing keeps the quality, and whether refusals help, in live sessions registered in advance | planned |

## Go deeper

| | |
|---|---|
| [The Oversight Tax](https://github.com/SidScott1410/reckon-mcp/blob/main/papers/01-the-oversight-tax-positioning.md) | position paper: the cost of supervising agents, and five predictions dated June 30, 2027 |
| [Methodology and Results](https://github.com/SidScott1410/reckon-mcp/blob/main/papers/02-reckon-methodology-and-results.md) | the formal specification of both tiers, the protocols and every result |
| [THESIS.md](https://github.com/SidScott1410/reckon-proxy/blob/main/THESIS.md) | why spend, security and loops have to be governed on the wire, and the open questions |
| [How it works](https://github.com/SidScott1410/reckon-proxy/blob/main/docs/HOW-IT-WORKS.md) | every check, refusal code, client setup, metering, receipts and limits |
| [Benchmarks](https://github.com/SidScott1410/reckon-proxy/blob/main/docs/BENCHMARKS.md) | how each number was measured, what it leaves out, and how to rerun it |

## Development

```bash
python -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest && .venv/bin/ruff check .
```

The tests run real proxy processes against mock servers. They need no network and no API key.

Apache-2.0. Built by [Sidney Scott](https://www.sidney.fyi) at Reckon Research.
