"""Finding credentials in text that is about to leave this machine.

It knows the shapes of common keys. A secret with no recognizable shape, such as a password, or one that is encoded
or split in two, gets past it.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

MASK = "[REDACTED_SECRET]"

# Not in the middle of a longer token, such as base64. An escape like the \n of a JSON string does not count as one:
# OpenAI's tool arguments are JSON inside a string, so a key on a line of its own comes right after it.
_START = r"(?:(?<![A-Za-z0-9_-])|(?<=\\[nrtbf])|(?<=\\u[0-9a-fA-F]{4}))"
_PATTERNS = {
    "Anthropic key": _START + r"sk-ant-[A-Za-z0-9_-]{16,}",
    "OpenAI key": _START + r"sk-(?:proj|svcacct|admin)-[A-Za-z0-9_-]{16,}",
    # Any other sk- key. It has to have a digit and a long unbroken run, unlike sk-loading-spinner.
    "sk- key": _START + r"sk-(?!ant-|proj-|svcacct-|admin-)(?=[a-z0-9-]{0,12}[A-Za-z0-9]{20})(?=[A-Za-z-]*\d)"
    r"[A-Za-z0-9_-]{20,}",
    "GitHub token": r"(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{22,})",
    "AWS access key": _START + r"(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9])",
    "Google API key": _START + r"AIza[0-9A-Za-z_-]{35}(?![0-9A-Za-z_-])",
    "PyPI token": _START + r"pypi-(?=[a-z0-9_-]*[A-Z])[A-Za-z0-9_-]{32,}",
    # The rest of the key too, if it is there, with real line breaks or with the \n of a JSON string.
    "private key": r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"
    r"(?:(?:[A-Za-z0-9+/=\s:,.]|\\[nr]|-(?!----))*+-----END (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"
    r"|(?:[A-Za-z0-9+/=]{16,}|\s|\\[nr])*+)",
}

# Text that a match has to contain. Looking for it first is much faster than running the pattern.
_HINTS = {
    "Anthropic key": ("sk-ant-",),
    "OpenAI key": ("sk-proj-", "sk-svcacct-", "sk-admin-"),
    "sk- key": ("sk-",),
    "GitHub token": ("ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_"),
    "AWS access key": ("AKIA", "ASIA"),
    "Google API key": ("AIza",),
    "PyPI token": ("pypi-",),
    "private key": ("PRIVATE KEY",),
}

# What the provider itself produced and checks when it comes back. Changing it would break the conversation.
_OPAQUE = {"signature", "encrypted_content", "thinking", "thoughtSignature", "thought_signature"}


@dataclass
class SecretGuard:
    redact: bool = False  # mask instead of refusing
    known: Iterable[str] = ()  # exact values to look for as well, such as the key the gateway holds
    _patterns: list[tuple[str, tuple[str, ...], re.Pattern[str]]] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._patterns = [(name, _HINTS[name], re.compile(pattern)) for name, pattern in _PATTERNS.items()]
        self._patterns += [("gateway's own key", (value,), re.compile(re.escape(value))) for value in self.known]
        self.known = ()

    def clean(self, value: Any) -> tuple[Any, list[str]]:
        """A copy with every credential masked, and what kinds were found. The value itself is not changed."""
        found: list[str] = []

        def mask(text: str) -> str:
            for name, hints, pattern in self._patterns:
                if not any(hint in text for hint in hints):
                    continue
                text, count = pattern.subn(MASK, text)
                if count:
                    found.append(name)
            return text

        return _walk(value, mask), list(dict.fromkeys(found))


def _walk(value: Any, change: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return change(value)
    if isinstance(value, dict):
        return {change(k): v if k in _OPAQUE and isinstance(v, str) else _walk(v, change) for k, v in value.items()}
    return [_walk(v, change) for v in value] if isinstance(value, list) else value
