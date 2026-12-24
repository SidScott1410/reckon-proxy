"""The shared budget: concurrent processes, crashes, and files that should be refused."""

import json
import multiprocessing
import os
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from decimal import Decimal as D

import pytest
from conftest import GPT, OPUS, SOL, read_until

from reckon_proxy.cli import main
from reckon_proxy.ledger import LedgerError, SharedOverBudget, StateDB


@pytest.fixture
def db(tmp_path):
    return tmp_path / "state.db"


def dead_pid():
    proc = subprocess.Popen([sys.executable, "-c", ""])
    proc.wait()
    return proc.pid


def _spender(path, source, start, results):
    state = StateDB(path, source)
    start.wait()
    spent = 0
    try:
        while True:
            if source == "wrap":
                state.charge("tool", D("0.007"))
            else:
                state.settle(state.reserve("model", D("0.007")), [("model", D("0.007"), {})])
            spent += 1
    except SharedOverBudget:
        results.put(spent)


def test_racing_processes_spend_exactly_up_to_the_cap(db):
    StateDB(db, "wrap", D(1)).close()
    ctx = multiprocessing.get_context("spawn")
    start, results = ctx.Event(), ctx.Queue()
    procs = [ctx.Process(target=_spender, args=(db, s, start, results)) for s in ("wrap", "gateway") * 3]
    for p in procs:
        p.start()
    start.set()
    calls = sum(results.get(timeout=30) for _ in procs)
    for p in procs:
        p.join(timeout=10)
    assert calls == 142  # 142 x $0.007 = $0.994, and one more would pass $1
    balance = StateDB(db, "status").balance()
    assert (balance.spent, balance.reserved) == (D("0.994"), 0)


def test_a_tool_call_cannot_spend_what_a_model_call_has_on_hold(db):
    g, w = StateDB(db, "gateway", D(1)), StateDB(db, "wrap")
    hold = g.reserve("m", D("0.70"))
    with pytest.raises(SharedOverBudget):
        w.charge("t", D("0.40"))
    w.charge("t", D("0.30"))
    w.charge("free", D(0))  # always allowed
    with pytest.raises(SharedOverBudget):
        g.reserve("m", D(0))  # used up, so not even a request that looks free
    g.release(hold)
    w.charge("t", D("0.70"))


def test_wrap_and_gateway_never_overshoot_together(db, client, gateway, upstream):
    """Real processes on one file, both spending as fast as they can."""
    shared = ("--state-db", str(db))
    # A model call costs $0.039. Its input alone is estimated at less, so hold the reply too.
    g = gateway(*shared, "--budget-usd", "1", "--reserve-output")
    c = client(*shared, "--cost", "echo=0.03", "--cost", "seen=0")
    assert "result" in c.call("echo") and g.claude()[0].status == 200  # both are up before the race
    refused = []

    def ask():
        while not refused:
            response, _ = g.claude(max_tokens=2000)  # holds a little over $0.04
            if response.status != 200:
                refused.append(response.status)

    threads = [threading.Thread(target=ask) for _ in range(4)]
    for t in threads:
        t.start()
    while "error" not in (reply := c.call("echo")):
        pass
    for t in threads:
        t.join(timeout=20)
    assert refused[0] == 429 and reply["error"]["code"] == -32050
    assert "shares with the user's other agents" in reply["error"]["message"]
    state = StateDB(db, "status")
    s = state.snapshot()
    model, tool = s["models"][0], s["tools"][0]
    assert model["calls"] == len(upstream.requests) > 0 and tool["calls"] == len(c.seen()) > 0
    assert s["spent_usd"] == pytest.approx(model["calls"] * 0.039 + tool["calls"] * 0.03)
    assert 0.9 < s["spent_usd"] <= 1 and s["reserved_usd"] == 0
    assert g.stop()["shared"]["spent_usd"] == s["spent_usd"]


