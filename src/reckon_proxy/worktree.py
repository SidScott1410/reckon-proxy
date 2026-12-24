"""Try a proposed file change in a throwaway git worktree, and run a command there, before the real one is touched.

The copy starts as the working tree is now, with uncommitted and untracked files but without ignored ones. A change is
refused if the command fails with it and passes without it. A repository that was already failing blames nobody, or an
agent could never repair it one edit at a time.

This runs the proposed code, as you. It protects your files from a change that breaks them, and isn't a sandbox.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from .policy import _is_diff, _snake
from .receipt import KEY_ENV

TOOLS = (  # writeFile and write-file count as write_file
    "write", "edit", "*write_file", "*write_text_file", "*edit_file", "*create_file", "*create_text_file",
    "*append_file", "*append_to_file", "*apply_patch", "*apply_diff", "*str_replace*", "*search_replace",
    "*search_and_replace", "*replace_in_file", "*multi_edit", "*edit_block",
)  # fmt: skip
OUTPUT_CHARS = 4000
MOST_OUTPUT = 50_000_000  # bytes, so that a runaway program can't fill the disk
_PREFIX = "reckon-proxy-worktree-"
_PATHS = ("path", "file_path", "filepath", "file", "filename", "target_file", "relative_path", "uri")
_TEXTS = ("content", "contents", "file_text")
_PATCHES = ("patch", "diff", "patch_text", "input")
_PAIRS = (("old_string", "new_string"), ("old_str", "new_str"), ("old_text", "new_text"), ("search", "replace"))
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


class WorktreeError(Exception):
    """This can't be tried out. While someone has asked for the check, that is a reason to refuse."""


class Cancelled(Exception):
    """The client no longer wants an answer."""


@dataclass(frozen=True)
class _Change:
    kind: str  # write, append, replace, insert or patch
    path: str
    text: str
    old: str = ""
    line: int = 0
    every: bool = False


def _changes(args: Any, path: str = "", append: bool = False) -> Iterator[_Change]:
    """What the arguments of the common file tools would do. Raises rather than skip a part it can't read."""
    if isinstance(args, list):
        for item in args:
            if isinstance(item, (dict, list)):
                found = list(_changes(item, path, append))
                if not found:
                    raise WorktreeError("one of its edits has a form this check doesn't know")
                yield from found
        return
    if not isinstance(args, dict):
        return
    named = {_snake(k): v for k, v in args.items()}
    paths = {named[k] for k in _PATHS if isinstance(named.get(k), str)}
    if len(named) < len(args) or len(paths) > 1:
        raise WorktreeError("it says two different things, and this check can't tell which one the server follows")
    path = next(iter(paths), path)
    mode = str(named.get("mode") or "overwrite")
    append = append or bool(named.get("append")) or mode in ("append", "a")
    if not append and mode not in ("overwrite", "rewrite", "create", "w"):
        raise WorktreeError(f"this check doesn't know the mode '{mode[:20]}'")
    if str(named.get("encoding") or "utf-8").lower().replace("-", "") not in ("utf8", "ascii"):
        raise WorktreeError("its content is encoded")
    count = named.get("expected_replacements")
    every = True in (named.get("replace_all"), named.get("allow_multiple")) or isinstance(count, int) and count > 1
    for key in _PATCHES:
        if isinstance(named.get(key), str) and (key != "input" or _is_diff(named[key])):
            yield _Change("patch", path, named[key])
    if isinstance(named.get("insert_line"), int):
        text = named.get("insert_text", named.get("new_str"))
        if not isinstance(text, str):
            raise WorktreeError("it inserts something that isn't text")
        yield _Change("insert", path, text, line=named["insert_line"])
    else:
        for old, new in _PAIRS:
            if isinstance(named.get(old), str):
                text = named.get(new) or ""
                if not isinstance(text, str):
                    raise WorktreeError("it writes something that isn't text")
                yield _Change("replace", path, text, named[old], every=every)
    for key in _TEXTS:
        if key in named:
            if not isinstance(named[key], str):
                raise WorktreeError("it writes something that isn't text")
            yield _Change("append" if append else "write", path, named[key])
    for value in named.values():
        if isinstance(value, (dict, list)):
            yield from _changes(value, path, append)


def _find(lines: list[str], wanted: list[str], start: int) -> int:
    for same in (lambda a, b: a == b, lambda a, b: a.rstrip() == b.rstrip()):
        for i in range(start, len(lines) - len(wanted) + 1):
            if all(same(a, b) for a, b in zip(lines[i : i + len(wanted)], wanted, strict=True)):
                return i
    raise WorktreeError("the patch doesn't match the file")


