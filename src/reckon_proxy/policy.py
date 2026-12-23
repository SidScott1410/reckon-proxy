"""Deterministic tool-call policy: denied tool names, globs that path arguments must stay inside, and code that a
call may not write.

This checks what a call says, not what the server does with it. A shell command inside a string
argument is not parsed, so this is a guardrail and not a sandbox.
"""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import warnings
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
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


def _climbing(args: Any, keys: frozenset[str], key: str = "") -> Iterator[str]:
    """Arguments that are a path which climbs, under a name that --allow-paths doesn't look at."""
    if isinstance(args, dict):
        for k, v in args.items():
            yield from _climbing(v, keys, _snake(k))
    elif isinstance(args, list):
        for item in args:
            yield from _climbing(item, keys, key)
    elif isinstance(args, str) and key not in keys and key not in _CODE_KEYS and key not in _CODE_KEYS.values():
        if len(args) < 4096 and not re.search(r"\s", args) and _climbs(args):
            yield args


# Code that a call wants to write.

# Arguments that hold it, and the one next to them, if any, with the text being replaced
_CODE_KEYS = {
    "content": None, "contents": None, "file_text": None, "code": None, "new_source": None, "insert_text": None,
    "new_string": "old_string", "new_str": "old_str", "new_text": "old_text", "patch": None, "diff": None,
}  # fmt: skip
_EDIT_KEYS = {"new_source", "insert_text", "new_string", "new_str", "new_text", "patch", "diff"}
_FILE_KEYS = PATH_KEYS - {"uri", "cwd", "root", "dir", "directory", "folder"}
_PROSE = frozenset(".md .markdown .rst .txt .adoc .json .jsonl .csv .tsv .lock .log .svg .xml .toml .ini .cfg".split())
_PYTHON = frozenset((".py", ".pyi", ".pyw", ".ipynb"))

_SQL = re.compile(
    r"\s*(?:SELECT\s.+?\sFROM\s|INSERT\s+INTO\s|UPDATE\s+\S+\s+SET\s|DELETE\s+FROM\s|(?:DROP|ALTER|TRUNCATE)\s+TABLE\s)",
    re.DOTALL,
)
_SQL_ANY_CASE = re.compile(_SQL.pattern, re.IGNORECASE | re.DOTALL)  # for text that is certainly a query
_QUERY_CALLS = {"execute", "executemany", "executescript", "raw", "text", "read_sql", "read_sql_query"}
# For other languages, and for Python that doesn't parse. One line at a time, with comments taken out.
_SINKS = [
    ("eval", re.compile(r"(?<![\w.$])eval\s*\(")),
    ("exec", re.compile(r"(?<![\w.$])exec\s*\((?!\s*\))")),
    ("new Function", re.compile(r"\bnew\s+Function\s*\(")),
    ("os.system", re.compile(r"\bos\.(?:system|popen)\s*\(")),
    ("shell=True", re.compile(r"\bshell\s*[=:]\s*(?:True|true)\b")),
    ("pickle", re.compile(r"\b(?:c?[Pp]ickle|dill)\.(?:loads?|Unpickler)\s*\(")),
    ("yaml.load", re.compile(r"\byaml\.(?:unsafe_load|load)(?:_all)?\s*\((?!.*Safe)")),
    ("verify=False", re.compile(r"\bverify\s*=\s*False\b|\brejectUnauthorized\s*:\s*false\b")),
    ("httponly=False", re.compile(r"\bhttp_?only\s*[=:]\s*false\b", re.IGNORECASE)),
    (
        "SQL built from strings",
        re.compile(
            r"""[`"'](?:SELECT\s[^`"']*?\sFROM\s|INSERT\s+INTO\s|UPDATE\s+\S+\s+SET\s|DELETE\s+FROM\s)"""
            r"""(?:[^`]*\$\{|[^"']*["']\s*\+|[^"']*["']\s*(?:%|\.format\())""",
            re.IGNORECASE,
        ),
    ),
]
_COMMENT = re.compile(r"^\s*(?:#|//|\*|/\*).*|\s(?:#|//)\s.*")
_SAFE_LOADERS = {"SafeLoader", "CSafeLoader", "BaseLoader", "CBaseLoader"}
_OPENERS = {"open", "io.open", "Path", "pathlib.Path"}


@dataclass(frozen=True)
class _Finding:
    rule: str
    first: int  # lines, from 1
    last: int


