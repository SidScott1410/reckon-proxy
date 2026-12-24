# Benchmarks

How each number in the [README](../README.md) was measured, what it leaves out, and how to rerun it. Everything runs on your machine against mocks, with no network, no API key and no paid call.

```bash
python benchmarks/measure.py
```

```bash
python benchmarks/fuzz.py
```

```bash
python benchmarks/regressions.py
```

```bash
python benchmarks/visuals.py
```

Each of the first three takes about a minute or less and writes a file in [`benchmarks/results`](../benchmarks/results/). The last one redraws the images from those files, so the pictures can't drift from the data.

The published run: Apple M4, macOS, Python 3.13.18, SQLite 3.54.1, on 2026-12-23. It measured v0.5.0.

## The race for one dollar

Twelve processes open the same `--state-db` file with a $1.00 cap. Each keeps charging $0.007 until it's refused, pausing for up to 4 ms at random between calls. At that price 142 calls fit ($0.994) and a 143rd would pass the cap.

| | |
|---|---|
| Races | 20 |
| Calls accepted, in every race | 142 |
| Highest total | $0.994 |
| Races over the cap | 0 |
| Fewest processes that got a call in | 11 of 12 |

The pause is there to make the race real. Without it, one or two processes spend the whole dollar in a few milliseconds before the others get a turn.

