"""The worktree check: a change that breaks the tests is refused, and the real files stay as they are."""

import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from reckon_proxy.cli import main
from reckon_proxy.ledger import StateDB
from reckon_proxy.worktree import WorktreeCheck, WorktreeError

PASSES = f"{shlex.quote(sys.executable)} -c 'import calc; assert calc.add(1, 2) == 3, \"add is broken\"'"
GOOD, WRONG = "def add(a, b):\n    return a + b\n", "def add(a, b):\n    return a - b\n"
CHECK = ("--worktree-check", "--verify-cmd")


def git(repo, *args):
    done = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)
    return done.stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    path = tmp_path / "project"
    path.mkdir()
    (path / "calc.py").write_text(GOOD)
    (path / ".gitignore").write_text("vendored/\n__pycache__/\n")
    git(path, "init", "-q")
    git(path, "add", ".")
    git(path, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "start")
    copies = tmp_path / "copies"
    copies.mkdir()
    monkeypatch.setenv("TMPDIR", str(copies))
    monkeypatch.setattr(tempfile, "tempdir", None)
    monkeypatch.chdir(path)
    yield path
    assert not list(copies.glob("reckon-proxy-worktree-*")), "a copy was left behind"
    assert len(git(path, "worktree", "list").splitlines()) == 1


def test_a_breaking_write_is_refused_and_a_good_one_goes_through(client, repo, tmp_path):
    c = client(*CHECK, PASSES, "--receipt-out", str(tmp_path / "r.json"), cwd=repo)
    before = git(repo, "status", "--porcelain")
    error = c.call("write_file", path="calc.py", content=WRONG)["error"]
    assert error["code"] == -32051 and error["data"]["reason"] == "verify"
    assert "AssertionError: add is broken" in error["message"] and "Nothing was written" in error["message"]
    assert (repo / "calc.py").read_text() == GOOD and git(repo, "status", "--porcelain") == before
    assert "result" in c.call("write_file", path=str(repo / "calc.py"), content=GOOD + "# fine\n")
    assert (repo / "calc.py").read_text() == GOOD + "# fine\n"
    assert c.seen() == ["write_file"]
    c.close()
    assert json.loads((tmp_path / "r.json").read_text())["calls"]["blocked"]["verify"] == 1


def test_unsafe_code_is_refused_without_running_it(client, repo, tmp_path):
    c = client(*CHECK, f"touch {tmp_path}/ran", cwd=repo)
    error = c.call("write_file", path="calc.py", content="import os\nos.system('x')\n")["error"]
    assert error["code"] == -32051 and "code policy" in error["message"] and not (tmp_path / "ran").exists()


def test_the_same_failing_change_is_a_loop(client, repo, tmp_path):
    runs = tmp_path / "runs"
    c = client(*CHECK, f"echo x >> {runs}; {PASSES}", "--on-loop", "block", cwd=repo)
    replies = [c.call("write_file", path="calc.py", content=WRONG)["error"] for _ in range(4)]
    assert [r["code"] for r in replies] == [-32051, -32051, -32051, -32052]
    assert "Loop detected" in replies[2]["message"] and len(runs.read_text().split()) == 6


def test_a_check_that_could_not_be_made_is_reported(client, repo, tmp_path):
    """With a file missing from the copy, everything would otherwise go through and look checked."""
    (repo / "vendored").mkdir()
    (repo / "vendored/dep").write_text("")
    receipt, db = tmp_path / "r.json", tmp_path / "s.db"
    files = ("--state-db", str(db), "--receipt-out", str(receipt))
    c = client(*CHECK, f"test -e vendored/dep && {PASSES}", *files, cwd=repo)
    reply = c.call("write_file", path="calc.py", content=WRONG)
    assert "This change was not tested" in reply["result"]["content"][-1]["text"]
    assert "not tested" not in json.dumps(c.call("echo", x=1))
    c.close()
    assert json.loads(receipt.read_text())["changes_untested"] == 1
    state = StateDB(db, "status")
    assert [e["name"] for e in state.events() if e["kind"] == "untested_warning"] == ["write_file"]
    state.close()
    log = c.stderr.decode()
    assert "UNTESTED" in log and "--worktree-link" in log