class _Sinks(ast.NodeVisitor):
    """Dangerous calls in Python code, whatever name they were imported under."""

    def __init__(self, tree: ast.AST) -> None:
        self.found: list[_Finding] = []
        self._names: dict[str, str] = {}
        self._sql = _SQL
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self._names.update({a.asname: a.name for a in node.names if a.asname})
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                self._names.update({a.asname or a.name: f"{node.module}.{a.name}" for a in node.names})
        self.visit(tree)

    def _add(self, rule: str, node: ast.expr | ast.stmt) -> None:
        self.found.append(_Finding(rule, node.lineno, node.end_lineno or node.lineno))

    def _name(self, node: ast.AST) -> str:
        """The full dotted name, or as much of it as can be known."""
        if isinstance(node, ast.Name):
            return self._names.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            return f"{self._name(node.value)}.{node.attr}"
        if isinstance(node, ast.Call):  # __import__("os").system, importlib.import_module("os").system
            if self._name(node.func) in ("__import__", "importlib.import_module") and node.args:
                return str(getattr(node.args[0], "value", ""))
            if self._name(node.func) == "getattr" and len(node.args) > 1:
                return f"{self._name(node.args[0])}.{getattr(node.args[1], 'value', '')}"
        return ""

    def _sink(self, node: ast.expr) -> None:
        name = self._name(node).removeprefix("builtins.").removeprefix("__builtins__.")
        module, _, attr = name.rpartition(".")
        if name in ("eval", "exec"):
            self._add(name, node)
        elif name in ("os.system", "os.popen", "subprocess.getoutput", "subprocess.getstatusoutput",
                      "asyncio.create_subprocess_shell"):  # fmt: skip
            self._add(name, node)
        elif module in ("pickle", "cPickle", "_pickle", "dill") and attr in ("load", "loads", "Unpickler"):
            self._add(f"pickle.{attr}", node)
        elif name in ("yaml.unsafe_load", "yaml.unsafe_load_all"):
            self._add(name, node)

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):  # any use, so that f = eval; f(x) counts
            self._sink(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if isinstance(node.ctx, ast.Load):
            self._sink(node)
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            if isinstance(target, ast.Attribute):
                self._option(target.attr, node.value, node)
            elif isinstance(target, ast.Name) and isinstance(node.value, ast.Tuple) and len(node.value.elts) == 1:
                self._option(target.id, node.value.elts[0], node)  # "shell=True," on its own, out of a longer call
        self.generic_visit(node)

    def _option(self, name: str | None, value: ast.expr, node: ast.expr | ast.stmt) -> None:
        if isinstance(value, ast.Constant):
            if name == "shell" and value.value:
                self._add("shell=True", node)
            elif name == "verify" and value.value is False:
                self._add("verify=False", node)
            elif name and name.lower() == "httponly" and value.value is False:
                self._add("httponly=False", node)

    def visit_Call(self, node: ast.Call) -> None:
        name = self._name(node.func)
        attr = node.func.attr if isinstance(node.func, ast.Attribute) else name
        if isinstance(node.func, ast.Call):
            self._sink(node.func)
        for keyword in node.keywords:
            self._option(keyword.arg, keyword.value, node)
            if keyword.arg is None and isinstance(keyword.value, ast.Dict):  # **{"shell": True}
                for k, v in zip(keyword.value.keys, keyword.value.values, strict=True):
                    self._option(str(getattr(k, "value", "")), v, node)
        if name in ("yaml.load", "yaml.load_all"):
            loader = next((k.value for k in node.keywords if k.arg == "Loader"), None)
            loader = loader or (node.args[1] if len(node.args) > 1 else None)
            if loader is None or self._name(loader).rpartition(".")[2] not in _SAFE_LOADERS:
                self._add("yaml.load without SafeLoader", node)
        if name in _OPENERS or name.partition(".")[0] in ("os", "shutil") and not name.startswith("os.path."):
            for arg in node.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and _climbs(arg.value):
                    self._add("a path that climbs with ../ or file://", node)
        if attr == "format" and isinstance(node.func, ast.Attribute):
            text = getattr(node.func.value, "value", None)
            if isinstance(text, str) and self._sql.match(text + " "):
                self._add("SQL built from strings", node)
        outside, self._sql = self._sql, _SQL_ANY_CASE if attr in _QUERY_CALLS else self._sql
        self.generic_visit(node)
        self._sql = outside

    # SQL: text that starts like a statement, with something put into it

    def visit_JoinedStr(self, node: ast.JoinedStr) -> None:
        parts = [str(p.value) if isinstance(p, ast.Constant) else " ? " for p in node.values]
        if " ? " in parts and self._sql.match("".join(parts)):
            self._add("SQL built from strings", node)
        self.generic_visit(node)

    def visit_BinOp(self, node: ast.BinOp) -> None:
        left: ast.expr = node.left
        fixed = isinstance(node.right, ast.Constant)
        while isinstance(left, ast.BinOp) and isinstance(node.op, ast.Add):
            fixed = fixed and isinstance(left.right, ast.Constant)
            left = left.left
        text = left.value if isinstance(left, ast.Constant) else None
        if isinstance(node.op, (ast.Add, ast.Mod)) and isinstance(text, str) and not (
            fixed and isinstance(node.op, ast.Add)
        ):  # fmt: skip
            if self._sql.match(text + " "):
                self._add("SQL built from strings", node)
                return  # once, not again for every + inside
        self.generic_visit(node)


def _climbs(text: str) -> bool:
    return text.lower().startswith("file://") or bool(re.search(r"(?:^|[/\\])\.\.[/\\]", text))


def _parse(source: str) -> tuple[ast.AST, int] | None:
    """The syntax tree and how many lines were put in front. An edit is often a piece that can't stand alone."""
    body = textwrap.dedent(source.expandtabs()).strip("\n")
    skipped = len(source) - len(source.lstrip("\n"))
    inside = textwrap.indent(body, "  ")
    attempts = [(source, 0), (body, -skipped), (f"async def _():\n{inside}", 1 - skipped),
                (f"async def _():\n{inside}\n   pass", 1 - skipped),
                (f"_(\n{inside}\n)", 1 - skipped)]  # fmt: skip
    for text, offset in attempts:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                return ast.parse(text), offset
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            continue
    return None


def _python_findings(source: str) -> list[_Finding] | None:
    parsed = _parse(source)
    if parsed is None:
        return None
    tree, offset = parsed
    try:
        found = _Sinks(tree).found
    except RecursionError:
        return None
    return [_Finding(f.rule, f.first - offset, f.last - offset) for f in found]


def _text_findings(source: str) -> list[_Finding]:
    found = []
    for number, line in enumerate(source.splitlines(), 1):
        line = _COMMENT.sub("", line[:10_000])
        found += [_Finding(rule, number, number) for rule, pattern in _SINKS if pattern.search(line)]
    return found


def _findings(source: str, suffix: str, is_edit: bool) -> list[_Finding]:
    if suffix in _PROSE:
        return []
    if suffix in _PYTHON or not suffix:
        found = _python_findings(source)
        if found is not None:
            return found
        if not suffix and not is_edit:
            return []  # `content` of an unknown kind that isn't Python is most likely a message, not code
    return _text_findings(source)


@dataclass
class _Hunk:
    path: str
    lines: list[str] = field(default_factory=list)  # as they will be, unchanged ones included
    added: set[int] = field(default_factory=set)


_DIFF_PATH = re.compile(r"(?:\+\+\+ (?:b/)?|\*\*\* (?:Add|Update) File: |\*\*\* Move to: )([^\t\n]+)")


def _hunks(diff: str) -> list[_Hunk]:
    """The new side of a unified diff, or of the patch format Codex uses."""
    hunks, path = [_Hunk("")], ""
    for line in diff.splitlines():
        if match := _DIFF_PATH.match(line):
            path = match[1].strip()
            hunks.append(_Hunk(path))
        elif line.startswith("@@"):
            hunks.append(_Hunk(path))
        elif line.startswith(("+", " ")):
            hunks[-1].lines.append(line[1:])
            if line.startswith("+"):
                hunks[-1].added.add(len(hunks[-1].lines))
    return hunks


def _is_diff(text: str) -> bool:
    return bool(re.search(r"^(?:@@|\+\+\+ |\*\*\* (?:Begin Patch|Add File|Update File))", text, re.MULTILINE))


@dataclass(frozen=True)
class _Written:
    """Some text a call would put in a file."""

    text: str
    path: str
    key: str
    replaced: str = ""


def _written(args: Any, path: str = "") -> Iterator[_Written]:
    if isinstance(args, dict):
        named = {_snake(k): v for k, v in args.items()}
        path = next((v for k, v in named.items() if k in _FILE_KEYS and isinstance(v, str)), path)
        for key, value in named.items():
            if key in _CODE_KEYS and isinstance(value, str):
                replaced = named.get(_CODE_KEYS[key] or "")
                yield _Written(value, path, key, replaced if isinstance(replaced, str) else "")
            else:
                yield from _written(value, path)
    elif isinstance(args, list):
        for item in args:
            yield from _written(item, path)


@dataclass
class CodePolicy:
    deny_patterns: Iterable[str] = ()  # regular expressions that written text may not match
    semgrep_config: str | None = None
    semgrep_timeout_s: float = 30.0
    _denied: list[re.Pattern[str]] = field(init=False)

    def __post_init__(self) -> None:
        self._denied = [re.compile(pattern, re.MULTILINE) for pattern in self.deny_patterns]

    def check(self, args: Any) -> str | None:
        for item in _written(args):
            if why := self._check(item):
                return why
        return None

    def _check(self, item: _Written) -> str | None:
        if item.key in ("patch", "diff") or item.key in _EDIT_KEYS and _is_diff(item.text):
            pieces = [("\n".join(h.lines), h.path or item.path, h.added) for h in _hunks(item.text) if h.added]
        else:
            pieces = [(item.text, item.path, None)]
        for text, path, added in pieces:
            suffix = os.path.splitext(path)[1].lower()
            name = f" in {os.path.basename(path)}" if path else ""
            written = text if added is None else "\n".join(text.splitlines()[n - 1] for n in sorted(added))
            for pattern in self._denied:
                if pattern.search(written):
                    return f"the text to write{name} matches --deny-patterns '{pattern.pattern}'"
            found = _findings(text, suffix, item.key in _EDIT_KEYS)
            if added is not None:
                found = [f for f in found if any(f.first <= n <= f.last for n in added)]
            if item.replaced:  # moving or keeping what was already there is not adding it
                before = [f.rule for f in _findings(item.replaced, suffix, True)]
                found = [f for f in found if [g.rule for g in found].count(f.rule) > before.count(f.rule)]
            if found:
                first = min(found, key=lambda f: f.first)
                return f"code policy: {first.rule}, line {first.first} of the text to write{name}"
            if self.semgrep_config and suffix not in _PROSE and (why := self._semgrep(written, suffix)):
                return f"{why}{name}"
        return None

    def _semgrep(self, text: str, suffix: str) -> str | None:
        """Semgrep's verdict. If it can't give one, that is a refusal too: it was asked for."""
        with tempfile.TemporaryDirectory(prefix="reckon-proxy-") as folder:
            target = Path(folder) / f"proposed{suffix if re.fullmatch(r'[.][a-z0-9]+', suffix) else '.py'}"
            target.write_text(text, errors="replace")
            command = [
                shutil.which("semgrep") or "semgrep", "scan", "--config", str(self.semgrep_config), "--json", "--quiet",
                "--metrics=off", "--disable-version-check", str(target),
            ]  # fmt: skip
            try:
                done = subprocess.run(
                    command, stdin=subprocess.DEVNULL, capture_output=True, timeout=self.semgrep_timeout_s
                )
                results = json.loads(done.stdout)["results"]
                if results:
                    first = results[0]
                    return f"semgrep: {first['check_id']}, line {first['start']['line']} of the text to write"
                if done.returncode:
                    return f"semgrep: could not check the text to write (exit {done.returncode})"
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, IndexError) as exc:
                return f"semgrep: could not check the text to write ({type(exc).__name__})"
        return None


@dataclass
class Policy:
    deny_tools: Iterable[str] = ()
    allow_paths: Iterable[str] = ()
    path_args: Iterable[str] = ()  # extra argument names to treat as paths
    code: CodePolicy | None = None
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

    def check_code(self, args: Any) -> str | None:
        """Why the code this call would write is refused. Slower than `check`, with semgrep above all."""
        if self.code is None:
            return None
        if climbing := next(_climbing(args, self._keys), None):
            return f"code policy: argument '{climbing}' climbs with ../ or file://"
        return self.code.check(args)

    def check_paths(self, args: Any) -> str | None:
        if not self._allowed:
            return None
        patched = (h.path for w in _written(args) if _is_diff(w.text) for h in _hunks(w.text) if h.path)
        for raw in (*_paths(args, self._keys), *patched):
            if raw != "/dev/null" and not self._inside(raw):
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