def test_each_side_sees_what_the_other_spent(db, client, gateway):
    c = client("--state-db", str(db), "--budget-usd", "0.10", "--cost", "echo=0.09", "--cost", "seen=0")
    c.call("echo")
    g = gateway("--state-db", str(db))  # no budget of its own, so it takes the one in the file
    assert g.claude()[0].status == 200  # its input is estimated at far less than the $0.01 left
    assert g.claude()[0].status == 429
    assert c.call("echo")["error"]["data"]["spent_usd"] == pytest.approx(0.129)
    assert g.post("/v1/chat/completions", {"model": "mystery", "messages": []})[0].status == 400  # there is a budget


@pytest.mark.parametrize("model, path, held", [
    (OPUS, "/v1/messages", 0.035), (GPT, "/v1/chat/completions", 0.0008), (SOL, "/v1/responses", 0.001),
])  # fmt: skip
def test_kill_9_in_the_middle_of_a_reply_still_counts(db, gateway, upstream, model, path, held):
    g = gateway("--state-db", str(db), "--budget-usd", "5")
    assert g.claude()[0].status == 200
    upstream.stall.set()
    body = {"model": model, "max_tokens": 100, "stream": True, "messages": [{"role": "user", "content": "hi"}]}
    body |= {"input": "hi"} if model == SOL else {}
    conn, response = g.open(path, body)
    read_until(response, b"hhhh")
    time.sleep(0.05)
    g.proc.send_signal(signal.SIGKILL)
    g.proc.wait(timeout=10)
    conn.close()
    before = sqlite3.connect(db).execute("SELECT amount FROM holds").fetchall()
    assert len(before) == 1 and before[0][0] / 1e12 >= held  # the input, and the text that had arrived
    state = StateDB(db, "status")  # opening it books what the dead process had on hold
    s = state.snapshot()
    assert s["reserved_usd"] == 0 and s["events"]["recovered"] == 1 and s["sessions"] == []
    assert s["spent_usd"] == pytest.approx(0.039 + before[0][0] / 1e12)
    assert state.recover() == 0  # once only
    assert g.log and not g.receipt_path.exists()


def test_kill_9_loses_no_tool_call(db, client):
    c = client("--state-db", str(db), "--budget-usd", "1", "--cost", "echo=0.30")
    for _ in range(3):
        c.call("echo")
    c.proc.kill()
    c.proc.wait(timeout=10)
    again = client("--state-db", str(db), "--budget-usd", "1", "--cost", "echo=0.30")
    assert again.call("echo")["error"]["data"]["spent_usd"] == 0.9


def test_a_hold_booked_too_early_is_corrected(db):
    """Another container's process looks dead from here, and may still finish."""
    g = StateDB(db, "gateway", D(5))
    holds = [g.reserve("m", D("0.50")), g.reserve("m", D("0.25"))]
    sqlite3.connect(db, isolation_level=None).execute("UPDATE sessions SET pid = ?", (dead_pid(),))
    other = StateDB(db, "wrap")
    assert other.balance().spent == D("0.75")
    g.update(holds[0], D("0.60"))  # too late, it is booked
    g.settle(holds[0], [("m", D("0.40"), {})])
    g.release(holds[1])
    assert (other.balance().spent, other.balance().reserved) == (D("0.40"), 0)
    total = sum(D(str(e["cost_usd"])) for e in other.events())
    assert total == D("0.40")  # the events always add up to the balance


def test_a_clean_exit_books_what_is_left(db):
    g = StateDB(db, "gateway")
    g.reserve("m", D("0.50"))
    g.close()
    assert StateDB(db, "status").balance().spent == D("0.5")


def test_garbage_from_outside_leaves_nothing_on_hold(db, client, gateway, upstream):
    g = gateway("--state-db", str(db), "--budget-usd", "5")
    upstream.usage = {"output_tokens": 10**30}
    assert g.claude()[0].status == 200 and g.claude(stream=True)[0].status == 200
    c = client("--state-db", str(db))
    assert "result" in c.call("\ud800")
    state = StateDB(db, "status")
    state.settle(state.reserve("\ud800", D(1)), [("\ud800", D(10) ** 30, {})])
    assert state.balance().reserved == 0
    with pytest.raises(LedgerError, match="at most"):
        state.set_budget(D(10) ** 9)


