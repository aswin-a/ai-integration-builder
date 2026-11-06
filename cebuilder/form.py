"""The declarative connector form.

The AI's only output is one of these forms. The engine (engine.py) is the only
thing that executes it. Nothing in a form is code: it is data that the engine
interprets, and validate_form() rejects anything the engine would not run.
"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

FORM_VERSION = "1"
ALLOWED_METHODS = ("GET", "HEAD")              # MVP: read-only (Decision #29)
AUTH_TYPES = ("bearer", "api_key_header", "basic")  # static tokens only (Decision #23)
PAGINATION_STYLES = ("none", "next_url", "link_header", "cursor_param", "offset", "page_number")
LAST_ACTIVE_SOURCES = ("user_field", "aggregate", "none")
CANONICAL_STATUS = ("active", "inactive", "suspended", "deprovisioned", "pending")
EVIDENCE_TYPES = ("openapi", "doc_quote", "inferred", "seen_in_test")
CONTRACT_REQUIRED = ("external_id", "email", "status")          # Decision #17
CONTRACT_RECOMMENDED = ("role", "is_admin")
CONTRACT_OPTIONAL = ("name", "created_at")
CONTRACT_FIELDS = CONTRACT_REQUIRED + CONTRACT_RECOMMENDED + CONTRACT_OPTIONAL
BUILTIN_VARS = ("now",)  # plus days_ago:N
_PLACEHOLDER = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_:]*)\}")

# ---------------------------------------------------------------------------
# JSON schema handed to the model as the output channel (forced tool call).
# It is deliberately simple; validate_form() enforces the hard rules.
# ---------------------------------------------------------------------------
_request = {
    "type": "object",
    "properties": {
        "method": {"type": "string", "enum": list(ALLOWED_METHODS)},
        "path": {"type": "string", "description": "Path relative to base_url, starting with '/'. May contain {vars}."},
        "query": {"type": "object", "additionalProperties": {"type": "string"}},
    },
    "required": ["method", "path"],
}
_pagination = {
    "type": "object",
    "properties": {
        "style": {"type": "string", "enum": list(PAGINATION_STYLES)},
        "next_url_path": {"type": "string", "description": "next_url: JSON path to the full next-page URL"},
        "cursor_path": {"type": "string", "description": "cursor_param: JSON path to the next cursor"},
        "cursor_param": {"type": "string", "description": "cursor_param: query param that takes the cursor"},
        "limit_param": {"type": "string"},
        "limit": {"type": "integer"},
        "offset_param": {"type": "string"},
        "page_param": {"type": "string"},
        "start_page": {"type": "integer"},
    },
    "required": ["style"],
}
_field = {
    "type": "object",
    "properties": {
        "path": {"type": "string", "description": "JSON path inside one record, e.g. user.email or profile.login"},
        "constant": {"type": "string"},
        "map": {"type": "object", "additionalProperties": {"type": "string"},
                "description": "status only: vendor value -> one of " + ", ".join(CANONICAL_STATUS)},
        "true_values": {"type": "array", "items": {"type": "string"}, "description": "is_admin only"},
    },
}
_evidence = {
    "type": "object",
    "properties": {
        "type": {"type": "string", "enum": list(EVIDENCE_TYPES)},
        "ref": {"type": "string", "description": "OpenAPI pointer or a short (<25 words) quote from the docs"},
    },
    "required": ["type", "ref"],
}

FORM_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "form_version": {"type": "string", "enum": [FORM_VERSION]},
        "app": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
        "connection": {
            "type": "object",
            "properties": {
                "base_url": {"type": "string", "description": "https://host[/prefix] of the API, never the docs site"},
                "auth": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string", "enum": list(AUTH_TYPES)},
                        "header_name": {"type": "string"},
                        "prefix": {"type": "string", "description": "e.g. 'Bearer ' or 'SSWS '"},
                        "credential_label": {"type": "string", "description": "What the admin should paste, e.g. 'Personal Access Token'"},
                    },
                    "required": ["type"],
                },
                "default_headers": {"type": "object", "additionalProperties": {"type": "string"}},
                "requests_per_minute": {"type": "integer"},
                "error_message_path": {"type": "string"},
                "max_page_size": {"type": "integer"},
            },
            "required": ["base_url", "auth"],
        },
        "bootstrap": {
            "type": "array",
            "description": "Calls made first (e.g. who-am-i) whose values feed later calls as {vars}",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "request": _request,
                    "extract": {"type": "object", "additionalProperties": {"type": "string"},
                                "description": "var name -> JSON path in the response"},
                },
                "required": ["id", "request", "extract"],
            },
        },
        "users": {
            "type": "object",
            "properties": {
                "request": _request,
                "records_path": {"type": "string", "description": "JSON path to the array of records ('' if the body is the array)"},
                "pagination": _pagination,
                "fields": {"type": "object", "properties": {k: _field for k in CONTRACT_FIELDS}},
            },
            "required": ["request", "records_path", "pagination", "fields"],
        },
        "last_active": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "enum": list(LAST_ACTIVE_SOURCES)},
                "label": {"type": "string", "description": "Plain-English description, e.g. 'Last sign-in'"},
                "path": {"type": "string", "description": "user_field: JSON path in the user record"},
                "aggregate": {
                    "type": "object",
                    "properties": {
                        "request": _request,
                        "records_path": {"type": "string"},
                        "pagination": _pagination,
                        "user_key_path": {"type": "string", "description": "path in each record to the user key(s); use [] for arrays"},
                        "date_path": {"type": "string"},
                        "function": {"type": "string", "enum": ["max"]},
                    },
                },
            },
            "required": ["source"],
        },
        "evidence": {"type": "object", "additionalProperties": _evidence,
                     "description": "Keyed by dotted form location, e.g. 'users.fields.email'"},
        "questions": {
            "type": "array",
            "description": "Only what the docs could not settle. Each must change the form.",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "text": {"type": "string"},
                    "options": {"type": "array", "items": {"type": "object", "properties": {
                        "label": {"type": "string"},
                        "set": {"type": "object", "description": "dotted form location -> value to set if chosen"}}}},
                    "recommended": {"type": "integer"},
                },
                "required": ["id", "text", "options"],
            },
        },
        "excluded_writes": {"type": "array", "items": {"type": "string"},
                            "description": "Write operations seen in the docs and excluded, e.g. 'POST /scheduling_links'"},
    },
    "required": ["form_version", "app", "connection", "users", "last_active", "evidence"],
}


# ---------------------------------------------------------------------------
# JSON paths: "a.b", "a[0].b", "a[].b" (flatten). Missing -> None.
# ---------------------------------------------------------------------------
_TOKEN = re.compile(r"([^.\[\]]+)|\[(\d*)\]")


def get_path(obj: Any, path: str | None) -> Any:
    if path is None:
        return None
    if path == "":
        return obj
    cur: list[Any] = [obj]
    flattened = False
    for name, idx in _TOKEN.findall(path):
        nxt: list[Any] = []
        for item in cur:
            if name:
                if isinstance(item, dict) and name in item:
                    nxt.append(item[name])
            elif idx == "":
                flattened = True
                if isinstance(item, list):
                    nxt.extend(item)
            else:
                if isinstance(item, list) and int(idx) < len(item):
                    nxt.append(item[int(idx)])
        cur = nxt
    if flattened:
        return cur
    return cur[0] if cur else None


def set_dotted(form: dict, dotted: str, value: Any) -> None:
    keys = dotted.split(".")
    cur = form
    for k in keys[:-1]:
        cur = cur.setdefault(k, {})
    cur[keys[-1]] = value


def get_dotted(form: dict, dotted: str) -> Any:
    cur: Any = form
    for k in dotted.split("."):
        if not isinstance(cur, dict) or k not in cur:
            return None
        cur = cur[k]
    return cur


def api_host(form: dict) -> str:
    return (urlparse(form.get("connection", {}).get("base_url", "")).hostname or "").lower()


def all_requests(form: dict) -> list[tuple[str, dict]]:
    out = [(f"bootstrap.{b.get('id')}", b.get("request", {})) for b in form.get("bootstrap", []) or []]
    out.append(("users", form.get("users", {}).get("request", {})))
    agg = (form.get("last_active") or {}).get("aggregate")
    if (form.get("last_active") or {}).get("source") == "aggregate" and agg:
        out.append(("last_active.aggregate", agg.get("request", {})))
    return out


# ---------------------------------------------------------------------------
# Validation: the engine refuses to run anything that fails here.
# ---------------------------------------------------------------------------
_SECRETISH = re.compile(r"(eyJ[a-zA-Z0-9_-]{10,}|00[a-zA-Z0-9_-]{30,}|sk-[a-zA-Z0-9]{20,}|[a-f0-9]{32,})")


def validate_form(form: Any) -> list[str]:
    errs: list[str] = []
    if not isinstance(form, dict):
        return ["form is not an object"]
    if form.get("form_version") != FORM_VERSION:
        errs.append(f"form_version must be '{FORM_VERSION}'")
    conn = form.get("connection") or {}
    base = conn.get("base_url", "")
    u = urlparse(base)
    if u.scheme != "https" or not u.hostname:
        errs.append("connection.base_url must be an https URL")
    auth = conn.get("auth") or {}
    if auth.get("type") not in AUTH_TYPES:
        errs.append(f"connection.auth.type must be one of {AUTH_TYPES} (OAuth is V2)")
    if auth.get("type") == "api_key_header" and not auth.get("header_name"):
        errs.append("connection.auth.header_name is required for api_key_header")

    # Collect declared variables (bootstrap extracts).
    declared = set()
    for b in form.get("bootstrap", []) or []:
        declared.update((b.get("extract") or {}).keys())

    for where, req in all_requests(form):
        if not isinstance(req, dict):
            errs.append(f"{where}.request missing")
            continue
        if req.get("method") not in ALLOWED_METHODS:
            errs.append(f"{where}: method {req.get('method')!r} not allowed (GET/HEAD only)")
        path = req.get("path", "")
        if not isinstance(path, str) or not path.startswith("/") or "://" in path or ".." in path:
            errs.append(f"{where}: path must be relative to base_url and start with '/'")
        texts = [path] + [str(v) for v in (req.get("query") or {}).values()]
        for t in texts:
            for var in _PLACEHOLDER.findall(t):
                if var not in declared and var not in BUILTIN_VARS and not re.fullmatch(r"days_ago:\d{1,4}", var):
                    errs.append(f"{where}: unknown variable {{{var}}}")
            if _SECRETISH.search(t):
                errs.append(f"{where}: looks like a hard-coded secret")

    users = form.get("users") or {}
    _validate_pagination("users.pagination", users.get("pagination"), errs)
    fields = users.get("fields") or {}
    for f in CONTRACT_REQUIRED:
        spec = fields.get(f)
        if not isinstance(spec, dict) or not (spec.get("path") or spec.get("constant")):
            errs.append(f"users.fields.{f} is required (path or constant)")
    for f in fields:
        if f not in CONTRACT_FIELDS:
            errs.append(f"users.fields.{f} is outside the data contract")
    smap = (fields.get("status") or {}).get("map") or {}
    for k, v in smap.items():
        if v not in CANONICAL_STATUS:
            errs.append(f"users.fields.status.map[{k!r}] -> {v!r} is not a canonical status")
    if (fields.get("status") or {}).get("constant") not in (None, *CANONICAL_STATUS):
        errs.append("users.fields.status.constant must be a canonical status")

    la = form.get("last_active") or {}
    src = la.get("source")
    if src not in LAST_ACTIVE_SOURCES:
        errs.append("last_active.source invalid")
    if src == "user_field" and not la.get("path"):
        errs.append("last_active.path required for user_field")
    if src == "aggregate":
        agg = la.get("aggregate") or {}
        for k in ("request", "records_path", "user_key_path", "date_path"):
            if k not in agg:
                errs.append(f"last_active.aggregate.{k} required")
        _validate_pagination("last_active.aggregate.pagination", agg.get("pagination") or {"style": "none"}, errs)

    for k, ev in (form.get("evidence") or {}).items():
        if not isinstance(ev, dict) or ev.get("type") not in EVIDENCE_TYPES:
            errs.append(f"evidence[{k}] invalid type")
    return errs


def _validate_pagination(where: str, p: Any, errs: list[str]) -> None:
    if not isinstance(p, dict) or p.get("style") not in PAGINATION_STYLES:
        errs.append(f"{where}.style must be one of {PAGINATION_STYLES}")
        return
    need = {"next_url": ["next_url_path"], "cursor_param": ["cursor_path", "cursor_param"],
            "offset": ["offset_param", "limit_param"], "page_number": ["page_param"]}.get(p["style"], [])
    for k in need:
        if not p.get(k):
            errs.append(f"{where}.{k} required for style {p['style']}")


def confidence_for(form: dict, location: str) -> str:
    """Decision #22: confidence comes from evidence type, never from the model."""
    ev = (form.get("evidence") or {}).get(location)
    t = ev.get("type") if isinstance(ev, dict) else None
    return {"openapi": "High", "doc_quote": "Medium", "inferred": "Low", "seen_in_test": "Verified"}.get(t, "Low")
