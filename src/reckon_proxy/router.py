"""Choosing a cheaper model for a task that looks small, before anything is sent.

The choice is made from what the person typed (how long it is, how many files it names, how much code it has, whether
there is a stack trace or talk of security) and from how the work is going (how many turns it took, how many tool calls
failed). There is no model in this and nothing random, so the same conversation always gets the same answer. Whether
the cheaper model does the job as well isn't known here. That has to be measured on your own work.

APIs get the whole conversation with every request, so the choice is made again each time. It can only move towards
the model that was asked for: a later message can make a task harder and never easier. Going back and forth would lose
the provider's prompt cache at every turn.
"""

from __future__ import annotations

import ast
import re
import threading
import warnings
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass, field

from .pricing import Price, PriceBook, Usage, cost, key

EASY, MEDIUM, HARD = "easy", "medium", "hard"
TIERS = (EASY, MEDIUM)  # hard tasks always stay on the model that was asked for
AUTO, CONSERVATIVE = "auto", "conservative"  # conservative routes easy tasks only, and gives up on them sooner

# Where each maker's own models are used
DEFAULTS = {
    "claude": {EASY: "claude-haiku-5-5", MEDIUM: "claude-sonnet-5-6"},
    "gpt": {EASY: "gpt-6-luna", MEDIUM: "gpt-6.1-terra"},
    "gemini": {EASY: "gemini-3.5-flash-lite", MEDIUM: "gemini-3.8-flash"},
}

EASY_CHARS, EASY_FILES, EASY_SYMBOLS = 600, 1, 4
HARD_CHARS, HARD_FILES, HARD_SYMBOLS = 4000, 4, 25
MOST_TURNS = {AUTO: 40, CONSERVATIVE: 15}  # replies by the model so far
MOST_FAILURES = {AUTO: 3, CONSERVATIVE: 1}  # failed tool calls so far
ASIDE_CHARS = 60  # a later message this short, such as "yes, go on", says nothing about difficulty
_REMEMBERED = 2000  # conversations that a cheaper model turned down

_TRACE = re.compile(
    r"Traceback \(most recent call last\)|^\s*File \".{1,300}\", line \d|^\s+at \S.{0,300}[:(]\d+"
    r"|\bpanicked at\b|^goroutine \d+ \[|^Caused by: |\bSegmentation fault\b|^E {3,}\S",
    re.MULTILINE,
)
_FILE = re.compile(
    r"(?<![\w.])[\w./\\-]{0,200}\w\.(?:py|pyi|js|jsx|mjs|cjs|ts|tsx|go|rs|rb|java|kt|swift|c|h|cc|cpp|hpp|cs|php|sql|sh"
    r"|vue|svelte|scala|ex|exs|lua|toml|ya?ml|json|md|css|scss|html|tf|proto|ipynb)\b"
)
_FENCE = re.compile(r"^[ \t]*```([\w+-]*)[^\n]*\n(.*?)(?:^[ \t]*```|\Z)", re.MULTILINE | re.DOTALL)
# Declarations and branches in languages that aren't Python, and in Python that doesn't parse
_SYMBOL = re.compile(
    r"\b(?:def|class|func|function|fn|interface|struct|enum|trait|impl|if|for|while|switch|match|case|catch|except|try"
    r"|async|await|select|join)\b|=>|&&|\|\|",
    re.IGNORECASE,
)
_NODES = (
    ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda, ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try,
    ast.With, ast.AsyncWith, ast.BoolOp, ast.IfExp, ast.comprehension, ast.Match, ast.Await, ast.Yield, ast.YieldFrom,
)  # fmt: skip
# One small, closed job. Without one of these a short message is as likely to be "fix it" as "fix the typo".
_SMALL_JOB = re.compile(
    r"\b(?:renam(?:e|ing)|typos?|spelling|reword|rephrase|translate|summari[sz]e|docstrings?|comments?|format|lint"
    r"|sort|capitali[sz]e|bump|changelog|commit message|one-liner|what does|what is|list|convert|regex)\b",
    re.IGNORECASE,
)
_BIG_JOB = re.compile(
    r"\b(?:refactor\w*|architect\w*|redesign\w*|re-?writ\w+|migrat\w+|race condition|deadlock\w*|concurren\w+"
    r"|memory leak|root cause|investigat\w+|debug\w*|optimi[sz]\w+|prove|proof|algorithm\w*"
    r"|end.to.end|entire|whole (?:repo|project|codebase)|across the)\b",
    re.IGNORECASE,
)


