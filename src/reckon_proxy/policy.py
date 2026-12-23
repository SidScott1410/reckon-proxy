"""Deterministic tool-call policy: denied tool names, and globs that path arguments must stay inside.

This checks what a call says, not what the server does with it. A shell command inside a string
argument is not parsed, so this is a guardrail and not a sandbox.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from typing import Any
from urllib.parse import unquote, urlsplit

PATH_KEYS = frozenset(
    "path paths file files filename filepath file_path file_paths dir directory folder cwd root "
    "source src destination dest target_file old_path new_path notebook_path relative_workspace_path uri".split()
)
_WILDCARD = re.compile(r"[*?]")


def _snake(key: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key).replace("-", "_").lower()


def _resolve(path: str) -> str:
    """Absolute, with `~`, `..` and symlinks resolved, so none of them can step outside an allowed glob."""
    return os.path.realpath(os.path.expanduser(path))


def _compile(glob: str) -> re.Pattern[str]:
    """`*` and `?` stop at a slash, `**` does not. A pattern also covers everything below what it matches."""
    parts = os.path.expanduser(glob).split("/")
    split = next((i for i, part in enumerate(parts) if _WILDCARD.search(part)), len(parts))
    # Resolve the fixed part exactly as arguments are resolved, or /tmp would never match /private/tmp.
    base = _resolve("/".join(parts[:split]) or ("/" if glob.startswith("/") else "."))
    out = re.escape(base.rstrip("/"))
    for part in parts[split:]:
        if part == "**":
            out += r"(?:/.*)?"
        elif part:
            piece = re.escape(part).replace(r"\*\*", ".*").replace(r"\*", "[^/]*").replace(r"\?", "[^/]")
            out += "/" + piece
    return re.compile(f"{out}(?:/.*)?", re.DOTALL)


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _paths(args: Any, keys: frozenset[str]) -> Iterator[str]:
    """Every string under a path-like key at any depth, and every file:// URI wherever it appears."""
    if isinstance(args, dict):
        for key, value in args.items():
            if _snake(key) in keys:
                yield from _strings(value)
            elif isinstance(value, str) and value.lower().startswith("file:"):
                yield value
            if isinstance(value, (dict, list)):
                yield from _paths(value, keys)
    elif isinstance(args, list):
        for item in args:
            if isinstance(item, str) and item.lower().startswith("file:"):
                yield item
            elif isinstance(item, (dict, list)):
                yield from _paths(item, keys)


@dataclass
class Policy:
    deny_tools: Iterable[str] = ()
    allow_paths: Iterable[str] = ()
    path_args: Iterable[str] = ()  # extra argument names to treat as paths
    _allowed: list[re.Pattern[str]] = field(init=False)
    _keys: frozenset[str] = field(init=False)

    def __post_init__(self) -> None:
        self.deny_tools = tuple(self.deny_tools)
        self._allowed = [_compile(glob) for glob in self.allow_paths]
        self._keys = PATH_KEYS | {_snake(key) for key in self.path_args}

    def check(self, tool: str, args: Any) -> str | None:
        """Why this call is refused, or None if it may go ahead."""
        for pattern in self.deny_tools:
            if fnmatchcase(tool, pattern):
                return f"tool '{tool}' is denied by --deny-tools"
        return self.check_paths(args)

    def check_paths(self, args: Any) -> str | None:
        if not self._allowed:
            return None
        for raw in _paths(args, self._keys):
            if not self._inside(raw):
                return f"path '{raw}' is outside --allow-paths"
        return None

    def _inside(self, raw: str) -> bool:
        path = raw
        try:
            if raw.lower().startswith("file:"):
                uri = urlsplit(raw)
                if uri.netloc not in ("", "localhost"):
                    return False  # file://etc/passwd: servers disagree about what this names
                path = unquote(uri.path)
            elif re.match(r"[a-zA-Z][a-zA-Z0-9+.-]+://", raw):
                return True  # https:// and friends are not files
            resolved = _resolve(path)
        except ValueError:  # a malformed URI, a null byte, or text no file name can hold
            return False
        return "\0" not in path and any(p.fullmatch(resolved) for p in self._allowed)