def _patched(source: str, body: list[str]) -> str:
    """One `*** Update File` section of the patch format Codex uses."""
    lines, at = source.split("\n"), 0
    chunks: list[tuple[str, list[str], list[str]]] = []
    for line in body:
        if line.startswith("@@"):
            chunks.append((line[2:].strip(), [], []))
        elif line == "*** End of File":
            continue
        else:
            if not chunks:
                chunks.append(("", [], []))
            mark, rest = line[:1] or " ", line[1:]
            if mark not in " +-":
                raise WorktreeError("the patch has a line that is neither kept, added nor removed")
            if mark in " -":
                chunks[-1][1].append(rest)
            if mark in " +":
                chunks[-1][2].append(rest)
    for anchor, old, new in chunks:
        if anchor:
            at = next((i + 1 for i in range(at, len(lines)) if lines[i].strip() == anchor), -1)
            if at < 0:
                raise WorktreeError("the patch doesn't match the file")
        if old:
            at = _find(lines, old, at)
        elif not anchor:
            at = len(lines) - (not lines[-1])  # nothing says where, so it goes at the end
        lines[at : at + len(old)] = new
        at += len(new)
    return "\n".join(lines)


def _read(path: Path) -> str:
    with path.open(encoding="utf-8", newline="") as f:
        return f.read()


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        f.write(text)


