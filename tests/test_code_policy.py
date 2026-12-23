"""Code that a tool call may not write, and code that it may."""

import json
import os
import stat

import pytest

from reckon_proxy.cli import main
from reckon_proxy.policy import CodePolicy, Policy

BAD = {
    "eval(x)": "eval", "f = eval\nf('1')": "eval", "list(map(eval, xs))": "eval", "def f():\n    exec(code)": "exec",
    "import os\nos.system('x')": "os.system", "from os import system as s\ns('x')": "os.system",
    "__import__('os').system('x')": "os.system",
    "import subprocess as sp\nsp.run('x', shell=True)": "shell=True",
    "import subprocess\nsubprocess.run('x', **{'shell': True})": "shell=True",
    "import pickle\npickle.loads(b)": "pickle", "from pickle import loads\nloads(b)": "pickle",
    "import yaml\nyaml.load(f)": "yaml", "import yaml\nyaml.load(f, Loader=yaml.Loader)": "yaml",
    "requests.get(u, verify=False)": "verify=False", "session.verify = False": "verify=False",
    "r.set_cookie('a', 'b', httponly=False)": "httponly=False",
    "db.execute(f'SELECT * FROM t WHERE id={x}')": "SQL", "db.execute('SELECT * FROM t WHERE id=%s' % x)": "SQL",
    "db.execute('DELETE FROM t WHERE id=' + x)": "SQL", "db.execute('select a from t where b={}'.format(x))": "SQL",
    "open('../../etc/passwd')": "../",
    # pieces of files, as edits send them
    "    return eval(x)": "eval", "  else:\n    eval(x)": "eval", "foo(1,\n  shell=True,\n": "shell=True",
    "shell=True,": "shell=True", "def f(:\n  eval(x)": "eval",
}  # fmt: skip
GOOD = [
    "import yaml\nyaml.load(f, Loader=yaml.SafeLoader)", "yaml.safe_load(f)", "model.eval()", "df.eval('a + b')",
    "import subprocess\nsubprocess.run(['x'], shell=False)", "requests.get(u, verify=True)",
    "db.execute('SELECT * FROM t WHERE id=?', (x,))", "# eval(x)\nx = 1", "s = 'eval(x)'", "import re\nre.compile('x')",
    "log(f'Update {x} set done')", "print('select one from %s' % x)", "q = 'SELECT a ' + 'FROM t'",
    "import json\njson.loads(b)",
]  # fmt: skip


def check(text, path="app.py", key="content", **more):
    return CodePolicy().check({"path": path, key: text, **more})


@pytest.mark.parametrize("key", ["content", "new_string"])
@pytest.mark.parametrize("code", BAD)
def test_unsafe_python_is_refused(code, key):
    assert BAD[code] in check(code, key=key)


@pytest.mark.parametrize("key", ["content", "new_string"])
@pytest.mark.parametrize("code", GOOD)
def test_clean_python_is_allowed(code, key):
    assert check(code, key=key) is None


def test_other_languages_and_prose():
    assert "eval" in check("const x = eval(input)", "a.js")
    assert "SQL" in check("db.query(`SELECT * FROM t WHERE id = ${id}`)", "a.ts")
    assert "rejectUnauthorized" not in (check("new Agent({rejectUnauthorized: true})", "a.js") or "")
    assert check("const y = require('../y'); re.exec(s)", "a.js") is None
    assert check("Never call eval(x) or use shell=True.", "README.md") is None
    assert CodePolicy().check({"channel": "dev", "content": "Don't call eval(x) please"}) is None


def test_an_edit_is_only_blamed_for_what_it_adds():
    assert check("x = eval(a)\ny = 2", key="new_string", old_string="x = eval(a)") is None
    assert "eval" in check("x = eval(a)\ny = eval(b)", key="new_string", old_string="x = eval(a)")
    camel = {"path": "a.py", "edits": [{"oldText": "a", "newText": "eval(b)"}]}
    assert "eval" in CodePolicy().check(camel)


DIFF = "--- a/{0}\n+++ b/{0}\n@@ -1,2 +1,3 @@\n def f():\n     eval(old)\n+    return {1}\n"


