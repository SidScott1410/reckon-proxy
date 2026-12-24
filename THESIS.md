# Pre-Flight Enforcement: Why Agent Spend, Security, and Loops Must Be Governed on the Wire

*Research PM memo · Sidney Scott, Reckon Research · December 2026 · written for v0.3, updated for v0.5*

*The full argument for both tiers is in [The Oversight Tax](https://github.com/SidScott1410/reckon-mcp/blob/main/papers/01-the-oversight-tax-positioning.md), and the full evidence in [Methodology and Results](https://github.com/SidScott1410/reckon-mcp/blob/main/papers/02-reckon-methodology-and-results.md).*

**In short.** There are two ways to keep an autonomous agent within bounds. You can tell it where it stands and trust it to correct itself, or you can stand between it and the world and refuse. They fix different failures. Advice helps an agent that is confused. Only refusal holds when the agent is wrong, hijacked, or one of twelve spending from the same wallet. The place to refuse is the transport, before the call goes out, because that is the one place every client has in common.

- **It holds under contention.** Twelve processes raced for a $1.00 budget 20 times. Each race stopped at 142 calls and $0.994.
- **It costs little.** A charge takes 0.05 ms. The gateway adds 7 ms to a 3.5 MB request, or 42 ms when it also scans for secrets.
- **Enforcement is measured; outcomes come next.** These results are from local mocks. Whether agents finish more work or waste less money in real use is the next milestone, in live sessions registered in advance.

## Two failure modes

[reckon-mcp](https://github.com/SidScott1410/reckon-mcp/blob/main/THESIS.md) argues that agents need *economic proprioception*: a running sense of what they have spent and whether it bought anything. That is a signal inside the context window. It works by persuasion, and its evidence shows both the value and the edge of that. Its circuit breaker halved the spread of session length on a planted loop and left the average alone. Opus ignored a cheaper worker in 10 of 10 tasks when it was only offered one, and used it in 14 of 15 once the instructions were firm.

Fourteen of fifteen is an excellent result for advice. It is not a property you would accept from a spending limit.

![Two-tier architecture: reckon-mcp informs the agent from inside the loop, and reckon-proxy refuses calls on the wire](assets/two-tier.svg)

| | In context (`reckon-mcp`) | On the wire (`reckon-proxy`) |
|---|---|---|
| The failure | The agent lost track | The agent is about to do something it must not |
| The mechanism | Facts, fed back mid-session | A check between the call and its effect |
| Needs the model to cooperate | Yes | No |
| Good at | Explaining *why* it's stuck, and changing approach | Budgets, credentials, forbidden tools and paths |
| Fails when | The model reads the warning and carries on | The traffic doesn't pass through it |

The second kind is an invariant, and it has a simple test: **does it still hold if the model does its worst?** A budget in a prompt fails that test. So does a rule against printing keys, if the agent has the key.

Neither replaces the other. A refusal says no, but not what to try next. An agent with only invariants hits walls, and one with only advice can walk through them. So a refusal here is also written for the model: it says which rule applied, that the user set it, and what to do instead.

### Why before, and not after

Some mistakes can be undone. A bad edit has `git checkout`. Three can't: money spent, a secret disclosed, a record deleted. For those a perfect log is a perfect post-mortem. The check has to run before the call leaves, which means the money has to be set aside before the price is known. That is why the gateway holds an estimate first and settles it from the provider's own token counts.

It is also where the design is weakest. The length of a reply isn't known in advance, so by default an accepted request may finish past the cap, and the next one is refused. `--reserve-output` closes the gap by holding the worst case, which needs a bigger budget. The proxy makes you choose, because there is no setting that is both tight and free.

## Why the transport

A tool that governs agents has to attach somewhere. The obvious place is the transcript the client writes, and for a single client it's a good one: reckon-mcp reads Claude Code's, and sees every token and built-in tool. It doesn't carry over to a fleet.

- **A transcript is private.** Its format is undocumented and changes without notice. Claude Code, Codex CLI, Cursor and a script on an SDK each keep their own, or none.
- **A transcript is late.** It records what happened. Nothing that reads one can prevent the call it's reading about.
- **A protocol is public.** MCP over stdio and HTTP, and the Anthropic, OpenAI and Gemini APIs, are documented, versioned and shared by every client that wants to work with them.
- **A protocol is a chokepoint.** One process can hold the only copy of a key, and one file can hold the only copy of a balance.

So reckon-proxy has two halves, one for each wire. `wrap` speaks JSON-RPC over stdio in front of an MCP server, and since v0.5.0 `wrap-http` does the same for remote ones. `gateway` speaks HTTP and SSE in front of the model APIs. Neither has code to integrate with a client; you change a command or a base URL. A few allowances exist where clients differ, such as how Codex CLI reports a failed command.

Coverage so far: Claude Code has gone through both halves, Codex CLI through the gateway, and the official Python SDKs through theirs, all against mocks. Cursor is untested.

The transport has blind spots, and they are the transcript's strengths. `wrap` can't see a client's built-in shell. The gateway sees only what built-in tools return, after they run. And an agent that isn't pointed at the proxy isn't governed by it. For that last case the backstop is the provider's own spending limit, which should stay on.

## What v0.3 shows

Measured on one Apple M4 against local mocks. [Methods and raw results](docs/BENCHMARKS.md).

**One balance, many spenders.** Every agent that names the same `--state-db` draws on one SQLite file. The check and the charge happen in one `BEGIN IMMEDIATE` transaction, so two processes can't both see the last dollar. Twelve processes, a $1.00 cap, $0.007 a call: 142 calls and $0.994, in each of 20 races. An uncontended charge takes 0.05 ms at the median. If a process is killed, the next one to open the file counts what the dead one had on hold. If the file can't be read, nothing that costs money is sent.

**A key the agent never holds.** With `--upstream-key-env`, the gateway reads the real key and the agent gets a dummy. An injected prompt can't leak what isn't in the session. It isn't isolation: an agent running as the same user could still look for the key elsewhere on the machine.

**Secrets stopped on the way out.** `--block-secrets` checks tool arguments in `wrap` and whole conversations in `gateway`, and refuses before anything is sent. It knows the shapes of common keys. A password, or a key that has been encoded, has no shape and gets through.

**Code read as code.** `--code-policy` parses the Python an agent wants to write. `from os import system as s` is caught, and the word `eval(` in a comment isn't. Other languages are matched line by line, which is easier to fool.

In the benchmark, 125 calls that plainly broke one of five rules were all refused, and none reached the server. That shows a refusal holds. It doesn't show that every bad call is recognized.

The most useful result was a failure. The 80,000-case fuzz test, run on v0.3.0's new ledger for the first time after release, crashed it: a malformed provider reply could overflow a balance and leave money on hold. The bugs are fixed in v0.3.1 and the test now passes. The lesson is general. **An enforcement point is a new thing that can fail**, and it has to be attacked harder than the agents it governs.

## Open questions

In priority order:

1. **Does it help?** Refusals hold. The open question is how agents behave after one: whether they stop and report, as the message asks, or burn tokens looking for a way around. This needs live sessions with and without the proxy, registered in advance.
2. **False stops.** How often does a budget, loop or code rule refuse work the user wanted? The loop rule ignores timestamps and needs identical failures, but its threshold of three is a starting point and not a measured optimum.
3. **Can a change be tried before it's allowed?** A static check sees what code says. Since v0.4.0, `--worktree-check` applies a proposed change in a throwaway `git worktree` and runs the project's own tests there. What's open is whether it helps: how often it stops a real mistake, and how often it refuses a step that only works together with the next one. It also isn't a sandbox: the code still runs as you.
4. **Can the cheapest capable model be predicted?** The gateway sees the request before it's sent, so it can route it. Since v0.5.0, `--route-policy` does, with fixed rules on length, files, code, failures and words. The mechanism works: it moves small tasks, never to a dearer model, and goes back when the cheaper one fails. Whether the guess is any *good* is unmeasured. A wrong one costs twice, the failed attempt and the retry, and a quiet wrong answer costs more than either. Switching models mid-conversation also gives up the prompt cache. The simple baseline to beat is a cheap model first, with a check, and an expensive one on failure.
5. **Who watches the proxy?** Receipts can be signed with a shared key, which shows that a file hasn't changed since, but not that all the traffic went through. Proving that needs the provider's records on the other side.

[The Missing Meter](https://themissingmeter.org)'s bet is that whoever meters the work defines the business. This is the other half of it: a meter that can't stop the flow is a report. **Governance is a meter with a valve.**
