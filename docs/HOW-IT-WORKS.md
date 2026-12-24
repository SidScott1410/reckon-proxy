# How it works

Every check, refusal code, client setup and limit. For the overview, see the [README](../README.md). For the numbers, see [Benchmarks](BENCHMARKS.md).

[`wrap`](#wrap-tool-calls) · [`gateway`](#gateway-model-calls) · [One budget](#one-budget-for-both) · [Refusals](#refusals) · [Receipts](#receipts) · [Limits](#limits)

## `wrap`: tool calls

```text
  Cursor · Codex CLI · Claude Code · any MCP client
                       │  ▲
       JSON-RPC, stdin │  │ stdout
                       ▼  │
  ┌──────────────────────── reckon-proxy ─────────────────────────┐
  │                                                               │
  │  tools/call ─▶ secrets ─▶ policy ─▶ loop ─▶ budget ─▶ forward │
  │                   │         │        │        │               │
  │                   └─────────┴────────┴────────┴─▶ refuse      │
  │                                                               │
  │  reply ◀─ add a warning if it's looping ◀─ meter              │
  │                                                               │
  └───────────────────────────────────────────────────────────────┘
                       │  ▲                 │
                       ▼  │                 └─▶ receipt.json, on exit
         your MCP server, in its own process group
```

A refused call never reaches the server. Everything else is forwarded byte for byte, apart from masked secrets and the warning added to a looping failure.

### Budget

```bash
reckon-proxy wrap --budget-usd 5 --cost web_search=0.01 --cost render_video=0.40 --cost read_file=0 -- my-server
```

A call that would take the total past the cap is refused before it's forwarded, with an error that tells the agent to stop and report. Calls are charged as they go out, so parallel calls can't overshoot together. Failed calls count too.

**MCP has no field for price, so you set it.** A tool without `--cost` is charged `--default-cost`, which is $0.01. That's a placeholder so a budget always binds, not an estimate of your bill. Free tools (`--cost NAME=0`) keep working after the cap.

### Loops

When the same tool fails with the same arguments and the same error `--max-repeats` times in a row, the agent gets this, attached to the failure it was about to read:

```text
[reckon-proxy] Loop detected: this exact call to 'run_tests' has now failed 3 times in a row with the same
error. Sending it again unchanged is unlikely to help. Re-read the error, then change the arguments, fix the
cause, or try another approach.
```

Timestamps, durations, memory addresses and UUIDs are ignored when comparing errors, so `failed in 0.31s` and `failed in 0.29s` match. Other calls in between don't reset the count. A success or a different error does.

`--on-loop block` also refuses the next repeat, then lets one through after `--loop-cooldown` seconds (60). It isn't the default because the proxy can't see a fix the agent made with another tool.

### Secrets

`--block-secrets` refuses a call whose arguments contain a credential, before the server sees it. `--redact-secrets` replaces it with `[REDACTED_SECRET]` and forwards the call. Both also work on `gateway`, where they cover the whole conversation, tool arguments and results included.

They recognize Anthropic, OpenAI, GitHub, AWS and PyPI keys, other `sk-` keys, and PEM private keys. A password, or a key that's encoded or split up, has no shape to recognize and gets through.

### Policy

```bash
reckon-proxy wrap --deny-tools 'delete_*,push' --allow-paths 'src/**,tests/**' -- my-server
```

`--allow-paths` checks every argument with a path-like name (`path`, `file_path`, `cwd`, `destination` and [similar](https://github.com/SidScott1410/reckon-proxy/blob/main/src/reckon_proxy/policy.py)), at any depth, and every `file://` URI. `..`, `~` and symlinks are resolved first. If your server uses another name, add it with `--path-args`. Paths named inside a diff are checked too.

With `--allow-paths` or `--deny-patterns`, or on its own with `--code-policy`, the proxy also reads the code a call wants to write, in arguments such as `content`, `new_string`, `patch` and `diff`. It refuses:

- `eval`, `exec`, `os.system`, `shell=True`
- `pickle.loads`, and `yaml.load` without a safe loader
- `verify=False`, `httponly=False`
- SQL put together from strings
- arguments and file calls that climb with `../` or use `file://`

Python is parsed, so `from os import system as s` is caught, and `eval(` in a comment isn't. Other languages are matched line by line, which is easier to fool. For a diff only the added lines count, and for an edit only what wasn't in `old_string`. Turn it off with `--no-code-policy`.

`--deny-patterns REGEX` adds rules of your own. `--semgrep-config PATH` also runs [semgrep](https://semgrep.dev) on each write, if you have it installed. If semgrep fails, the write is refused.

### Trying a change first

```bash
reckon-proxy wrap --worktree-check --verify-cmd "pytest -q" -- npx -y @modelcontextprotocol/server-filesystem .
```

When a tool call would change a file, the proxy makes a temporary git worktree, copies in your uncommitted and untracked files, applies the change there and runs the command. The worktree is removed afterwards, whatever happens.

| The command | Then |
|---|---|
| passes | the call goes to the server |
| fails, but passes without the change | refused with `-32051` and the end of the output |
| fails without the change too | the call goes through **untested**, or a broken project could never be repaired. The answer tells the agent so, and the log, the receipt and the shared ledger record it |
| takes longer than `--verify-timeout` (120 s), or can't be started | refused |

It applies to tools with the usual names, such as `write_file`, `edit_file`, `apply_patch` and `str_replace`, also spelled `writeFile` or with a prefix. When the client lists the server's tools, the log says which are covered and which others look as if they change files. Set your own list with `--worktree-tools`. It understands whole files, appended text, text replacements, insertions, unified diffs and Codex patches. **A matching call it can't work out is refused**, and so is a write into `.git` or a call that names two files at once. A write outside the repository goes through untested. The code policy is on as well, and runs first.

Changes are tried one at a time, each on top of the last. Other calls go on meanwhile. If the client cancels or disconnects, the change isn't made.

Ignored files aren't in the copy. If the command needs some, link them with `--worktree-link node_modules,.venv`. They're the real ones, so a test that writes there writes to your files. If something is missing, the command fails with and without the change, and every change goes through untested, so look at the log after the first one.

For Python, the copy and its `src` folder come first on `PYTHONPATH`, because an editable install would otherwise test your real files. In a repository with several packages, start the proxy in the package's own folder. Run tests with the environment's own `pytest` and not with `uv run`, which would set up the environment again for the copy.

What it doesn't do:

- **It isn't a sandbox.** The command runs the agent's code as you, with your network and your environment, before you've looked at it.
- **It only sees tools that change files.** Deleting, moving and shell commands aren't tried out, and neither is an agent's built-in editor.
- **It refuses a step that only works together with the next.** The message asks the agent to send such edits together, which needs a tool that takes several.
- **It knows what your command knows.** Without a test for it, a mistake goes through. A test that fails at random can refuse a good change.
- **Your own edits can get in between.** If you save a file while a change is being tried, the result is about the files as they were.

## `gateway`: model calls

`wrap` sees tool calls. `gateway` sees the model calls themselves, so it can count real tokens and real dollars.

It proxies `/v1/messages`, `/v1/chat/completions` and `/v1/responses`, streaming or not, and listens on this machine only. It refuses requests that come from web pages, or that reach it under any name other than `127.0.0.1` or `localhost`. Unless you vault the key, your client's own credentials go through to the provider. The gateway doesn't store or log them.

### Connecting clients

| Client | How |
|---|---|
| Claude Code, Anthropic SDKs | `ANTHROPIC_BASE_URL=http://127.0.0.1:4810` |
| OpenAI SDKs | `OPENAI_BASE_URL=http://127.0.0.1:4810/v1` |
| Codex CLI | `codex -c openai_base_url=http://127.0.0.1:4810/v1`, after `codex login --with-api-key` |

### Vaulting the key

Start the gateway with the name of the variable that holds it, and give the agent a dummy:

```bash
reckon-proxy gateway --upstream-key-env ANTHROPIC_API_KEY
```

```bash
ANTHROPIC_API_KEY=sk-reckon-local ANTHROPIC_BASE_URL=http://127.0.0.1:4810 claude
```

The gateway drops whatever key the client sends and puts in the real one. Use the option twice for both providers. If a key's prefix doesn't say whose it is, write `openai=VAR`. The key stays in memory, and never appears in a log, receipt or state database. Two limits: any program on this machine can use the gateway while it runs, and an agent running as the same user could read the variable from the gateway's process or your shell files.

### Metering, budget and loops

**Metering.** Costs come from the token counts in each reply: input, output, cache reads, and 5-minute and 1-hour cache writes, at list prices checked on 2026-12-23. Long-prompt rates, fast mode, web and file searches, and hidden steps such as compaction are included. Set your own with `--price MODEL=IN,OUT[,CACHED]` in dollars per million tokens, or add `--live-prices` to fetch current ones through [tokenprice](https://github.com/SidScott1410/tokenprice), if you have it installed.

**Budget.** Before forwarding, it estimates the cost of the input at the uncached price and holds that amount. If the total would pass the cap, the client gets a `429` that says the limit is yours and not the provider's. SDKs, Claude Code and Codex CLI don't retry it. With a budget set, a model without a known price is refused.

**Loops.** The same rule as `wrap`, but it covers built-in tools too, because every tool result passes through. The third identical failure gets the warning. `--on-loop block` also stops the session if the same call fails once more, until you send a new message.

**Receipt.** Ctrl-C prints the total and writes tokens and cost per model. `reckon-proxy verify` checks it.

## One budget for both

Name the same file with `--state-db`, and every `wrap` and `gateway` that does so draws on one budget:

```bash
reckon-proxy gateway --state-db ~/.reckon.db --budget-usd 5
```

```bash
claude mcp add fs -- uvx reckon-proxy wrap --state-db ~/.reckon.db -- npx -y @modelcontextprotocol/server-filesystem .
```

The first `--budget-usd` sets the cap for everyone. The others can leave it out, and a different amount is refused. The budget lasts as long as the file does, across restarts. To see it or change it:

```bash
reckon-proxy status --state-db ~/.reckon.db
```

```bash
reckon-proxy status --state-db ~/.reckon.db --set-budget-usd 10
```

It's a SQLite file, and each decision to spend is one locked transaction, so two processes can't both take the last dollar. Costs are written before a request goes out and updated while a reply streams. After a `kill -9`, the next process to open the file counts what the dead one had on hold. If the file is locked or unreadable, nothing that costs money is sent. It holds names, amounts and counts, and never prompts, arguments or keys. Keep it on a local disk, because SQLite's locking isn't reliable on network drives.

### Watch it live

```bash
reckon-proxy ui --state-db ~/.reckon.db
```

This opens a page at `http://127.0.0.1:4811` with the budget, a live list of calls and blocks, the cost of each model and tool, and a button that exports a receipt. It only reads, loads nothing from the internet, and answers only this machine.

### The same traffic on GPUs

```bash
reckon-proxy estimate --state-db ~/.reckon.db --model llama3-70b --gpu-price h100-sxm=2.50
```

This takes the model calls in the file and works out what it would cost to serve them yourself on an MI300X, H100, A100 or L40S: how many GPUs, what they cost an hour, and how much more traffic it would take to match what the APIs charge.

The formulas are those of [berth-placement](https://github.com/ReckonResearch/berth) 0.8.0, and the tests compare 64 cases with its own output. The time for a token is the slower of the arithmetic and reading memory. Requests then queue for free slots (M/M/c), and the fleet grows until the first token arrives within `--first-token-ms` at p99 and later ones within `--per-token-ms`.

Read it as a first guess:

- **It compares cost, not quality.** Llama 3 70B isn't the model your calls went to.
- **Most rows come from data sheets**, marked `*`. berth has measured Llama 3 8B on all five GPUs and Qwen3 30B on the A100, each on one GPU with prompts up to about 7,700 tokens.
- **The GPUs are sized for the busiest hour and paid for around the clock.** Traffic of less than an hour counts as one hour.
- **There's no prompt cache.** Coding agents resend a long conversation each time, so a server with a cache would need fewer GPUs.
- **The prices are typical on-demand ones.** Give your own with `--gpu-price`. The time to run it all isn't included.
- **Calls without token counts are left out**, and the output says how many. `wrap` calls have none and never count.

## Refusals

| Code | Reason |
|---|---|
| `-32050` | over budget |
| `-32051` | denied by policy, unsafe code, a credential, or a change that failed `--verify-cmd` |
| `-32052` | blocked as a loop |
| `-32000` | the server exited before answering |

The first three carry `error.data.reason`, so a client can tell them apart without reading the message.

`gateway` answers in the provider's own error format:

| Status | Reason |
|---|---|
| `429` | over budget, or blocked as a loop |
| `400` | a credential, or a model with no known price while a budget is set |
| `403` | the request came from a web page, or under another host name |
| `426` | a WebSocket connection, which the gateway can't meter |
| `503` | the shared ledger is locked or unreadable, so nothing that costs money is sent |

## Receipts

`--receipt-out receipt.json` writes one on exit, including after Ctrl-C. Give it a directory to get one file per session.

```json
{
  "schema": "reckon-proxy/receipt/v1",
  "server": "my-server",
  "exit_reason": "client_closed",
  "budget_usd": 1.0,
  "spent_usd": 0.4,
  "repeat_failure_usd": 0.3,
  "calls": { "forwarded": 4, "failed": 4, "blocked": { "budget": 0, "policy": 1, "loop": 0, "code": 0, "secret": 0 } },
  "loops": [{ "tool": "run_tests", "args_sha256": "9f2c41d07ab3e865", "identical_failures": 4, "blocked": 0 }],
  "signature": { "alg": "HMAC-SHA256", "value": "…" }
}
```

<sub>Shortened: the real one also has times, versions, and calls, cost and latency per tool.</sub>

It holds totals and tool names, never arguments or results. Set `RECKON_PROXY_SIGNING_KEY` to sign it, and check it with `reckon-proxy verify receipt.json`. The key is a shared secret: a valid signature means the receipt hasn't changed since someone with the key signed it. The wrapped server never sees the key.

`gateway` writes the same kind of file, with tokens and cost per model.

## Why a proxy and not the transcript

[reckon-mcp](https://github.com/SidScott1410/reckon-mcp) gives Claude Code a sense of its own spend by reading the session transcripts it writes. That works, but it ties the tool to one client and one undocumented file format. reckon-proxy sits on the protocol instead.

| | Reading transcripts | Proxying the transport |
|---|---|---|
| Works with | Claude Code | any client that speaks MCP over stdio |
| Depends on | a private format that changes | a published protocol |
| Can act | after the call is recorded | before the call is made |
| Sees model tokens | **yes** | not with `wrap`; the [gateway](#gateway-model-calls) does |
| Sees built-in tools (shell, edit) | **yes** | no, only MCP tools |

The last two rows are real advantages for transcripts. If you use Claude Code, run both.

## Limits

### `wrap`

- **It sees one MCP server.** An agent's built-in shell and editor don't go through MCP, so nothing here meters or stops them.
- **It's a guardrail, not a sandbox.** Policy checks what a call says. It doesn't parse shell commands inside a string, or watch what the server does. Code that sets out to hide what it does will get past the code policy.
- **Without `--state-db`, the budget lasts one session.** Each proxy has its own, and it starts again when the client restarts the server.
- **Whether the agent listens is up to the agent.** A refusal is enforced. A loop warning is advice, and we haven't yet measured how often it changes what a model does.
- **After a `kill -9` of the proxy itself, the server may keep running.** Ctrl-C, SIGTERM and SIGHUP stop the server and the processes it started.
- **macOS and Linux only**, for stdio servers. JSON-RPC batches, which MCP removed in 2025, are refused.

### `gateway`

- **A reply can pass the cap.** Its length isn't known in advance, so requests already accepted run to the end. The next one is refused. `--reserve-output` closes that gap by holding the cost of the longest reply each request allows. Clients often allow far more than they use: Claude Code's limit holds about $2.60 per request on Opus, so this needs a larger budget.
- **Near the cap it's cautious.** The estimate assumes nothing is cached, so a long cached conversation can be refused a little before the budget is really gone.
- **On a Claude subscription, the dollars are what the API would have charged**, not your bill.
- **Codex on a ChatGPT plan is refused**, because it has no per-token bill. When Codex starts, it logs one failed WebSocket connection and carries on over HTTP, which is what the gateway can meter.
- **OpenAI's APIs have no error flag on most tool results**, so there a failure is a result that starts like one (`Error:`, `Traceback`, `exit code 1`) or reports an exit code in Codex CLI's format. Newer models run Codex commands from a script. If that script prints only the output, the exit code is lost and so is the failure. Anthropic's flag is used as is.
- **Some Responses API options are limited.** Background mode is refused, because its cost arrives after the reply. With `previous_response_id` the history stays at OpenAI, so loops can't be seen and the estimate before sending is too low, though the charge afterwards is right. Code interpreter and image generation are charged as estimates.
- **It connects to the provider directly** and ignores `HTTPS_PROXY`.
- **What's tested:** a mock provider, the official `anthropic` and `openai` Python SDKs, headless Claude Code, and headless Codex CLI 0.180, all without paid calls. Cursor, Windsurf and LangGraph are untested.