def test_diffs_are_read_line_by_line():
    assert CodePolicy().check({"diff": DIFF.format("a.py", "1")}) is None
    assert "line 3" in CodePolicy().check({"diff": DIFF.format("a.py", "eval(q)")})
    codex = "*** Begin Patch\n*** Update File: b.py\n@@\n-a\n+import os; os.system('x')\n*** End Patch"
    assert "os.system" in CodePolicy().check({"patch": codex})


def test_paths_named_in_a_diff_have_to_be_allowed():
    policy = Policy(allow_paths=["src/**"])
    assert policy.check("t", {"patch": DIFF.format("src/a.py", "1")}) is None
    assert "outside" in policy.check("t", {"patch": DIFF.format("a.py", "1")})
    assert "outside" in policy.check("t", {"patch": DIFF.format("src/../../a.py", "1")})


def test_climbing_arguments():
    policy = Policy(code=CodePolicy())
    assert "climbs" in policy.check_code({"target": "../../etc/passwd"})
    assert "climbs" in policy.check_code({"opts": ["file:///etc/passwd"]})
    assert policy.check_code({"message": "see ../notes for more"}) is None


def test_deny_patterns():
    policy = CodePolicy(deny_patterns=[r"TODO\b"])
    assert "--deny-patterns" in policy.check({"path": "a.txt", "content": "x\nTODO later"})
    assert policy.check({"path": "a.txt", "content": "done"}) is None


@pytest.mark.parametrize("text", ["(" * 50_000, "x = " + "-" * 50_000 + "1", "\0", "'SELECT " * 20_000, "é\ud800"])
def test_strange_text_is_survived(text):
    check(text)
    check(text, "a.js")


# end to end


def test_wrap_blocks_unsafe_writes_and_allows_clean_ones(client, tmp_path):
    c = client("--code-policy", "--receipt-out", str(tmp_path / "r.json"))
    for code in ("eval(x)", "import subprocess\nsubprocess.run(c, shell=True)", "import pickle\npickle.loads(b)",
                 "requests.get(u, verify=False)"):  # fmt: skip
        error = c.call("echo", path="a.py", content=code)["error"]
        assert error["code"] == -32051 and error["data"]["reason"] == "code"
    assert "result" in c.call("echo", path="a.py", content="def f():\n    return 1\n")
    assert c.seen() == ["echo"]
    c.close()
    assert json.loads((tmp_path / "r.json").read_text())["calls"]["blocked"]["code"] == 4


def test_when_it_is_on(client, tmp_path):
    unsafe = {"path": str(tmp_path / "a.py"), "content": "eval(x)"}
    allow = ("--allow-paths", f"{tmp_path}/**")
    assert "result" in client().call("echo", **unsafe)
    assert "error" in client(*allow).call("echo", **unsafe)
    assert "error" in client("--deny-patterns", "zzz").call("echo", **unsafe)
    assert "result" in client(*allow, "--no-code-policy").call("echo", **unsafe)


FAKE = """#!/bin/sh
for last; do :; done
case "$(cat "$last")" in
  *HANG*) sleep 30;;
  *BROKEN*) echo oops; exit 2;;
  *CONFIG*) echo '{"results": [], "errors": [{"message": "bad rule"}]}'; exit 7;;
  *bad*) echo '{"results": [{"check_id": "my-rule", "start": {"line": 1}}]}'; exit 1;;
  *) echo '{"results": []}';;
esac
"""


def test_semgrep(tmp_path, monkeypatch, capsys):
    rules = tmp_path / "rules.yml"
    rules.write_text("rules: []")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    with pytest.raises(SystemExit):
        main(["wrap", "--semgrep-config", str(rules), "--", "true"])
    assert "needs semgrep" in capsys.readouterr().err
    fake = tmp_path / "semgrep"
    fake.write_text(FAKE)
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}/usr/bin:/bin")
    policy = CodePolicy(semgrep_config=str(rules), semgrep_timeout_s=1)
    assert "my-rule" in policy.check({"path": "a.py", "content": "bad = 1"})
    assert policy.check({"path": "a.py", "content": "fine = 1"}) is None
    for text in ("BROKEN = 1", "CONFIG = 1", "HANG = 1"):  # no verdict is not a pass
        assert "could not check" in policy.check({"path": "a.py", "content": text})