def test_events_cannot_be_changed_or_removed(db):
    StateDB(db, "wrap").charge("t", D("0.1"))
    raw = sqlite3.connect(db)
    for statement in ("UPDATE events SET amount = 0", "DELETE FROM events"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            raw.execute(statement)
    assert raw.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    assert os.stat(db).st_mode & 0o777 == 0o600


def test_unsuitable_files_are_refused_and_left_alone(tmp_path):
    foreign, text, newer = tmp_path / "f.db", tmp_path / "t.db", tmp_path / "n.db"
    with sqlite3.connect(foreign) as raw:
        raw.execute("CREATE TABLE theirs (x)")
    text.write_text("not a database, but long enough to be looked at" * 5)
    StateDB(newer, "wrap").close()
    sqlite3.connect(newer, isolation_level=None).execute("PRAGMA user_version = 99")
    for path, why in ((foreign, "another program"), (text, "not a state database"), (newer, "format 99")):
        before = path.read_bytes()
        with pytest.raises(LedgerError, match=why):
            StateDB(path, "wrap", D(1))
        if path != newer:
            assert path.read_bytes() == before


def test_a_different_budget_is_refused(db, capsys):
    StateDB(db, "wrap", D("1.50")).close()
    assert main(["wrap", "--state-db", str(db), "--budget-usd", "2", "--", "true"]) == 2
    assert "already has a budget of $1.5, not $2" in capsys.readouterr().err
    assert main(["status", "--state-db", str(db), "--set-budget-usd", "2"]) == 0
    assert "$0.0000 of $2 used" in capsys.readouterr().out
    StateDB(db, "wrap", D("2.00")).close()


def test_status(db, capsys):
    assert main(["status", "--state-db", str(db)]) == 2 and not db.exists()  # looking must not create it
    w = StateDB(db, "wrap", D(1))
    w.charge("bad\x1b[31mname", D("0.25"))
    w.record("secret_block", "post", kinds=["GitHub token"])
    capsys.readouterr()
    main(["status", "--state-db", str(db)])
    out = capsys.readouterr().out
    assert "$0.2500 of $1 used" in out and "secret block: 1" in out and f"wrap (pid {os.getpid()})" in out
    assert "bad?[31mname" in out and "\x1b" not in out
    main(["status", "--state-db", str(db), "--json"])
    assert json.loads(capsys.readouterr().out)["tools"][0]["cost_usd"] == 0.25


def test_nothing_is_spent_when_the_ledger_is_locked(db, client, gateway, upstream):
    options = ("--state-db", str(db), "--budget-usd", "1")
    c, g = client(*options, "--cost", "echo=0.1", "--cost", "seen=0"), gateway(*options)
    c.seen()  # it has opened the file by now
    raw = sqlite3.connect(db, isolation_level=None)
    raw.execute("BEGIN IMMEDIATE")
    results = {}
    threads = [
        threading.Thread(target=lambda: results.update(tool=c.call("echo"))),
        threading.Thread(target=lambda: results.update(model=g.claude())),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    raw.execute("ROLLBACK")
    assert results["tool"]["error"]["code"] == -32050 and "can't be read or updated" in str(results["tool"])
    assert results["model"][0].status == 503 and upstream.requests == []
    assert c.seen() == [] and g.claude()[0].status == 200  # and it goes on once the lock is gone


def test_no_content_reaches_the_file(db, client, gateway):
    c, g = client("--state-db", str(db)), gateway("--state-db", str(db))
    c.call("echo", note="PRIVATE-ARGUMENT")
    c.call("fail", why="PRIVATE-ERROR")
    g.claude([{"role": "user", "content": "PRIVATE-PROMPT"}])
    c.close(), g.stop()
    stored = b"".join(p.read_bytes() for p in db.parent.glob("state.db*"))
    assert b"tool_failed" in stored and not re.search(rb"PRIVATE|k-123", stored)
