"""One budget for several processes: a SQLite file that every `wrap` and `gateway` started with it shares.

Every decision to spend is one write transaction, so two processes can't both take the last dollar. What a request
is expected to cost is written down before it is sent. If its process dies, that amount still counts, and the next
process to open the file books it as spent.

It holds totals, names and digests. Prompts, arguments, results and credentials are never written.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Any

from .placement import Traffic

BUSY_TIMEOUT_MS = 5000
_APP_ID, _VERSION = 0x52504C31, 1  # "RPL1", so that another program's database is never written to
_UNIT = Decimal(10) ** 12  # money is stored as whole picodollars: exact, and 64 bits hold about $9 million
_MOST_USD = Decimal(1_000_000)  # for one amount, so that a wrong price can't overflow the total

_SCHEMA = (
    """CREATE TABLE account (id INTEGER PRIMARY KEY CHECK (id = 1), budget INTEGER, spent INTEGER NOT NULL)""",
    "INSERT INTO account VALUES (1, NULL, 0)",
    """CREATE TABLE sessions (
        id TEXT PRIMARY KEY, kind TEXT NOT NULL, pid INTEGER NOT NULL, started REAL NOT NULL, ended REAL)""",
    # A hold is kept until it is settled. One that was booked for a dead process stays as "recovered", because the
    # process may turn out to be alive after all (another container, say) and report the real amount.
    """CREATE TABLE holds (
        id INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT NOT NULL, name TEXT NOT NULL, amount INTEGER NOT NULL,
        recovered INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, session TEXT NOT NULL, source TEXT NOT NULL,
        kind TEXT NOT NULL, name TEXT NOT NULL, amount INTEGER NOT NULL, details TEXT NOT NULL)""",
    "CREATE INDEX events_by_name ON events (source, name, kind, amount)",
    "CREATE TRIGGER events_no_update BEFORE UPDATE ON events BEGIN SELECT RAISE(ABORT, 'events are append-only'); END",
    "CREATE TRIGGER events_no_delete BEFORE DELETE ON events BEGIN SELECT RAISE(ABORT, 'events are append-only'); END",
)


class LedgerError(Exception):
    """The file can't be used: not ours, too new, or a different budget."""


class SharedOverBudget(Exception):
    def __init__(self, committed: Decimal, budget: Decimal) -> None:
        super().__init__(f"${committed} of ${budget}")
        self.committed, self.budget = committed, budget


@dataclass(frozen=True)
class Balance:
    spent: Decimal
    reserved: Decimal
    budget: Decimal | None

    @property
    def committed(self) -> Decimal:
        return self.spent + self.reserved


def _units(usd: Decimal) -> int:
    return int((min(usd, _MOST_USD) * _UNIT).to_integral_value(rounding=ROUND_CEILING))


def _storable(name: str) -> str:
    """JSON can carry half of a surrogate pair, which SQLite can't store."""
    return name.encode("utf-8", "replace").decode()


def _usd(units: int) -> Decimal:
    return Decimal(units) / _UNIT


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass  # someone else's process, so it exists
    return True