The balance is read and charged inside one `BEGIN IMMEDIATE` transaction, so no other process can act on the same balance in between. Changing that to a plain `BEGIN` is one of the [regressions](#deliberate-regressions) the tests catch.

## The cost of a charge

2,000 charges in a row from one process: **0.05 ms median, 0.08 ms at p99**. Nobody else was competing for the lock, so this is the cost of the transaction and not of waiting. A process that has to wait does so for up to 5 seconds, and then the call is refused.

The file is in WAL mode with `synchronous=FULL`. That survives a killed process, which is tested with `kill -9`. On macOS a plain `fsync` doesn't force the disk's own cache, so a power cut could lose the last few charges.

## Latency

The time added to a request, compared with sending the same request straight to the mock. The modes take turns, 30 times each, and the table shows the difference between medians.

| Gateway | 2.4 KB request | 3.5 MB request |
|---|---|---|
| Default | 0.3 ms | 7 ms |
| With `--route-policy` | 0.5 ms | 7 ms |
| With `--state-db` | 0.5 ms | 7 ms |
| With `--state-db` and `--block-secrets` | 0.6 ms | 42 ms |

The large one is a long coding conversation full of source code. `--block-secrets` reads all of it on every request, which is why it costs more. The mock answers at once, so these are not end-to-end times: a real model call takes seconds.

The last figure was 32 ms in the run published for v0.4.0. Most of that is the machine and not the code: measured again side by side, v0.4.0 took 42 to 49 ms and v0.5.0 45 to 53 ms. Looking for Google keys adds about 2 ms.

| `wrap`, 500 small calls | Added |
|---|---|
| Default | 0.02 ms |
| With `--state-db`, `--block-secrets` and `--code-policy` | 0.08 ms |

| `wrap-http`, 500 small calls, each on a new connection | Added |
|---|---|
| Default | 0.2 ms |
| With `--state-db`, `--block-secrets` and `--code-policy` | 0.3 ms |

## The worktree check

What `--worktree-check` adds to the time `--verify-cmd` takes, measured with a command that does nothing. Median of 10.

| Files in the repository | Added |
|---|---|
| 50 | 0.09 s |
| 2,000 | 0.25 s |

The files were small, about 1 KB each. A change that fails takes twice as long and runs your command twice, because it's compared with a run without the change.

## Refusals

One real `wrap` process, 25 calls for each rule, and a mock server that records what it receives.

| Rule | Code | Refused |
|---|---|---|
| Over budget | `-32050` | 25 of 25 |
| Denied tool | `-32051` | 25 of 25 |
| Unsafe code | `-32051` | 25 of 25 |
| Credential | `-32051` | 25 of 25 |
| Loop | `-32052` | 25 of 25 |

None of the 125 reached the server. These calls break the rules plainly, so this shows that a refusal holds, not that every bad call is recognized. The [limits](HOW-IT-WORKS.md#limits) list what gets through.

## Malformed input

82,500 cases from a fixed seed, in five parts that run at the same time:

| Part | Cases | What it does |
|---|---|---|
| Requests | 25,000 | Broken request bodies through the loop finder, the cost estimate, the router and the secret guard |
| Replies | 25,000 | Broken provider replies and stream events through the meter and the shared ledger |
| stdio | 25,000 | Broken JSON-RPC through `wrap` with every check on. No planted token got through |
| HTTP | 5,000 | Requests to a real gateway process with routing on, whose provider answers with broken replies |
| Remote MCP | 2,500 | Messages to a real `wrap-http` process whose server answers with broken replies. No denied call and no planted token got through |

A case fails if it raises an unexpected error or gets no answer. A part fails if any money is still on hold at the end. The published run had none of either.

The first run of the remote part let eight tokens through, all as the `id` of a request, which nobody had thought to check. That was fixed before v0.5.0, and has its own test and regression.

The two HTTP parts are smaller because each case opens a connection, and 20,000 in a row used up macOS's 16,384 local ports. That failure was in the test setup and not in the proxy.

## Deliberate regressions

[`regressions.py`](../benchmarks/regressions.py) copies the code, breaks one thing, and runs the tests that should notice. It does that 69 times: 4 in the ledger, 2 in the gateway's key and host checks, 3 in secret blocking, 3 in the code policy, 2 in the local page, 22 in the worktree check, 4 in the GPU estimate, 8 for Gemini, 10 in routing and 11 in `wrap-http`. All 69 were caught.

We chose the 69, so this isn't mutation coverage. The first 14 were caught 12 times when we first ran them, before v0.3.0, and the two that got away led to two new tests. Of the first 16 added for v0.4.0, 14 were caught at once. One needed a sharper test, and one was noticed by the tests but not by the script, which didn't count an error during cleanup. The last 10 undo fixes from an audit of v0.4.0 before its release, and 9 were caught at once. The tenth showed that some tests couldn't tell a change that passed from one that was never tested, and now they can. One of the 10, about the spelling of a path, only shows where file names ignore case, as on macOS.

Of the first 27 added for v0.5.0, 25 were caught at once. One was our mistake: another line did the same job, so breaking the first changed nothing, and we replaced it. The other showed that no test checked the rule that a task never gets easier, and now one does. The last two came from fixes made while testing.

The full suite is 571 tests. CI runs it on Linux with Python 3.11 to 3.14 and on macOS with 3.13.

## With the official MCP SDK

This one isn't in the scripts, because it needs a package. We ran the official Python SDK 2.4.1 as client and server with `wrap-http` in between, in four setups: the 2026-07-28 protocol with events and with plain JSON, the 2025-11-25 protocol with sessions, and the older SSE transport. In each, tool calls and four calls at once worked, the third identical failure got the loop warning, and the call past the budget was refused.

The SSE setup hung at first. The refusal went out as the answer to the request, and those clients only listen on their event stream. It now goes there too.

## What the benchmarks changed

Writing them turned up problems in v0.3.0, all in code that was new in that release. They're fixed in v0.3.1. If you use `--state-db` on v0.3.0, upgrade.

- **Absurd token counts crashed the shared ledger.** A provider reply claiming, say, 10³⁰ tokens overflowed SQLite's integers. The client could get no answer, and money stayed on hold. Counts above a billion are now ignored, and one charge can't exceed $1 million.
- **Broken Unicode in a model or tool name did the same.** It's now replaced before it's stored.
- **Secret scanning was slow on long conversations.** It added about 350 ms to the 3.5 MB request, and now adds about 26 ms.

An earlier fuzz run, on v0.2.1, also reported 80,000 cases without a crash. It was true then, but it predated the shared ledger, so it said nothing about v0.3.0.