def test_a_credential_in_the_output_stays_here(client, repo):
    token = "ghp_" + "a1B2c3D4e5" * 3 + "f6G7h8"
    command = f"{PASSES} || (echo key={token[:9]}''{token[9:]}; exit 1)"
    c = client(*CHECK, command, "--block-secrets", cwd=repo)
    message = c.call("write_file", path="calc.py", content=WRONG)["error"]["message"]
    assert "key=" in message and token not in message


@pytest.mark.parametrize("shared", [False, True])
def test_nothing_runs_for_a_call_the_budget_refuses(client, repo, tmp_path, shared):
    runs = tmp_path / "runs"
    options = ["--state-db", str(tmp_path / "s.db")] if shared else []
    c = client(*CHECK, f"echo x >> {runs}", "--budget-usd", "0.01", *options, cwd=repo)
    codes = [c.call("write_file", path=f"{n}.py", content="").get("error", {}).get("code") for n in range(2)]
    assert codes == [None, -32050] and runs.read_text().split() == ["x"]


def test_it_says_which_tools_it_covers(client, repo):
    c = client(*CHECK, "true", cwd=repo)
    c.request("tools/list")
    c.close()
    log = c.stderr.decode()
    assert "worktree check: write_file" in log and "may change files: move_file" in log


def test_the_next_change_is_tried_on_top_of_the_last(client, repo):
    """Both are sent at once. The second only works once the first is in place."""
    verify = f"{shlex.quote(sys.executable)} -c 'import calc'"
    c = client(*CHECK, verify, cwd=repo)
    for n, (path, text) in enumerate([("new.py", "X = 1\n"), ("calc.py", "from new import X\n")]):
        call = {"name": "write_file", "arguments": {"path": path, "content": text}}
        c.send_raw(json.dumps({"jsonrpc": "2.0", "id": n, "method": "tools/call", "params": call}).encode() + b"\n")
    assert all("result" in c.recv() for _ in range(2))


def wait_until(condition):
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.02)


def start_slow_change(client, repo, tmp_path):
    c = client(*CHECK, f"echo $$ > {tmp_path}/pid; sleep 30; true", cwd=repo)
    call = {"name": "write_file", "arguments": {"path": "calc.py", "content": "changed"}}
    c.send_raw(json.dumps({"jsonrpc": "2.0", "id": 77, "method": "tools/call", "params": call}).encode() + b"\n")
    wait_until(lambda: (tmp_path / "pid").exists() and (tmp_path / "pid").read_text().strip())
    return c, int((tmp_path / "pid").read_text())


def gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def test_other_calls_go_on_and_a_cancelled_change_is_never_made(client, repo, tmp_path):
    c, pid = start_slow_change(client, repo, tmp_path)
    assert "result" in c.call("echo", x=1)
    c.send_raw(b'{"jsonrpc":"2.0","method":"notifications/cancelled","params":{"requestId":77}}\n')
    wait_until(lambda: gone(pid))
    assert c.seen() == ["echo"] and (repo / "calc.py").read_text() == GOOD
    assert c.close() == 0


@pytest.mark.parametrize("end", ["eof", signal.SIGTERM])
def test_ending_in_the_middle_leaves_nothing_behind(client, repo, tmp_path, end):
    c, pid = start_slow_change(client, repo, tmp_path)
    began = time.monotonic()
    if end == "eof":
        c.close()
    else:
        c.proc.send_signal(end)
        c.wait()
    assert gone(pid) and time.monotonic() - began < 4 and (repo / "calc.py").read_text() == GOOD