class WorktreeCheck:
    def __init__(
        self,
        command: str,
        timeout_s: float = 120.0,
        tools: Sequence[str] = TOOLS,
        links: Sequence[str] = (),  # ignored folders the command needs, such as node_modules
        log: Callable[[str], None] = lambda message: None,
    ) -> None:
        self.command, self.timeout_s, self.tools, self.links, self.log = command, timeout_s, tuple(tools), links, log
        self.untested = ""  # why the last change went through without a verdict, for the caller to pass on
        self.stop = threading.Event()  # set to give up on the check that is running
        self._closed = False
        self._env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != KEY_ENV}
        self._env["GIT_OPTIONAL_LOCKS"] = "0"  # looking at the repository must not change it
        self.cwd = Path.cwd().resolve()
        self.root = Path(self._git(self.cwd, "rev-parse", "--show-toplevel").strip()).resolve()
        self._git(self.root, "rev-parse", "--verify", "HEAD^{commit}")
        self._sweep()

    def applies(self, tool: str) -> bool:
        names = {tool.lower(), _snake(tool)}
        return any(fnmatchcase(name, pattern.lower()) for name in names for pattern in self.tools)

    def check(self, tool: str, args: Any) -> str | None:
        """Why this call is refused, or None if it may go ahead. Raises Cancelled."""
        self.untested = ""
        try:
            changes = [(c, self._inside(c.path)) for c in _changes(args, append="append" in tool.lower())]
            if not changes:
                view = isinstance(args, dict) and args.get("command") == "view"
                if view and not set(args) - {"command", "path", "view_range"}:
                    return None
                raise WorktreeError("this check doesn't know the form of its arguments")
            if any(not c.path and c.kind != "patch" for c, _ in changes):
                raise WorktreeError("it names no file")
            changes = [(c, target) for c, target in changes if target is not None or c.kind == "patch"]
            if not changes:
                self.untested = "it writes outside the repository"
                self.log(f"{tool} writes outside the repository, so it wasn't tried out")
                return None
            with self._tree() as tree:
                for change, target in changes:
                    self._apply(tree, change, target)
                code, output = self._run(tree)
            if code == 0:
                return None
            self._can_run(code)
            with self._tree() as tree:
                before, was = self._run(tree)
            self._can_run(before)
        except WorktreeError as exc:
            return f"the change could not be tried out: {exc}"
        except (Cancelled, RecursionError):
            raise
        except Exception as exc:  # whatever it is, a check that didn't happen can't let a change through
            why = f"{exc.strerror}: {exc.filename}" if isinstance(exc, OSError) else type(exc).__name__
            return f"the change could not be tried out ({why})"
        if before != 0:
            self.untested = f"'{self.command}' already fails without it"
            self.log(
                f"{tool} was let through UNTESTED: '{self.command}' fails in a copy of the repository even without the "
                f"change. If it passes in the real one, the copy lacks an ignored file: see --worktree-link. It said: "
                f"{was[-300:]}"
            )
            return None
        return (
            f"with this change '{self.command}' fails (exit {code}), and without it, it passes. Nothing was written. "
            f"Fix the change. If it needs several files, send them together in one call. Output:\n{output}"
        )

    def close(self) -> None:
        self._closed = True
        self.stop.set()

    # the copy

    def _git(self, where: Path, *args: str, text: str | None = None) -> str:
        done = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-C", str(where), *args],
            env=self._env, capture_output=True, timeout=60, **({"input": text.encode()} if text is not None else {}),
        )  # fmt: skip
        if done.returncode:
            why = done.stderr.decode(errors="replace").strip().splitlines()
            raise WorktreeError(f"git: {why[-1] if why else f'exit {done.returncode}'}")
        return os.fsdecode(done.stdout)

    @contextmanager
    def _tree(self) -> Iterator[Path]:
        folder = Path(tempfile.mkdtemp(prefix=f"{_PREFIX}{os.getpid()}-")).resolve()
        tree = folder / self.root.name
        try:
            add = ("worktree", "add", "--quiet", "--detach", str(tree), "HEAD")
            self._git(self.root, "-c", "checkout.workers=4", *add)
            self._copy_uncommitted(tree)
            for name in self.links:
                if (self.root / name).exists() and not os.path.lexists(tree / name):
                    (tree / name).parent.mkdir(parents=True, exist_ok=True)
                    (tree / name).symlink_to(self.root / name)
            yield tree
        finally:
            self._remove(folder, tree)

    def _remove(self, folder: Path, tree: Path) -> None:
        shutil.rmtree(folder, ignore_errors=True)
        with suppress(WorktreeError, OSError, subprocess.SubprocessError):
            self._git(self.root, "worktree", "remove", "--force", "--force", str(tree))  # git's own record of it

    def _sweep(self) -> None:
        """Remove what a killed proxy left behind. Only folders with our name and a dead process's number."""
        for line in self._git(self.root, "worktree", "list", "--porcelain").splitlines():
            tree = Path(line.removeprefix("worktree "))
            match = re.match(rf"{_PREFIX}(\d+)-", tree.parent.name)
            if line.startswith("worktree ") and match:
                try:
                    os.kill(int(match[1]), 0)
                except ProcessLookupError:
                    self._remove(tree.parent, tree)
                except OSError:
                    pass  # someone else's

    def _copy_uncommitted(self, tree: Path) -> None:
        changed = self._git(self.root, "diff", "--name-only", "--no-renames", "--no-ext-diff", "-z", "HEAD")
        untracked = self._git(self.root, "ls-files", "--others", "--exclude-standard", "-z")
        names = [n for n in (changed + untracked).split("\0") if n]
        # What is gone goes first, so that a link which became a folder isn't written through.
        for name in names:
            source, target = self.root / name, tree / name
            if not os.path.lexists(source) or source.is_dir() and not source.is_symlink():
                if target.is_symlink() or target.is_file():
                    target.unlink()
        for name in names:
            source = self.root / name
            if not source.is_symlink() and not source.is_file():
                continue  # deleted, a submodule, or a socket
            target = self._contained(tree, tree / name)
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            elif os.path.lexists(target):
                target.unlink()
            with suppress(FileNotFoundError):  # a temporary file that is gone by now
                shutil.copy2(source, target, follow_symlinks=False)

    # the change

    def _inside(self, raw: str) -> Path | None:
        """Where in the repository a path leads, or None if it's outside."""
        if not raw:
            return None
        if raw.lower().startswith("file:"):
            raw = unquote(urlsplit(raw).path)
        try:
            real = Path(os.path.realpath(self.cwd / os.path.expanduser(raw)))
        except ValueError as exc:
            raise WorktreeError("it has a path that no file can have") from exc
        # The same folder can be spelled in other ways where names ignore case, as on macOS.
        root = next((p for p in (real, *real.parents) if p == self.root or p.exists() and p.samefile(self.root)), None)
        if root is None:
            return None
        relative = real.relative_to(root)
        if ".git" in (part.lower() for part in relative.parts):
            raise WorktreeError("it writes to git's own files")
        return relative

    @staticmethod
    def _contained(tree: Path, target: Path) -> Path:
        """A link in the copy can lead back to the real files, so nothing is written through one."""
        if not Path(os.path.realpath(target.parent)).is_relative_to(tree):
            raise WorktreeError("it writes through a link that leaves the copy")
        return target

    def _apply(self, tree: Path, change: _Change, target: Path | None) -> None:
        if change.kind == "patch":
            return self._patch(tree, change.text, target)
        if target is None:
            raise WorktreeError("it names no file")
        path = self._contained(tree, tree / target)
        if path.is_symlink():
            raise WorktreeError("it writes through a link that leaves the copy")
        if change.kind == "write":
            return _write(path, change.text)
        source = _read(path) if path.is_file() else None
        if change.kind == "append":
            return _write(path, (source or "") + change.text)
        if change.kind == "replace" and not change.old and not source:
            return _write(path, change.text)
        if source is None:
            raise WorktreeError(f"there is no {target}")
        if change.kind == "insert":
            lines = source.splitlines(keepends=True)
            if not 0 <= change.line <= len(lines):
                raise WorktreeError(f"{target} has no line {change.line}")
            text = change.text if change.text.endswith("\n") else change.text + "\n"
            return _write(path, "".join([*lines[: change.line], text, *lines[change.line :]]))
        old, new = change.old, change.text
        if old not in source and "\r\n" in source:  # servers match these regardless of the line ending
            old, new = (re.sub(r"\r?\n", "\r\n", text) for text in (old, new))
        if not old or old not in source:
            raise WorktreeError(f"the text to replace isn't in {target}, exactly as given")
        _write(path, source.replace(old, new, -1 if change.every else 1))

    def _patch(self, tree: Path, text: str, target: Path | None) -> None:
        if "*** Begin Patch" in text:
            return self._codex_patch(tree, text)
        if not re.search(r"^\+\+\+ ", text, re.MULTILINE):
            if target is None:
                raise WorktreeError("the patch names no file")
            text = f"--- a/{target}\n+++ b/{target}\n{text}"
            folder = Path()
        else:
            folder = self.cwd.relative_to(self.root)
        strip = "-p1" if re.search(r"^(?:---|\+\+\+) [ab]/", text, re.MULTILINE) else "-p0"
        where = [f"--directory={folder}"] if folder.parts else []
        text = text if text.endswith("\n") else text + "\n"
        self._git(tree, "apply", "--recount", "--whitespace=nowarn", strip, *where, "-", text=text)

    def _codex_patch(self, tree: Path, text: str) -> None:
        sections: list[tuple[str, str, list[str]]] = []
        for line in text[text.index("*** Begin Patch") :].splitlines()[1:]:
            if match := re.match(r"\*\*\* (Add|Update|Delete) File: (.+)", line):
                sections.append((match[1], match[2].strip(), []))
            elif line.startswith("*** End Patch"):
                break
            elif sections:
                sections[-1][2].append(line)
        if not sections:
            raise WorktreeError("the patch is empty")
        for kind, name, body in sections:
            path = self._patch_target(tree, name)
            if kind == "Add":
                _write(path, "".join(line[1:] + "\n" for line in body if line.startswith("+")))
                continue
            if not path.is_file():
                raise WorktreeError(f"there is no {name}")
            if kind == "Delete":
                path.unlink()
                continue
            moved = None
            if body and body[0].startswith("*** Move to: "):
                moved = self._patch_target(tree, body.pop(0).removeprefix("*** Move to: ").strip())
            result = _patched(_read(path), body)
            if moved:
                path.unlink()
            _write(moved or path, result)

    def _patch_target(self, tree: Path, name: str) -> Path:
        target = self._inside(name)
        if target is None:
            raise WorktreeError(f"the patch changes {name}, which is outside the repository")
        path = self._contained(tree, tree / target)
        if path.is_symlink():
            raise WorktreeError("it writes through a link that leaves the copy")
        return path

    # the command

    def _environment(self, tree: Path, where: Path) -> dict[str, str]:
        # An editable install points Python at the real files, and the tests would then check those instead.
        here = [p for p in (where, where / "src", tree, tree / "src") if p.is_dir()]
        given = [Path(self.cwd, p) for p in self._env.get("PYTHONPATH", "").split(os.pathsep) if p]
        moved = [tree / p.relative_to(self.root) if p.is_relative_to(self.root) else p for p in given]
        path = os.pathsep.join(dict.fromkeys(map(str, [*moved, *here])))
        return {**self._env, "PYTHONPATH": path, "PWD": str(where)}

    def _run(self, tree: Path) -> tuple[int, str]:
        where = tree / self.cwd.relative_to(self.root)
        where.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile() as out:
            if self._closed or self.stop.is_set():
                raise Cancelled
            child = subprocess.Popen(
                ["/bin/sh", "-c", self.command], cwd=where, env=self._environment(tree, where),
                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True,
            )  # fmt: skip
            deadline = time.monotonic() + self.timeout_s
            try:
                while child.poll() is None:
                    if self.stop.wait(0.02):
                        raise Cancelled
                    if time.monotonic() > deadline:
                        raise WorktreeError(f"'{self.command}' didn't finish within {self.timeout_s:g} s")
                    if os.fstat(out.fileno()).st_size > MOST_OUTPUT:
                        raise WorktreeError(f"'{self.command}' printed more than {MOST_OUTPUT // 10**6} MB")
            finally:
                with suppress(ProcessLookupError, PermissionError):
                    os.killpg(child.pid, signal.SIGKILL)  # and whatever it left running
                child.wait()
            size = out.seek(0, os.SEEK_END)
            out.seek(max(0, size - 4 * OUTPUT_CHARS))
            output = out.read().decode(errors="replace")
        output = _ANSI.sub("", output).replace(str(tree), ".").strip()
        if len(output) > OUTPUT_CHARS:
            output = "[...]\n" + output[-OUTPUT_CHARS:]
        return child.returncode, output or "(none)"

    def _can_run(self, code: int) -> None:
        if code in (126, 127):  # the shell's codes for a command it can't start
            raise WorktreeError(f"the shell can't run '{self.command}' (exit {code})")
