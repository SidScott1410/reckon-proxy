"""The parts that need no process: the guard's clock, path rules and argument parsing."""

import json
from decimal import Decimal

import pytest

from reckon_proxy.cli import main
from reckon_proxy.mcp_wrapper import Config, Guard
from reckon_proxy.policy import Policy


def request(i, name="t", **args):
    return json.dumps({"id": i, "method": "tools/call", "params": {"name": name, "arguments": args}}).encode()


def failure(i, text="boom"):
    return json.dumps({"id": i, "result": {"isError": True, "content": [{"type": "text", "text": text}]}}).encode()


def test_cooldown_lets_one_retry_through():
    now = [0.0]
    guard = Guard(Config(max_repeats=2, on_loop="block", loop_cooldown_s=60), clock=lambda: now[0])
    for i in range(2):
        assert guard.on_client(request(i))[0]
        guard.on_server(failure(i))
    now[0] = 59
    assert guard.on_client(request(2))[0] is None
    now[0] = 60
    assert guard.on_client(request(3))[0]
    assert guard.on_client(request(4))[0] is None  # only one, while the first is still out
    guard.on_server(b'{"id": 3, "result": {"content": []}}')
    assert guard.on_client(request(5))[0]  # it worked, so the loop is over


def test_a_different_error_or_a_success_restarts_the_count():
    guard = Guard(Config(max_repeats=2))
    replies = [failure(0, "a"), failure(1, "b"), b'{"id": 2, "result": {}}', failure(3, "b"), failure(4, "b")]
    looped = []
    for i, reply in enumerate(replies):
        guard.on_client(request(i))
        looped.append(b"Loop detected" in guard.on_server(reply))
    assert looped == [False, False, False, False, True]


def test_parallel_calls_cannot_overshoot_the_budget():
    guard = Guard(Config(budget_usd=Decimal("0.3"), default_cost=Decimal("0.1")))
    assert [bool(guard.on_client(request(i))[0]) for i in range(4)] == [True, True, True, False]


def test_nesting_too_deep_to_check_does_not_end_the_session(monkeypatch):
    def too_deep(_):
        raise RecursionError

    guard = Guard(Config())
    with monkeypatch.context() as patch:
        patch.setattr("reckon_proxy.mcp_wrapper.digest", too_deep)
        forward, reply = guard.on_client(request(1))
        assert forward is None and json.loads(reply)["error"]["code"] == -32602
    assert guard.on_client(request(1))[0]
    monkeypatch.setattr("reckon_proxy.mcp_wrapper.error_digest_of", too_deep)
    assert guard.on_server(failure(1)) == failure(1)


def test_a_server_request_reusing_our_id_is_not_taken_for_a_reply():
    guard = Guard(Config(max_repeats=1))
    guard.on_client(request(1))
    line = b'{"id": 1, "method": "sampling/createMessage"}'
    assert guard.on_server(line) == line
    assert b"Loop detected" in guard.on_server(failure(1))


@pytest.fixture
def tree(tmp_path, monkeypatch):
    (tmp_path / "src" / "pkg").mkdir(parents=True)
    (tmp_path / "secret").mkdir()
    (tmp_path / "src" / "link").symlink_to(tmp_path / "secret")
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.mark.parametrize(
    "globs, args, allowed",
    [
        (["src/**"], {"path": "src/pkg/a.py"}, True),
        (["src/**"], {"path": "src"}, True),
        (["src"], {"path": "src/pkg/a.py"}, True),
        (["src/**"], {"path": "srcs/a.py"}, False),
        (["src/**"], {"path": "src/../secret/k"}, False),
        (["src/**"], {"path": "src/link/k"}, False),
        (["./**"], {"path": "~/.ssh/id"}, False),
        (["src/*.py"], {"path": "src/a.py"}, True),
        (["src/*.py"], {"path": "src/pkg/a.py"}, False),
        (["src/**/*.py"], {"path": "src/pkg/a.py"}, True),
        (["src/**"], {"edits": [{"filePath": "secret/k"}]}, False),
        (["src/**"], {"paths": ["src/a", "secret/k"]}, False),
        (["src/**"], {"link": "file:///etc/passwd"}, False),
        (["src/**"], {"uri": "file://etc/passwd"}, False),
        (["src/**"], {"uri": "file://[bad"}, False),
        (["src/**"], {"path": "src/a\0b"}, False),
        (["src/**"], {"path": "src/\ud800"}, False),
        (["src/**"], {"uri": "https://example.com/a"}, True),
        (["src/**"], {"content": "/* not a path */"}, True),
        ([], {"path": "/etc/passwd"}, True),
    ],
)
def test_allow_paths(tree, globs, args, allowed):
    assert (Policy(allow_paths=globs).check("t", args) is None) is allowed


def test_path_args_adds_names(tree):
    policy = Policy(allow_paths=["src/**"], path_args=["logFile"])
    assert policy.check("t", {"log_file": "secret/k"})


@pytest.mark.parametrize(
    "argv",
    [
        ["wrap"],
        ["wrap", "--"],
        ["wrap", "server"],
        ["wrap", "--budget-usd", "nan", "--", "x"],
        ["wrap", "--budget-usd=-1", "--", "x"],
        ["wrap", "--cost", "echo", "--", "x"],
        ["wrap", "--max-repeats", "-1", "--", "x"],
        ["wrap", "--receipt-out", "/no/such/dir/r.json", "--", "x"],
    ],
)
def test_bad_arguments_exit_2(argv, capsys):
    with pytest.raises(SystemExit) as exc:
        main(argv)
    assert exc.value.code == 2