def test_a_killed_proxy_is_cleaned_up_after_by_the_next(client, repo, tmp_path):
    c, pid = start_slow_change(client, repo, tmp_path)
    c.proc.kill()
    c.wait()
    os.killpg(pid, signal.SIGKILL)
    assert len(git(repo, "worktree", "list").splitlines()) == 2
    mine = tmp_path / "copies" / "keep"
    git(repo, "worktree", "add", "-q", "--detach", str(mine))  # the user's own
    WorktreeCheck("true")
    assert [Path(x.split()[0]).name for x in git(repo, "worktree", "list").splitlines()] == ["project", "keep"]
    git(repo, "worktree", "remove", str(mine))


def refused(args, tool="edit_file", command=PASSES, untested="", **options):
    check = WorktreeCheck(command, **options)
    why = check.check(tool, args)
    assert untested in check.untested and bool(untested) == bool(check.untested)  # or a pass could mean nothing
    return why


def test_a_repository_that_already_fails_blames_nobody(repo):
    (repo / "calc.py").write_text(WRONG)
    assert refused({"path": "other.py", "content": "x = 1\n"}, untested="already fails") is None


def test_the_copy_has_what_is_not_committed(repo):
    (repo / "helper.py").write_text("three = 3\n")
    (repo / "calc.py").write_text("from helper import three\ndef add(a, b): return three\n")
    (repo / ".gitignore").unlink()
    staged = git(repo, "status", "--porcelain")
    command = f"{PASSES} && test ! -e .gitignore && test -e x.py"
    assert refused({"path": "x.py", "content": "1"}, command=command) is None
    assert "fails" in refused({"path": "helper.py", "content": "three = 4\n"})
    assert git(repo, "status", "--porcelain") == staged


def test_an_editable_install_does_not_hide_the_change(repo, tmp_path, monkeypatch):
    (repo / "src").mkdir()
    (repo / "src/pack.py").write_text(GOOD)
    monkeypatch.setenv("PYTHONPATH", str(repo / "src"))
    command = PASSES.replace("calc", "pack")
    assert "add is broken" in refused({"path": "src/pack.py", "content": WRONG}, command=command)
    monkeypatch.delenv("PYTHONPATH")
    site = tmp_path / "site"
    site.mkdir()
    (site / "e.pth").write_text(f"{repo}/src\n")
    command = command.replace("import pack", f'import site; site.addsitedir("{site}"); import pack')
    assert "add is broken" in refused({"path": "src/pack.py", "content": WRONG}, command=command)


def diff(new, old="    return a + b", prefix=("a/", "b/")):
    return f"--- {prefix[0]}calc.py\n+++ {prefix[1]}calc.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n-{old}\n+{new}\n"


CODEX = """*** Begin Patch
*** Update File: calc.py
@@ def add(a, b):
-    return a + b
+    return {}
*** Add File: sub/new.py
+x = 1
*** End Patch"""
FORMS = {
    "text": lambda new: {"path": "calc.py", "content": f"def add(a, b):\n    return {new}\n"},
    "uri": lambda new: {"uri": f"file://{os.getcwd()}/calc.py", "content": f"def add(a, b):\n    return {new}\n"},
    "edits": lambda new: {"path": "calc.py", "edits": [{"oldText": "a + b", "newText": new}]},
    "strings": lambda new: {"file_path": "calc.py", "old_string": "a + b", "new_string": new},
    "files": lambda new: {"files": [{"path": "o.py", "content": ""},
                                    {"path": "calc.py", "content": f"def add(a, b): return {new}"}]},
    "insert": lambda new: {"command": "insert", "path": "calc.py", "insert_line": 1, "new_str": f"    return {new}"},
    "diff": lambda new: {"patch": diff(f"    return {new}")},
    "bare diff": lambda new: {"diff": diff(f"    return {new}", prefix=("", ""))},
    "hunk": lambda new: {"path": "calc.py", "patch": diff(f"    return {new}").split("\n", 2)[2]},
    "codex": lambda new: {"input": CODEX.format(new)},
}  # fmt: skip


