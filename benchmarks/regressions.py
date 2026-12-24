"""Break the code in 40 ways, one at a time in a copy, and check that the tests notice each one.

    python benchmarks/regressions.py      # under a minute; writes benchmarks/results/regressions.json
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP = shutil.ignore_patterns(".*", "dist", "build", "assets", "__pycache__")

# what breaks, file, code, its replacement, the test files that should notice
REGRESSIONS = [
    ("The balance is read without the write lock", "ledger", '"BEGIN IMMEDIATE"', '"BEGIN"', "ledger"),
    ("The cap ignores money on hold", "ledger", "spent + reserved + amount > budget", "spent + amount > budget",
     "ledger"),
    ("A dead process's hold isn't counted", "ledger", 'self._spend(db, "recovered", name, amount',
     'self._spend(db, "recovered", name, 0', "ledger"),
    ("A stream's cost so far isn't shared", "gateway",
     'self._share("a cost so far", lambda state: state.update(number, hold.usd))', "pass", "ledger"),
    ("The dummy key is sent along with the real one", "gateway", "dropped |= _CREDENTIALS", "pass", "secrets"),
    ("The gateway doesn't check Host", "gateway", 'host_name(headers.get("Host")) in LOOPBACK and not', "not",
     "secrets"),
    ("A secret used as an object key is missed", "secrets", "{change(k): v if", "{k: v if", "secrets"),
    ("A secret is found, and the original is sent", "gateway",
     'body, raw = cleaned, json.dumps(cleaned, separators=(",", ":")).encode()', "body = cleaned", "secrets"),
    ("Only tool calls are checked for secrets", "mcp_wrapper", "        if self.config.secrets:\n",
     '        if self.config.secrets and method == "tools/call":\n', "secrets"),
    ("Import aliases aren't followed", "policy", "return self._names.get(node.id, node.id)", "return node.id",
     "code_policy"),
    ("A failed semgrep run counts as a pass", "policy", "if done.returncode:", "if False:", "code_policy"),
    ("A diff is blamed for lines it doesn't add", "policy", "if any(f.first <= n <= f.last for n in added)",
     "if True", "code_policy"),
    ("A change is never tried out", "mcp_wrapper", "return worktree.check(name, args)", "return None", "worktree"),
    ("A repository that already fails blocks every change", "worktree", "if before != 0:", "if False:", "worktree"),
    ("Uncommitted work is missing from the copy", "worktree", "self._copy_uncommitted(tree)", "pass", "worktree"),
    ("The tests import the real files", "worktree", '"PYTHONPATH": path, ', "", "worktree"),
    ("The copy isn't removed", "worktree", "            self._remove(folder, tree)", "            pass", "worktree"),
    ("A change is written through a link", "worktree", ".is_relative_to(tree):", ".is_absolute() is False:",
     "worktree"),
    ("An edit it can't read is skipped", "worktree", "                if not found:", "                if False:",
     "worktree"),
    ("Writes to .git are allowed", "worktree", 'if ".git" in', 'if ".gitx" in', "worktree"),
    ("A missing command counts as already failing", "worktree", "if code in (126, 127):", "if False:", "worktree"),
    ("The next change doesn't wait for the last", "mcp_wrapper", "if forwarded and request_id is not None:",
     "if False:", "worktree"),
    ("A cancelled change is still made", "mcp_wrapper", "self._check.stop.set()", "pass", "worktree"),
    ("The repository's hooks run", "worktree", '"-c", "core.hooksPath=/dev/null", ', "", "worktree"),
    ("Another spelling of a path gets around the check", "worktree",
     "p == self.root or p.exists() and p.samefile(self.root)", "p == self.root", "worktree"),
    ("A call can name two files", "worktree", "len(named) < len(args) or len(paths) > 1", "False", "worktree"),
    ("Calling it a view skips the check", "worktree", ' and not set(args) - {"command", "path", "view_range"}', "",
     "worktree"),
    ("writeFile isn't write_file", "worktree", "{tool.lower(), _snake(tool)}", "{tool.lower()}", "worktree"),
    ("The command's output can leak a key", "mcp_wrapper", "if self.config.secrets:  # the command", "if False:  # the",
     "worktree"),
    ("Changes are tried out after the budget is gone", "mcp_wrapper", "not self._affords(cost)", "False", "worktree"),
    ("An untested change looks tested", "mcp_wrapper", "if call.note and", "if False and", "worktree"),
    ("Tests in a subfolder import the real files", "worktree", '(where, where / "src", tree,', "(tree,", "worktree"),
    ("Windows line endings never match", "worktree", 'and "\\r\\n" in source', "and False", "worktree"),
    ("An append replaces the file", "worktree", '"append" if append else "write"', '"write"', "worktree"),
    ("A fleet is sized for the average hour", "placement", "max(self.busiest_hour, ", "max(0, ",
     "placement"),
    ("Tensor parallelism is free", "placement", "devices * 0.85 ** math.log2(devices)", "devices", "placement"),
    ("The queue is ignored", "placement", "p99_wait_s(slots, service_s, work.rps) * 1e3 + first", "first",
     "placement"),
    ("Calls without token counts are included", "ledger", "left_out += kind", "requests += kind", "placement"),
    ("The local page doesn't check Host or Origin", "ui", "if not is_local(self.headers):", "if False:", "ui"),
    ("The event stream doesn't resume", "ui", 'self.headers.get("Last-Event-ID") or ', "", "ui"),
]  # fmt: skip


def run(regression, folder):
    title, module, code, replacement, tests = regression
    copy = Path(folder) / str(REGRESSIONS.index(regression))
    shutil.copytree(ROOT, copy, ignore=SKIP)
    path = copy / f"src/reckon_proxy/{module}.py"
    source = path.read_text()
    assert code in source, f"{title}: the code to break has changed"
    path.write_text(source.replace(code, replacement))
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-qx", "-p", "no:cacheprovider", "--tb=no", f"tests/test_{tests}.py"],
        cwd=copy, env={**os.environ, "PYTHONPATH": str(copy / "src")}, capture_output=True, text=True, timeout=120,
    )  # fmt: skip
    lines = [line for line in done.stdout.splitlines() if line.startswith(("FAILED", "ERROR")) and "::" in line]
    failed = [line.split(" - ")[0].split("::")[1] for line in lines]
    return {"regression": title, "caught": done.returncode == 1 and bool(failed), "caught_by": failed[:1]}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder, ThreadPoolExecutor(6) as pool:
        rows = list(pool.map(lambda r: run(r, folder), REGRESSIONS))
    results = {"injected": len(rows), "caught": sum(r["caught"] for r in rows), "regressions": rows}
    (ROOT / "benchmarks/results/regressions.json").write_text(json.dumps(results, indent=1) + "\n")
    print(json.dumps(results, indent=1))
    sys.exit(results["caught"] != results["injected"])
