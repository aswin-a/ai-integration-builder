"""Deterministic redactor between the data plane and the AI (Decision #30).

The AI sees the *shape* of a response (keys, types, formats, array lengths),
never the values. Emails, names, ids and URLs become type tags."""
from __future__ import annotations

import re
from typing import Any

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}([T ][\d:.]+)?(Z|[+-]\d{2}:?\d{2})?$")
_URL = re.compile(r"^https?://")
_UUID = re.compile(r"^[0-9a-fA-F-]{16,}$")

# Short enum-like strings (e.g. status, role) are useful to the AI for status
# mapping and carry no personal data. Allow only these exact keys through.
ENUM_KEYS = {"status", "role", "state", "type", "kind", "account_status", "user_status"}


def shape(v: Any, key: str | None = None, depth: int = 0, enum_values: dict[str, set] | None = None) -> Any:
    if depth > 6:
        return "<...>"
    if isinstance(v, dict):
        return {k: shape(x, k, depth + 1, enum_values) for k, x in list(v.items())[:60]}
    if isinstance(v, list):
        if not v:
            return []
        return [shape(v[0], key, depth + 1, enum_values), f"<array: {len(v)} items>"]
    if isinstance(v, bool):
        return "<bool>"
    if isinstance(v, (int, float)):
        return "<number>"
    if v is None:
        return "<null>"
    s = str(v)
    if key and key.lower() in ENUM_KEYS and len(s) <= 24 and re.fullmatch(r"[A-Za-z_ -]+", s):
        if enum_values is not None:
            enum_values.setdefault(key, set()).add(s)
        return f"<enum: {s}>"
    if _EMAIL.match(s):
        return "<string:email>"
    if _DATE.match(s):
        return "<string:datetime>"
    if _URL.match(s):
        # keep host + path template only, so the AI can reason about next-page links
        m = re.match(r"^(https?://[^/?#]+)([^?#]*)(\?[^#]*)?", s)
        params = sorted({p.split("=")[0] for p in (m.group(3) or "?")[1:].split("&") if p}) if m else []
        path = re.sub(r"/[A-Za-z0-9_-]{8,}", "/<id>", m.group(2)) if m else ""
        return f"<string:url {m.group(1) if m else ''}{path}" + (f" params={params}" if params else "") + ">"
    if _UUID.match(s):
        return "<string:id>"
    return f"<string len={len(s)}>"


def collect_status_values(records_raw: list, path: str | None) -> list[str]:
    from .form import get_path
    vals = set()
    for r in records_raw[:500]:
        v = get_path(r, path) if path else None
        if isinstance(v, str) and len(v) <= 24 and re.fullmatch(r"[A-Za-z_ -]+", v):
            vals.add(v)
    return sorted(vals)
