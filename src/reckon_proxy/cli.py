"""Command line: `wrap` proxies an MCP server, `gateway` proxies LLM APIs, `status` and `ui` show a budget they share,
and `verify` checks a receipt."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import __version__, gateway, receipt, ui
from .ledger import LedgerError, StateDB
from .mcp_wrapper import Config, Guard, log, run
from .policy import CodePolicy, Policy
from .pricing import PriceBook, tokenprice_records
from .secrets import SecretGuard


def _usd(text: str) -> Decimal:
    try:
        value = Decimal(text)
    except InvalidOperation:
        value = Decimal("nan")
    if not value.is_finite() or value < 0:
        raise argparse.ArgumentTypeError(f"expected a dollar amount of 0 or more, got '{text}'")
    return value


def _price(text: str) -> tuple[str, Decimal]:
    tool, sep, usd = text.rpartition("=")
    if not sep or not tool:
        raise argparse.ArgumentTypeError(f"expected TOOL=USD, got '{text}'")
    return tool, _usd(usd)


def _token_price(text: str) -> tuple[str, tuple[Decimal, ...]]:
    model, _, figures = text.rpartition("=")
    prices = tuple(_usd(part) for part in figures.split(","))
    if not model or len(prices) not in (2, 3):
        raise argparse.ArgumentTypeError(f"expected MODEL=IN,OUT or MODEL=IN,OUT,CACHED, got '{text}'")
    return model, prices


def _upstream(text: str) -> str:
    try:
        url = urlsplit(text)
        host, _ = url.hostname, url.port
    except ValueError:
        host = None
    if not host or url.scheme not in ("http", "https") or url.query or url.fragment:
        raise argparse.ArgumentTypeError(f"expected a URL such as https://api.example.com, got '{text}'")
    if url.scheme == "http" and host not in ("127.0.0.1", "localhost", "::1"):
        raise argparse.ArgumentTypeError("API keys would travel unencrypted: use https, or http to this machine only")
    return text


def _port(text: str) -> int:
    if not text.isdecimal() or int(text) > 65535:
        raise argparse.ArgumentTypeError(f"expected a port, got '{text}'")
    return int(text)


def _names(text: str) -> list[str]:
    return [part.strip() for part in text.split(",") if part.strip()]


def _count(text: str) -> int:
    if not text.isdecimal():
        raise argparse.ArgumentTypeError(f"expected a whole number of 0 or more, got '{text}'")
    return int(text)


def _regex(text: str) -> str:
    try:
        re.compile(text)
    except re.error as exc:
        raise argparse.ArgumentTypeError(f"not a regular expression: {exc}") from None
    return text


def _existing(text: str) -> Path:
    if not Path(text).exists():
        raise argparse.ArgumentTypeError(f"there is no '{text}'")
    return Path(text).resolve()


def _key_source(text: str) -> tuple[str, str]:
    """[PROVIDER=]VARIABLE. Returns the provider and the key, and never puts the key in a message."""
    provider, _, variable = text.rpartition("=")
    value = os.environ.get(variable, "").strip()
    if not value:
        raise argparse.ArgumentTypeError(f"${variable} is not set")
    if not value.isascii() or not value.isprintable() or " " in value or len(value) < 8:
        raise argparse.ArgumentTypeError(f"${variable} does not hold an API key")
    if not provider:
        # Sending one provider's key to the other would leak it, so this has to be certain.
        if value.startswith("sk-ant-"):
            provider = gateway.ANTHROPIC
        elif value.startswith("sk-"):
            provider = gateway.OPENAI
        else:
            raise argparse.ArgumentTypeError(
                f"can't tell whose key ${variable} is: write anthropic={variable} or openai={variable}"
            )
    if provider not in (gateway.ANTHROPIC, gateway.OPENAI):
        raise argparse.ArgumentTypeError(f"expected anthropic={variable} or openai={variable}, got '{text}'")
    return provider, value


def _shared_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--state-db", type=Path, metavar="PATH", help="share one budget and event log with everything that names it"
    )
    secret = parser.add_mutually_exclusive_group()
    secret.add_argument("--block-secrets", action="store_true", help="refuse anything that contains a credential")
    secret.add_argument("--redact-secrets", action="store_true", help="mask credentials and go on")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="reckon-proxy", description=__doc__)
    parser.add_argument("--version", action="version", version=f"reckon-proxy {__version__}")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    wrap = sub.add_parser(
        "wrap",
        help="proxy a stdio MCP server",
        usage="reckon-proxy wrap [options] -- <command> [args...]",
    )
    money = wrap.add_argument_group("budget")
    money.add_argument("--budget-usd", type=_usd, metavar="USD", help="refuse any paid call that would pass this total")
    money.add_argument(
        "--cost", type=_price, action="append", default=[], metavar="TOOL=USD", help="price of one call (repeatable)"
    )
    money.add_argument(
        "--default-cost",
        type=_usd,
        default=Decimal("0.01"),
        metavar="USD",
        help="price of a call to any tool without --cost (default: 0.01, a placeholder)",
    )
    loops = wrap.add_argument_group("loops")
    loops.add_argument(
        "--max-repeats", type=_count, default=3, metavar="N", help="identical failures that make a loop (0: off)"
    )
    loops.add_argument(
        "--on-loop", choices=["warn", "block"], default="warn", help="add a warning, or also refuse the next repeat"
    )
    loops.add_argument(
        "--loop-cooldown", type=_count, default=60, metavar="SECONDS", help="how long --on-loop block lasts"
    )
    policy = wrap.add_argument_group("policy")
    policy.add_argument(
        "--deny-tools", type=_names, action="extend", default=[], metavar="GLOBS", help="comma-separated tool names"
    )
    policy.add_argument(
        "--allow-paths", type=_names, action="extend", default=[], metavar="GLOBS", help="paths calls may name"
    )
    policy.add_argument(
        "--path-args", type=_names, action="extend", default=[], metavar="NAMES", help="more arguments that hold paths"
    )
    policy.add_argument(
        "--code-policy",
        action=argparse.BooleanOptionalAction,
        help="refuse unsafe code in file writes (on by default with --allow-paths or --deny-patterns)",
    )
    policy.add_argument(
        "--deny-patterns",
        type=_regex,
        action="append",
        default=[],
        metavar="REGEX",
        help="text that files may not be given (repeatable)",
    )
    policy.add_argument(
        "--semgrep-config", type=_existing, metavar="PATH", help="also check file writes with semgrep and these rules"
    )
    _shared_options(wrap)
    wrap.add_argument(
        "--receipt-out", type=Path, metavar="PATH", help="write a JSON receipt on exit (a directory: one per session)"
    )

    verify = sub.add_parser("verify", help=f"check a receipt's signature with ${receipt.KEY_ENV}")
    verify.add_argument("receipt", type=Path)

    gate = sub.add_parser(
        "gateway", help="proxy the Anthropic Messages, OpenAI Chat Completions and OpenAI Responses APIs"
    )
    gate.add_argument("--port", type=_port, default=4810, help="port on 127.0.0.1 (default: 4810; 0 picks a free one)")
    gate.add_argument("--budget-usd", type=_usd, metavar="USD", help="refuse new requests once this is spent")
    gate.add_argument(
        "--price",
        type=_token_price,
        action="append",
        default=[],
        metavar="MODEL=IN,OUT[,CACHED]",
        help="dollars per million tokens (repeatable)",
    )
    gate.add_argument(
        "--live-prices", action="store_true", help="fetch current prices with the tokenprice package, if installed"
    )
    gate.add_argument(
        "--max-repeats", type=_count, default=3, metavar="N", help="identical failures that make a loop (0: off)"
    )
    gate.add_argument(
        "--on-loop", choices=["warn", "block"], default="warn", help="add a warning, or also stop the next repeat"
    )
    gate.add_argument(
        "--reserve-output",
        action="store_true",
        help="hold the cost of the longest reply a request allows, so that replies can't pass the budget either",
    )
    gate.add_argument(
        "--upstream-key-env",
        type=_key_source,
        action="append",
        default=[],
        metavar="[PROVIDER=]VAR",
        help="use the API key in this variable instead of the client's (repeatable, for anthropic and openai)",
    )
    _shared_options(gate)
    gate.add_argument("--anthropic-upstream", type=_upstream, default="https://api.anthropic.com", metavar="URL")
    gate.add_argument("--openai-upstream", type=_upstream, default="https://api.openai.com", metavar="URL")
    gate.add_argument(
        "--receipt-out", type=Path, metavar="PATH", help="write a JSON receipt on exit (a directory: one per session)"
    )

    status = sub.add_parser("status", help="show the budget and totals in a state database")
    status.add_argument("--state-db", type=Path, metavar="PATH", required=True)
    status.add_argument("--json", action="store_true", help="print everything as JSON")
    status.add_argument("--set-budget-usd", type=_usd, metavar="USD", help="change the budget for everyone who uses it")

    page = sub.add_parser("ui", help="show a state database in a local web page, live")
    page.add_argument("--state-db", type=Path, metavar="PATH", required=True)
    page.add_argument("--port", type=_port, default=4811, help="port on 127.0.0.1 (default: 4811; 0 picks a free one)")
    return parser


def _secret_guard(args: argparse.Namespace, *known: str) -> SecretGuard | None:
    return SecretGuard(args.redact_secrets, known) if args.block_secrets or args.redact_secrets else None


def _shared(state: StateDB) -> dict[str, Any]:
    """The state of the shared budget, for the receipt of one session."""
    try:
        now = state.balance()
    except sqlite3.Error as exc:
        return {"error": str(exc)}
    budget = None if now.budget is None else float(now.budget)
    log(f"shared: ${now.committed:.4f}" + ("" if now.budget is None else f" of ${now.budget.normalize():f}"))
    return {"spent_usd": float(now.spent), "reserved_usd": float(now.reserved), "budget_usd": budget}


def _wrap(args: argparse.Namespace, command: list[str], state: StateDB | None) -> int:
    code = None
    if args.code_policy or args.code_policy is None and (args.allow_paths or args.deny_patterns or args.semgrep_config):
        code = CodePolicy(args.deny_patterns, str(args.semgrep_config) if args.semgrep_config else None)
    guard = Guard(
        Config(
            budget_usd=args.budget_usd,
            costs=dict(args.cost),
            default_cost=args.default_cost,
            max_repeats=args.max_repeats,
            on_loop=args.on_loop,
            loop_cooldown_s=args.loop_cooldown,
            policy=Policy(args.deny_tools, args.allow_paths, args.path_args, code),
            secrets=_secret_guard(args),
            state=state,
        )
    )
    try:
        code, reason = run(command, guard)
    except OSError as exc:
        log(f"could not start {command[0]}: {exc.strerror}")
        return 127

    # Only the program's name: its arguments often hold tokens and local paths.
    body = guard.receipt(Path(command[0]).name, reason)
    if state:
        body["shared"] = _shared(state)
    signed = receipt.sign(body, os.environ.get(receipt.KEY_ENV))
    calls, blocked = signed["calls"], sum(signed["calls"]["blocked"].values())
    cap = "" if args.budget_usd is None else f" of ${args.budget_usd}"
    log(
        f"${signed['spent_usd']:.2f}{cap} | {calls['forwarded']} calls, {calls['failed']} failed, {blocked} blocked"
        f" | {len(signed['loops'])} loops"
    )
    return code if _save(signed, args.receipt_out) else code or 1


def _save(signed: dict[str, Any], out: Path | None) -> bool:
    if out:
        try:
            log(f"receipt: {receipt.write(signed, out)}")
        except OSError as exc:
            log(f"could not write the receipt ({exc.strerror}): {json.dumps(signed)}")
            return False
    return True


def _gateway(args: argparse.Namespace, state: StateDB | None) -> int:
    records = []
    if args.live_prices:
        try:
            records = tokenprice_records()
        except ImportError:
            log("--live-prices needs the tokenprice package: https://github.com/SidScott1410/tokenprice")
            return 2
        except (OSError, ValueError) as exc:
            log(f"could not fetch live prices, using the bundled ones: {exc}")
    book = PriceBook(dict(args.price), records)
    if records:
        log(f"live prices for {book.live} models from tokenprice")
    ledger = gateway.Ledger(
        gateway.Config(
            book=book,
            budget_usd=args.budget_usd,
            max_repeats=args.max_repeats,
            on_loop=args.on_loop,
            anthropic_upstream=args.anthropic_upstream,
            openai_upstream=args.openai_upstream,
            keys=dict(args.upstream_key_env),
            secrets=_secret_guard(args, *(key for _, key in args.upstream_key_env)),
            reserve_output=args.reserve_output,
            state=state,
        )
    )
    try:
        reason = gateway.serve(args.port, ledger)
    except OSError as exc:
        log(f"could not listen on port {args.port}: {exc.strerror}")
        return 1
    body = ledger.receipt(reason)
    if state:
        body["shared"] = _shared(state)
    signed = receipt.sign(body, os.environ.get(receipt.KEY_ENV))
    cap = "" if args.budget_usd is None else f" of ${args.budget_usd}"
    requests, blocked = signed["requests"], sum(signed["requests"]["blocked"].values())
    log(
        f"${signed['spent_usd']:.4f}{cap} | {requests['forwarded']} requests, {blocked} refused"
        f" | {len(signed['loops'])} loops"
    )
    return 0 if _save(signed, args.receipt_out) else 1


def _status(args: argparse.Namespace) -> int:
    state = StateDB(args.state_db, "status", create=False)
    if args.set_budget_usd is not None:
        state.set_budget(args.set_budget_usd)
    s = state.snapshot()
    if args.json:
        print(json.dumps(s, indent=2))
        return 0
    used, budget = s["spent_usd"] + s["reserved_usd"], s["budget_usd"]
    print(f"${used:.4f}" + (" used, no budget set" if budget is None else f" of ${budget:g} used"))
    print(f"  spent ${s['spent_usd']:.4f}, on hold ${s['reserved_usd']:.4f}")
    running = [f"{x['kind']} (pid {x['pid']})" for x in s["sessions"]]
    print(f"  running: {', '.join(running) or 'nothing'}")
    for title, rows in (("Models", s["models"]), ("MCP tools", s["tools"])):
        if rows:
            print(f"\n{title:<40}{'calls':>7}{'failed':>8}{'blocked':>9}{'cost':>12}")
            for r in rows:
                name = "".join(c if c.isprintable() else "?" for c in r["name"])  # it may hold terminal codes
                cost = f"${r['cost_usd']:.4f}"
                print(f"  {name[:37]:<38}{r['calls']:>7}{r['failed']:>8}{r['blocked']:>9}{cost:>12}")
    notable = {k: n for k, n in s["events"].items() if k.endswith(("_block", "_warning", "_redacted", "recovered"))}
    if notable:
        print("\n" + ", ".join(f"{k.replace('_', ' ')}: {n}" for k, n in notable.items()))
    return 0


def _ui(args: argparse.Namespace) -> int:
    state = StateDB(args.state_db, "ui")
    try:
        ui.serve(args.port, state)
    except OSError as exc:
        log(f"could not listen on port {args.port}: {exc.strerror}")
        return 1
    return 0


def _verify(path: Path) -> int:
    key = os.environ.get(receipt.KEY_ENV)
    if not key:
        log(f"set {receipt.KEY_ENV} to the key the receipt was signed with")
        return 2
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        log(f"could not read {path}: {exc}")
        return 2
    good = isinstance(data, dict) and receipt.verify(data, key)
    print("valid" if good else "INVALID: unsigned, changed, or signed with another key")
    return 0 if good else 1


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    # Split by hand: argparse has treated "--" before a command differently across Python versions.
    split = argv.index("--") if "--" in argv else len(argv)
    options, command = argv[:split], argv[split + 1 :]
    parser = _parser()
    args = parser.parse_args(options)
    if args.subcommand == "verify":
        return _verify(args.receipt)
    if os.name != "posix":
        parser.error("reckon-proxy needs macOS or Linux")
    try:
        if args.subcommand == "status":
            return _status(args)
        if args.subcommand == "ui":
            return _ui(args)
    except (LedgerError, OSError, sqlite3.Error) as exc:
        log(f"can't use the state database: {exc}")
        return 2
    if args.receipt_out and not args.receipt_out.parent.is_dir():
        parser.error(f"--receipt-out: {args.receipt_out.parent} is not a directory")
    if args.subcommand == "wrap":
        if not command:
            parser.error("wrap needs a command after --, for example: reckon-proxy wrap -- my-mcp-server")
        if args.semgrep_config and args.code_policy is False:
            parser.error("--semgrep-config is part of --code-policy")
        if args.semgrep_config and not shutil.which("semgrep"):
            parser.error("--semgrep-config needs semgrep on your PATH: https://semgrep.dev/docs/getting-started")
    state = None
    if args.state_db:
        try:
            state = StateDB(args.state_db, args.subcommand, args.budget_usd)
        except (LedgerError, OSError, sqlite3.Error) as exc:
            log(f"can't use the state database: {exc}")
            return 2
    try:
        return _wrap(args, command, state) if args.subcommand == "wrap" else _gateway(args, state)
    finally:
        if state:
            try:
                state.close()
            except sqlite3.Error as exc:
                log(f"could not close the state database: {exc}")


if __name__ == "__main__":
    sys.exit(main())