@pytest.mark.parametrize("form", FORMS)
def test_every_form_of_edit(repo, form):
    assert refused(FORMS[form]("b + a")) is None
    assert "add is broken" in refused(FORMS[form]("a - b"))
    assert (repo / "calc.py").read_text() == GOOD


def test_the_same_file_under_another_spelling(repo):
    other = repo.parent / "PROJECT"
    if not other.exists():
        pytest.skip("names are case-sensitive here")
    assert "add is broken" in refused({"path": str(other / "calc.py"), "content": WRONG})


@pytest.mark.parametrize("name", ["writeFile", "write-file", "Edit", "fs_append_file", "replace_in_file", "edit_block"])
def test_common_names_are_covered(repo, name):
    assert WorktreeCheck("true").applies(name)


def test_appending_windows_lines_and_several_replacements(repo):
    more = {"path": "calc.py", "content": "add = None\n"}
    for tool, args in [("append_file", more), ("write_file", {**more, "mode": "append"})]:
        assert "not callable" in refused(args, tool)
    assert refused(more, "append_file", command="grep -q 'a + b' calc.py && grep -q None calc.py") is None
    (repo / "calc.py").write_bytes(GOOD.replace("\n", "\r\n").encode())
    edit = {"path": "calc.py", "old_string": "b):\n    return a + b", "new_string": "b):\n    return a - b"}
    assert "add is broken" in refused(edit)
    many = {"path": "calc.py", "old_string": "a", "new_string": "z", "expected_replacements": 4}
    assert refused(many, command="! grep -q a calc.py || ! test -s calc.py") is None


def test_patches_that_delete_and_move(repo):
    remove = "*** Begin Patch\n*** Delete File: calc.py\n*** End Patch"
    move = "*** Begin Patch\n*** Update File: calc.py\n*** Move to: {}\n@@\n def add(a, b):\n*** End Patch"
    assert "No module named 'calc'" in refused({"patch": remove})
    assert "No module named 'calc'" in refused({"patch": move.format("other.py")})
    assert refused({"patch": move.format("other.py")}, command="test -e other.py && test ! -e calc.py") is None


@pytest.mark.parametrize(
    "args",
    [
        {"path": "calc.py", "edits": [{"oldText": "a + b", "newText": "b + a"}, {"somehow": "else"}]},
        {"path": "calc.py", "code_edit": "..."}, {"content": "no path"}, {"path": "calc.py", "content": 5}, {},
        {"path": "calc.py", "old_string": "not there", "new_string": ""},
        {"path": "calc.py", "content": "x", "mode": "prepend"},
        {"path": "calc.py", "content": "eA==", "encoding": "base64"},
        {"path": "other.py", "file_path": "calc.py", "content": "x"}, {"path": "a", "newText": "x", "new_text": "y"},
        {"command": "view", "path": "calc.py", "body": "x"},
        {"path": "calc.py", "content": "\ud800"},
        {"patch": diff("x", old="not there")}, {"patch": CODEX.replace("a + b", "not there")},
        {"patch": CODEX.replace("sub/new.py", "../new.py")}, {"patch": diff("x").replace("calc.py", "../calc.py")},
    ],
    ids=str,
)  # fmt: skip
def test_what_cannot_be_tried_out_is_refused(repo, args):
    assert "could not be tried out" in refused(args, command="true")


@pytest.mark.parametrize("path", [".git/hooks/pre-commit", "sub/.git/config", ".GIT/config"])
def test_gits_own_files_are_off_limits(repo, path):
    assert "git's own files" in refused({"path": path, "content": "x"}, command="true")


def test_looking_at_a_file_or_writing_elsewhere_is_not_a_change(repo, tmp_path):
    assert refused({"command": "view", "path": "calc.py"}, command="false") is None
    elsewhere = {"path": str(tmp_path / "notes.txt"), "content": "x"}
    assert refused(elsewhere, command="false", untested="outside the repository") is None
    assert not (tmp_path / "notes.txt").exists()