_SECURITY = re.compile(
    r"\b(?:security|secur(?:e|ing)|insecure|vulnerab\w+|exploit\w*|CVE-\d+|XSS|CSRF|SSRF|injection|sanitiz\w+"
    r"|auth(?:n|z|entication|orization)?|oauth\w*|JWTs?|passwords?|credentials?|secrets?|encrypt\w*|decrypt\w*"
    r"|crypto\w*|permissions?|privileges?|sandbox\w*|payments?)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Assessment:
    level: str
    chars: int = 0
    files: int = 0
    symbols: int = 0
    trace: bool = False
    turns: int = 0
    failures: int = 0
    why: str = ""

    def details(self) -> dict[str, object]:
        """For the event log. Numbers only, never what was typed."""
        return {"level": self.level, "chars": self.chars, "files": self.files, "symbols": self.symbols,
                "trace": self.trace, "turns": self.turns, "failures": self.failures, "why": self.why}  # fmt: skip


def count_symbols(language: str, code: str) -> int:
    if language.lower() in ("", "py", "python", "python3"):
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                return sum(isinstance(node, _NODES) for node in ast.walk(ast.parse(code)))
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            pass
    return sum(1 for _ in _SYMBOL.finditer(code))


def assess(said: Iterable[str], turns: int = 0, failures: int = 0, policy: str = AUTO) -> Assessment:
    """How hard the whole conversation looks so far. `said` is each message a person typed, oldest first."""
    messages = [text for text in said if text.strip()]
    longest = max(map(len, messages), default=0)
    going = {
        "nobody typed anything": not messages,
        "a long message": longest > HARD_CHARS,
        "many turns": turns >= MOST_TURNS[policy],
        "failing tool calls": failures >= MOST_FAILURES[policy],
    }
    if why := next((reason for reason, found in going.items() if found), ""):
        return Assessment(HARD, longest, turns=turns, failures=failures, why=why)
    files: set[str] = set()
    symbols, trace = 0, False
    for text in messages:
        files.update(_FILE.findall(text))
        trace = trace or bool(_TRACE.search(text))
        symbols += sum(count_symbols(language, code) for language, code in _FENCE.findall(text))
    reasons = {
        "a stack trace": trace,
        "many files": len(files) >= HARD_FILES,
        "a lot of code": symbols >= HARD_SYMBOLS,
        "it touches security": any(_SECURITY.search(text) for text in messages),
        "a big job": any(_BIG_JOB.search(text) for text in messages),
    }
    if why := next((reason for reason, found in reasons.items() if found), ""):
        return Assessment(HARD, longest, len(files), symbols, trace, turns, failures, why)
    asked = [messages[0], *(text for text in messages[1:] if len(text) > ASIDE_CHARS)]
    small = longest <= EASY_CHARS and len(files) <= EASY_FILES and symbols <= EASY_SYMBOLS
    if small and all(_SMALL_JOB.search(text) for text in asked):
        return Assessment(EASY, longest, len(files), symbols, trace, turns, failures, "one small job")
    return Assessment(MEDIUM, longest, len(files), symbols, trace, turns, failures, "nothing hard in it")


def family(model: str) -> str:
    name = key(model)
    if re.match(r"(?:gpt|o\d|codex)", name):
        return "gpt"
    return name.partition("-")[0]


def never_dearer(new: Price, old: Price) -> bool:
    """Whether every kind of token costs no more, for short prompts and long ones, and some kind costs less."""
    kinds = ({"input": 1}, {"output": 1}, {"cache_read": 1}, {"write_short": 1}, {"write_long": 1})
    pairs = []
    for size in (0, 10**8):  # long prompts can cost more per token
        padding = Usage(cache_read=size)
        for kind in kinds:
            usage = padding + Usage(**kind)
            pairs.append((cost(new, usage) - cost(new, padding), cost(old, usage) - cost(old, padding)))
    return all(a <= b for a, b in pairs) and any(a < b for a, b in pairs)


@dataclass(frozen=True)
class Target:
    tier: str
    model: str
    url: str | None = None  # an OpenAI-compatible server that isn't OpenAI's


@dataclass
class Router:
    book: PriceBook
    policy: str = AUTO
    targets: Iterable[Target] = ()  # in place of DEFAULTS
    _refused: OrderedDict[str, None] = field(default_factory=OrderedDict, repr=False)
    _routed: OrderedDict[str, str] = field(default_factory=OrderedDict, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def __post_init__(self) -> None:
        self._own = {(family(t.model), t.tier): t.model for t in self.targets if t.url is None}
        self._servers = {t.tier: t.model for t in self.targets if t.url}
        self.urls = {t.model: t.url for t in self.targets if t.url}

    def choose(self, model: str, found: Assessment, conversation: str, servers: bool) -> str:
        """The model for this request. `servers` is whether the request is in a format other servers understand."""
        if found.level == HARD or (self.policy == CONSERVATIVE and found.level != EASY):
            return model
        with self._lock:
            if conversation in self._refused:
                return model
        maker, tier = family(model), found.level
        target = (self._servers.get(tier) if servers else None) or self._own.get((maker, tier))
        target = target or DEFAULTS.get(maker, {}).get(tier)
        old, new = self.book.get(model), self.book.get(target) if target else None
        # Prices change and targets can be the wrong way round, so this is checked every time.
        if target is None or old is None or new is None or not never_dearer(new, old):
            return model
        return target

    def turned_down(self, conversation: str) -> None:
        """The cheaper model failed here, so the rest of the conversation stays on the one that was asked for."""
        with self._lock:
            self._refused[conversation] = None
            while len(self._refused) > _REMEMBERED:
                self._refused.popitem(last=False)

    def moved(self, conversation: str, model: str) -> str | None:
        """Where the conversation was before, if this request goes somewhere else. "" for a new one."""
        with self._lock:
            before = self._routed.pop(conversation, "")
            self._routed[conversation] = model
            while len(self._routed) > _REMEMBERED:
                self._routed.popitem(last=False)
        return None if before == model else before
