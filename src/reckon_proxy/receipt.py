"""Writing, signing and verifying receipts."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from pathlib import Path
from typing import Any

KEY_ENV = "RECKON_PROXY_SIGNING_KEY"


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _mac(receipt: dict[str, Any], key: str) -> str:
    body = {k: v for k, v in receipt.items() if k != "signature"}
    return hmac.new(key.encode(), canonical(body).encode(), hashlib.sha256).hexdigest()


def sign(receipt: dict[str, Any], key: str | None) -> dict[str, Any]:
    """HMAC-SHA256 over the canonical JSON. Without a key the signature is null, never a fake one."""
    signature = {"alg": "HMAC-SHA256", "value": _mac(receipt, key)} if key else None
    return {**receipt, "signature": signature}


def verify(receipt: dict[str, Any], key: str) -> bool:
    signature = receipt.get("signature")
    if not isinstance(signature, dict) or signature.get("alg") != "HMAC-SHA256":
        return False
    return hmac.compare_digest(str(signature.get("value")).encode(), _mac(receipt, key).encode())


def write(receipt: dict[str, Any], out: Path) -> Path:
    """Write atomically. A directory gets one file per session, so parallel sessions don't overwrite each other."""
    if out.is_dir():
        out = out / f"receipt-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{os.getpid()}.json"
    tmp = out.with_name(f".{out.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(receipt, indent=2) + "\n")
    tmp.replace(out)
    return out