def test_links_never_lead_back_to_the_real_files(repo, tmp_path):
    (repo / "vendored").mkdir()
    (repo / "vendored/lib.py").write_text("ok = 1\n")
    seen = "test -e vendored/lib.py"
    assert "fails" not in (refused({"path": "a.py", "content": ""}, command=seen, links=["vendored"]) or "")
    why = refused({"path": "vendored/lib.py", "content": "bad"}, command="true", links=["vendored"])
    assert "leaves the copy" in why and (repo / "vendored/lib.py").read_text() == "ok = 1\n"
    # a link in the last commit that has since become a folder
    outside = tmp_path / "outside"
    outside.mkdir()
    (repo / "data").symlink_to(outside)
    git(repo, "add", "data")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "link")
    (repo / "data").unlink()
    (repo / "data").mkdir()
    (repo / "data/f").write_text("mine")
    assert refused({"path": "a.py", "content": ""}, command="test -f data/f && test ! -L data") is None
    assert not list(outside.iterdir())


def test_a_subfolder_is_where_the_command_runs(repo, monkeypatch):
    (repo / "sub").mkdir()
    (repo / "sub/f.txt").write_text("a\n")
    monkeypatch.chdir(repo / "sub")
    patch = "--- a/f.txt\n+++ b/f.txt\n@@ -1 +1 @@\n-a\n+b\n"
    assert refused({"patch": patch}, command="grep -q b f.txt") is None
    assert refused({"path": "f.txt", "content": "b"}, command="grep -q b f.txt") is None
    (repo / "sub/src").mkdir()
    (repo / "sub/src/deep.py").write_text(GOOD)
    assert "add is broken" in refused({"path": "src/deep.py", "content": WRONG}, command=PASSES.replace("calc", "deep"))


def test_commands_that_hang_or_do_not_exist(repo):
    change = {"path": "a.py", "content": ""}
    began = time.monotonic()
    assert "didn't finish within 0.3 s" in refused(change, command="sleep 20", timeout_s=0.3)
    assert time.monotonic() - began < 5
    assert "can't run" in refused(change, command="no-such-command-here")
    assert "printed more than" in refused(change, command="yes", timeout_s=5)


def test_long_output_keeps_its_end(repo):
    command = f"{PASSES} || (yes filler | head -20000; echo the real reason; exit 3)"
    why = refused({"path": "calc.py", "content": WRONG}, command=command)
    assert why.endswith("the real reason") and "exit 3" in why and len(why) < 5000


def test_hooks_and_keys_stay_out(repo, tmp_path, monkeypatch):
    hook = repo / ".git/hooks/post-checkout"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\ntouch {tmp_path}/hooked\n")
    hook.chmod(0o755)
    monkeypatch.setenv("RECKON_PROXY_SIGNING_KEY", "k" * 20)
    monkeypatch.setenv("GIT_DIR", "/nowhere")
    monkeypatch.setenv("GIT_WORK_TREE", "/nowhere")
    assert refused({"path": "a.py", "content": ""}, command='test -z "$RECKON_PROXY_SIGNING_KEY$GIT_DIR"') is None
    monkeypatch.delenv("GIT_DIR")
    monkeypatch.delenv("GIT_WORK_TREE")
    assert not (tmp_path / "hooked").exists()


def test_what_it_needs(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    with pytest.raises(WorktreeError):
        WorktreeCheck("true")
    git(tmp_path, "init", "-q")
    with pytest.raises(WorktreeError):  # no commit yet
        WorktreeCheck("true")
    assert main(["wrap", *CHECK, "true", "--", "server"]) == 2
    for options in (["--worktree-check"], ["--verify-cmd", "true"], ["--worktree-check", "--verify-cmd", " "]):
        with pytest.raises(SystemExit):
            main(["wrap", *options, "--", "server"])
    capsys.readouterr()
