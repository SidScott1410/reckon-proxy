"""Break the code in 14 ways, one at a time in a copy, and check that the tests notice each one.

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
    failed = [line.split(" - ")[0].split("::")[1] for line in done.stdout.splitlines() if line.startswith("FAILED")]
    return {"regression": title, "caught": done.returncode == 1 and bool(failed), "caught_by": failed[:1]}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder, ThreadPoolExecutor(4) as pool:
        rows = list(pool.map(lambda r: run(r, folder), REGRESSIONS))
    results = {"injected": len(rows), "caught": sum(r["caught"] for r in rows), "regressions": rows}
    (ROOT / "benchmarks/results/regressions.json").write_text(json.dumps(results, indent=1) + "\n")
    print(json.dumps(results, indent=1))
    sys.exit(results["caught"] != results["injected"])