class StateDB:
    """A connection to the shared file. Safe to use from several threads."""

    def __init__(self, path: Path, source: str, budget_usd: Decimal | None = None, create: bool = True) -> None:
        self.path, self.source, self.session = path, source, uuid.uuid4().hex[:12]
        if not create and not path.is_file():
            raise LedgerError(f"there is no state database at {path}")
        if create:
            # SQLite would make it readable by everyone. An existing file is left alone: closing it again would
            # drop the locks of any other connection in this process.
            with suppress(FileExistsError):
                os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None, check_same_thread=False)
        try:
            self._prepare()
            if source in ("wrap", "gateway"):
                self._join(budget_usd)
            else:
                self.recover()
        except BaseException:
            self._db.close()
            raise

    # opening

    def _prepare(self) -> None:
        self._db.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        try:
            tables = self._db.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]
            if tables and self._db.execute("PRAGMA application_id").fetchone()[0] != _APP_ID:
                raise LedgerError(f"{self.path} is a database of another program")
        except sqlite3.DatabaseError as exc:
            if isinstance(exc, sqlite3.OperationalError):
                raise
            raise LedgerError(f"{self.path} is not a state database") from exc
        self._enable_wal()
        self._db.execute("PRAGMA synchronous = FULL")  # a commit is on disk before the money is spent
        with self._write() as db:
            if not db.execute("PRAGMA application_id").fetchone()[0]:
                for statement in _SCHEMA:
                    db.execute(statement)
                db.execute(f"PRAGMA application_id = {_APP_ID}")
                db.execute(f"PRAGMA user_version = {_VERSION}")
        found = self._db.execute("PRAGMA user_version").fetchone()[0]
        if found != _VERSION:
            raise LedgerError(f"{self.path} has format {found}, and this version of reckon-proxy reads {_VERSION}")

    def _enable_wal(self) -> None:
        # Switching a new file to WAL can report "locked" at once, without waiting for the busy timeout.
        deadline = time.monotonic() + BUSY_TIMEOUT_MS / 1000
        while True:
            try:
                self._db.execute("PRAGMA journal_mode = WAL")
                return
            except sqlite3.OperationalError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.02)

    def _join(self, budget_usd: Decimal | None) -> None:
        with self._write() as db:
            stored = db.execute("SELECT budget FROM account").fetchone()[0]
            if budget_usd is not None and stored is not None and _units(budget_usd) != stored:
                raise LedgerError(
                    f"{self.path} already has a budget of ${_usd(stored).normalize():f}, not ${budget_usd}. "
                    f"Leave --budget-usd out to use it, or change it for everyone with: "
                    f"reckon-proxy status --state-db {self.path} --set-budget-usd {budget_usd}"
                )
            db.execute(
                "INSERT INTO sessions VALUES (?, ?, ?, ?, NULL)", (self.session, self.source, os.getpid(), time.time())
            )
            if budget_usd is not None and stored is None:
                self._set_budget(db, budget_usd)
            self._recover(db)

    def recover(self) -> int:
        """Book what dead processes still had on hold. Returns how many holds that was."""
        with self._write() as db:
            return self._recover(db)

    def _recover(self, db: sqlite3.Connection) -> int:
        running = db.execute("SELECT id, kind, pid FROM sessions WHERE ended IS NULL").fetchall()
        recovered = 0
        for session, kind, pid in running:
            if session == self.session or _alive(pid):
                continue
            recovered += self._end(db, session, kind)
        return recovered

    def _end(self, db: sqlite3.Connection, session: str, kind: str) -> int:
        """Mark a session as over, and count whatever it still had on hold as spent."""
        db.execute("UPDATE sessions SET ended = ? WHERE id = ?", (time.time(), session))
        rows = db.execute("SELECT id, name, amount FROM holds WHERE session = ? AND recovered = 0", (session,))
        left = rows.fetchall()
        for hold, name, amount in left:
            # It was sent, or about to be. Only the provider knows, so it counts.
            db.execute("UPDATE holds SET recovered = 1 WHERE id = ?", (hold,))
            self._spend(db, "recovered", name, amount, {"from_session": session, "estimated": True}, kind)
        return len(left)

    # transactions

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        """The write lock is taken first, so nothing read inside can be out of date by the time it's acted on."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
                self._db.execute("COMMIT")
            except BaseException:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise

    def _event(
        self, db: sqlite3.Connection, kind: str, name: str, amount: int, details: dict[str, Any], source: str = ""
    ) -> None:
        db.execute(
            "INSERT INTO events (at, session, source, kind, name, amount, details) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (time.time(), self.session, source or self.source, kind, _storable(name), amount, json.dumps(details)),
        )

    def _spend(
        self, db: sqlite3.Connection, kind: str, name: str, amount: int, details: dict[str, Any], source: str = ""
    ) -> None:
        db.execute("UPDATE account SET spent = spent + ?", (amount,))
        self._event(db, kind, name, amount, details, source)

    @staticmethod
    def _balance(db: sqlite3.Connection) -> tuple[int, int, int | None]:
        spent, budget = db.execute("SELECT spent, budget FROM account").fetchone()
        reserved = db.execute("SELECT coalesce(sum(amount), 0) FROM holds WHERE recovered = 0").fetchone()[0]
        return spent, reserved, budget

    # spending

    def affords(self, usd: Decimal) -> bool:
        """Whether a charge would be accepted right now. Only the charge itself decides."""
        with self._read() as db:
            spent, reserved, budget = self._balance(db)
        return budget is None or usd <= 0 or spent + reserved + _units(usd) <= budget

    def charge(self, name: str, usd: Decimal) -> None:
        """Spend a known amount now, or raise SharedOverBudget. Free calls are always allowed."""
        amount = _units(usd)
        with self._write() as db:
            spent, reserved, budget = self._balance(db)
            if budget is not None and amount > 0 and spent + reserved + amount > budget:
                raise SharedOverBudget(_usd(spent + reserved), _usd(budget))
            self._spend(db, "tool_call", name, amount, {})

    def reserve(self, name: str, usd: Decimal) -> int:
        """Hold what a request is expected to cost, or raise SharedOverBudget. Returns the hold's number."""
        amount = _units(usd)
        with self._write() as db:
            spent, reserved, budget = self._balance(db)
            committed = spent + reserved
            if budget is not None and (committed >= budget or committed + amount > budget):
                raise SharedOverBudget(_usd(committed), _usd(budget))
            cursor = db.execute(
                "INSERT INTO holds (session, name, amount) VALUES (?, ?, ?)", (self.session, _storable(name), amount)
            )
            assert cursor.lastrowid is not None
            return cursor.lastrowid

    def update(self, hold: int, usd: Decimal) -> None:
        """What it has cost so far, which is what counts if this process dies now."""
        with self._write() as db:
            db.execute("UPDATE holds SET amount = ? WHERE id = ? AND recovered = 0", (_units(usd), hold))

    def settle(self, hold: int, parts: list[tuple[str, Decimal, dict[str, Any]]]) -> None:
        """Replace a hold with what it really cost, one part per model that ran."""
        with self._write() as db:
            booked = self._drop(db, hold)
            for i, (name, usd, details) in enumerate(parts):
                self._spend(db, "model_call" if i == 0 else "model_step", name, _units(usd), details)
            if booked and parts:
                self._spend(db, "correction", parts[0][0], -booked, {"reason": "already counted when recovered"})

    def release(self, hold: int) -> None:
        """The request cost nothing."""
        with self._write() as db:
            if booked := self._drop(db, hold):
                self._spend(db, "correction", "", -booked, {"reason": "the request cost nothing"})

    @staticmethod
    def _drop(db: sqlite3.Connection, hold: int) -> int:
        """Remove a hold, and return what was already booked for it by another process."""
        row = db.execute("SELECT amount, recovered FROM holds WHERE id = ?", (hold,)).fetchone()
        db.execute("DELETE FROM holds WHERE id = ?", (hold,))
        return row[0] if row and row[1] else 0

    def record(self, kind: str, name: str, **details: Any) -> None:
        """Something that costs nothing: a failure, a loop, a refusal."""
        with self._write() as db:
            self._event(db, kind, name, 0, details)

    def _set_budget(self, db: sqlite3.Connection, usd: Decimal) -> None:
        if usd > _MOST_USD:
            raise LedgerError(f"a shared budget can be ${_MOST_USD:,} at most")
        db.execute("UPDATE account SET budget = ?", (_units(usd),))
        self._event(db, "budget_set", "", 0, {"budget_usd": float(usd)})

    def set_budget(self, usd: Decimal) -> None:
        with self._write() as db:
            self._set_budget(db, usd)

    def close(self) -> None:
        with self._lock:
            try:
                with self._write() as db:
                    self._end(db, self.session, self.source)
            finally:
                self._db.close()

    # reading

    def balance(self) -> Balance:
        with self._read() as db:
            spent, reserved, budget = self._balance(db)
        return Balance(_usd(spent), _usd(reserved), None if budget is None else _usd(budget))

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        """One consistent view, without holding up writers."""
        with self._lock:
            self._db.execute("BEGIN")
            try:
                yield self._db
            finally:
                self._db.execute("COMMIT")

    def version(self) -> int:
        """Changes whenever another process has written something."""
        with self._lock:
            return self._db.execute("PRAGMA data_version").fetchone()[0]

    def snapshot(self) -> dict[str, Any]:
        with self._read() as db:
            spent, reserved, budget = self._balance(db)
            kinds = dict(db.execute("SELECT kind, count(*) FROM events GROUP BY kind").fetchall())
            names = db.execute(
                """SELECT source, name, sum(kind IN ('model_call', 'tool_call', 'recovered')),
                          sum(kind = 'tool_failed'), sum(kind LIKE '%_block'), sum(amount)
                   FROM events WHERE name != '' GROUP BY source, name ORDER BY sum(amount) DESC, name"""
            ).fetchall()
            sessions = db.execute("SELECT id, kind, pid, started FROM sessions WHERE ended IS NULL ORDER BY started")
            running = [
                {"id": i, "kind": kind, "pid": pid, "started_at": at} for i, kind, pid, at in sessions if _alive(pid)
            ]
            last = db.execute("SELECT coalesce(max(id), 0) FROM events").fetchone()[0]
            routed, saved = db.execute(
                "SELECT count(*), coalesce(sum(json_extract(details, '$.saved_usd')), 0) FROM events"
                " WHERE kind = 'model_call' AND details LIKE '%\"saved_usd\"%'"
            ).fetchone()

        def rows(source: str) -> list[dict[str, Any]]:
            return [
                {"name": name, "calls": calls, "failed": failed, "blocked": blocked, "cost_usd": float(_usd(amount))}
                for origin, name, calls, failed, blocked, amount in names
                if origin == source
            ]

        return {
            "schema": "reckon-proxy/state/v1",
            "budget_usd": None if budget is None else float(_usd(budget)),
            "spent_usd": float(_usd(spent)),
            "reserved_usd": float(_usd(reserved)),
            "events": {kind: kinds[kind] for kind in sorted(kinds)},
            "models": rows("gateway"),
            "tools": rows("wrap"),
            "routing": {"requests": routed, "saved_usd": round(saved, 9)},
            "sessions": running,
            "last_event": last,
        }

    def traffic(self) -> Traffic:
        """The model calls so far. Attempts and hidden steps of a request count towards its tokens and its cost."""
        with self._read() as db:
            rows = db.execute(
                "SELECT at, kind, amount, details FROM events WHERE kind IN ('model_call', 'model_step', 'recovered')"
                " AND source = 'gateway' ORDER BY id"
            ).fetchall()
        requests = prompt = output = units = left_out = 0
        times, by_hour = [], Counter[int]()
        for at, kind, amount, details in rows:
            tokens = json.loads(details)
            if not tokens.get("input_tokens") and not tokens.get("output_tokens"):
                left_out += kind != "model_step"
                continue
            prompt, output = prompt + tokens.get("input_tokens", 0), output + tokens.get("output_tokens", 0)
            units += amount
            if kind == "model_call":
                requests += 1
                times.append(at)
                by_hour[int(at // 3600)] += 1
        hours = (max(times) - min(times)) / 3600 if times else 0.0
        busiest = max(by_hour.values(), default=0)
        return Traffic(requests, prompt, output, float(_usd(units)), hours, busiest, left_out)

    def events(self, after: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        """Events with a higher number than `after`, oldest first. A negative `after` means the latest ones."""
        with self._read() as db:
            if after < 0:
                query = "SELECT * FROM (SELECT * FROM events ORDER BY id DESC LIMIT ?) ORDER BY id"
                rows = db.execute(query, (limit,)).fetchall()
            else:
                rows = db.execute("SELECT * FROM events WHERE id > ? ORDER BY id LIMIT ?", (after, limit)).fetchall()
        return [
            {
                "id": i, "at": at, "session": session, "source": source, "kind": kind, "name": name,
                "cost_usd": float(_usd(amount)), "details": json.loads(details),
            }
            for i, at, session, source, kind, name, amount, details in rows
        ]  # fmt: skip
