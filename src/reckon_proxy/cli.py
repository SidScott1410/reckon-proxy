"""Command line: `wrap` runs the proxy, `verify` checks a receipt's signature."""

from __future__ import annotations

import argparse
import json
import os
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path

from . import __version__, receipt
from .mcp_wrapper import Config, Guard, log, run
from .policy import Policy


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


def _names(text: str) -> list[str]:
    return [part.strip() for part in text.split(",") if part.strip()]


def _count(text: str) -> int:
    if not text.isdecimal():
        raise argparse.ArgumentTypeError(f"expected a whole number of 0 or more, got '{text}'")
    return int(text)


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
    wrap.add_argument(
        "--receipt-out", type=Path, metavar="PATH", help="write a JSON receipt on exit (a directory: one per session)"
    )

    verify = sub.add_parser("verify", help=f"check a receipt's signature with ${receipt.KEY_ENV}")
    verify.add_argument("receipt", type=Path)
    sub.add_parser("gateway", help="HTTP gateway for LLM APIs (planned for v0.2.0)")
    return parser


def _wrap(args: argparse.Namespace, command: list[str]) -> int:
    guard = Guard(
        Config(
            budget_usd=args.budget_usd,
            costs=dict(args.cost),
            default_cost=args.default_cost,
            max_repeats=args.max_repeats,
            on_loop=args.on_loop,
            loop_cooldown_s=args.loop_cooldown,
            policy=Policy(args.deny_tools, args.allow_paths, args.path_args),
        )
    )
    try:
        code, reason = run(command, guard)
    except OSError as exc:
        log(f"could not start {command[0]}: {exc.strerror}")
        return 127

    # Only the program's name: its arguments often hold tokens and local paths.
    signed = receipt.sign(guard.receipt(Path(command[0]).name, reason), os.environ.get(receipt.KEY_ENV))
    calls, blocked = signed["calls"], sum(signed["calls"]["blocked"].values())
    cap = "" if args.budget_usd is None else f" of ${args.budget_usd}"
    log(
        f"${signed['spent_usd']:.2f}{cap} | {calls['forwarded']} calls, {calls['failed']} failed, {blocked} blocked"
        f" | {len(signed['loops'])} loops"
    )
    if args.receipt_out:
        try:
            log(f"receipt: {receipt.write(signed, args.receipt_out)}")
        except OSError as exc:
            log(f"could not write the receipt ({exc.strerror}): {json.dumps(signed)}")
            return code or 1
    return code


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
    if args.subcommand == "gateway":
        log("the gateway is planned for v0.2.0 and does not exist yet; `wrap` works today")
        return 2
    if args.subcommand == "verify":
        return _verify(args.receipt)
    if os.name != "posix":
        parser.error("wrap needs macOS or Linux")
    if not command:
        parser.error("wrap needs a command after --, for example: reckon-proxy wrap -- my-mcp-server")
    if args.receipt_out and not args.receipt_out.parent.is_dir():
        parser.error(f"--receipt-out: {args.receipt_out.parent} is not a directory")
    return _wrap(args, command)


if __name__ == "__main__":
    sys.exit(main())
