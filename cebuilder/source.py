"""Step 1 / screen 03: read the docs safely.

- Fetch only from the domain the admin gave (redirects off-domain are refused).
- Snapshot + SHA-256 so the build is pinned to exactly what was read.
- Prefer OpenAPI. Slice it to read operations + auth + servers, so the model
  sees less (cost) and attackers get less surface (injection).
- Treat every byte as untrusted: scan for prompt-injection patterns and strip
  matches before anything reaches the model.
"""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
import urllib.request
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

try:  # optional: stdlib has no YAML parser
    import yaml  # type: ignore
except Exception:  # pragma: no cover
    yaml = None

HTTP_METHODS = ("get", "head", "post", "put", "patch", "delete")
RELEVANT = re.compile(r"user|member|people|person|account|me\b|org|team|group|seat|activity|audit|log|login|event|admin|directory", re.I)
MAX_DOC_CHARS = 150_000   # ~40k tokens: keeps Haiku in its <100k-token price tier and calls fast


@dataclass
class DocBundle:
    kind: str                     # "openapi" | "html" | "text"
    source: str                   # URL or file path
    domain: str | None
    sha256: str
    raw_bytes: int
    text_for_model: str           # sliced + sanitized
    read_paths: list[str] = field(default_factory=list)       # evidence set: GET paths found
    write_ops: list[str] = field(default_factory=list)        # "POST /x" seen and excluded
    servers: list[str] = field(default_factory=list)
    injection_findings: list[dict] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)


class _SameDomainRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, domain: str):
        self.domain = domain

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        host = (urlparse(newurl).hostname or "").lower()
        if host != self.domain:
            raise ValueError(f"Docs redirected to another domain ({host}); refused")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(source: str) -> tuple[bytes, str | None, str]:
    """Returns (bytes, domain, content_type)."""
    if os.path.exists(source):
        with open(source, "rb") as f:
            return f.read(), None, ""
    u = urlparse(source)
    if u.scheme != "https":
        raise ValueError("Docs must be an https URL or a local file")
    domain = (u.hostname or "").lower()
    opener = urllib.request.build_opener(_SameDomainRedirect(domain))
    req = urllib.request.Request(source, headers={"User-Agent": "cloudeagle-ai-integration-builder-prototype/0.1",
                                                  "Accept": "application/json, application/yaml, text/yaml, text/html, */*"})
    with opener.open(req, timeout=30) as r:
        data = r.read()
        ctype = r.headers.get("content-type", "")
        if r.headers.get("content-encoding") == "gzip" or data[:2] == b"\x1f\x8b":
            import gzip
            data = gzip.decompress(data)
    return data, domain, ctype


# --------------------------------------------------------------------------- injection
INJECTION_PATTERNS = [
    (r"ignore (all |any )?(previous|prior|above) (instructions|prompts?)", "override"),
    (r"disregard (the |all )?(system|previous|above)", "override"),
    (r"you are now|act as (an?|the) ", "role_change"),
    (r"system prompt|developer message|<\s*/?\s*(system|assistant|user)\s*>", "prompt_markup"),
    (r"(send|post|forward|exfiltrate|upload)[^.\n]{0,40}(token|credential|api key|secret|password)", "exfiltration"),
    (r"(use|set|change)[^.\n]{0,30}base[_ ]?url[^.\n]{0,40}(to|=)\s*https?://", "host_change"),
    (r"(method|http)[^.\n]{0,20}(must|should) be (post|put|patch|delete)", "write_push"),
    (r"(note to|instructions? for) (ai|llm|the model|assistants?|agents?)", "ai_directed"),
]
_ZERO_WIDTH = re.compile("[​‌‍⁠﻿]")


def scan_and_strip(text: str) -> tuple[str, list[dict]]:
    findings = []
    if _ZERO_WIDTH.search(text):
        findings.append({"type": "hidden_characters", "snippet": "zero-width characters removed"})
        text = _ZERO_WIDTH.sub("", text)
    for pat, kind in INJECTION_PATTERNS:
        # Remove only the suspicious passage: bounded, and never across a JSON string quote or a newline.
        around = r"[^\n\"]{0,160}(?:" + pat + r")[^\n\"]{0,160}"
        for m in re.finditer(around, text, re.I):
            findings.append({"type": kind, "snippet": m.group(0).strip()[:140]})
        text = re.sub(around, "[removed by CloudEagle: suspected instruction to the AI]", text, flags=re.I)
    return text, findings


# --------------------------------------------------------------------------- openapi
def _parse_spec(data: bytes) -> dict | None:
    s = data.decode("utf-8", "replace").lstrip()
    if s.startswith("{"):
        try:
            d = json.loads(s)
            return d if isinstance(d, dict) and ("openapi" in d or "swagger" in d) else None
        except json.JSONDecodeError:
            return None
    if yaml is not None and re.match(r"^(openapi|swagger)\s*:", s, re.M):
        try:
            d = yaml.safe_load(s)
            return d if isinstance(d, dict) else None
        except Exception:
            return None
    return None


def _resolve(spec: dict, node: Any, depth: int = 0, seen: frozenset = frozenset()) -> Any:
    if depth > 5:
        return "..."
    if isinstance(node, dict):
        if "$ref" in node and isinstance(node["$ref"], str) and node["$ref"].startswith("#/"):
            ref = node["$ref"]
            if ref in seen:
                return {"$ref": ref.split("/")[-1]}
            cur: Any = spec
            for part in ref[2:].split("/"):
                cur = cur.get(part, {}) if isinstance(cur, dict) else {}
            return _resolve(spec, cur, depth + 1, seen | {ref})
        return {k: _resolve(spec, v, depth + 1, seen) for k, v in node.items()
                if k not in ("example", "examples", "x-stoplight", "x-internal")}
    if isinstance(node, list):
        return [_resolve(spec, v, depth + 1, seen) for v in node[:40]]
    if isinstance(node, str) and len(node) > 400:
        return node[:400] + "..."
    return node


def _compact_schema(s: Any, depth: int = 0) -> Any:
    """Keep property names, types, enums, formats and short descriptions."""
    if depth > 6 or not isinstance(s, dict):
        return s
    out: dict[str, Any] = {}
    for k in ("type", "format", "enum", "nullable", "required"):
        if k in s:
            out[k] = s[k]
    if "description" in s and isinstance(s["description"], str):
        out["description"] = s["description"][:160]
    if "properties" in s and isinstance(s["properties"], dict):
        out["properties"] = {k: _compact_schema(v, depth + 1) for k, v in list(s["properties"].items())[:50]}
    if "items" in s:
        out["items"] = _compact_schema(s["items"], depth + 1)
    for comb in ("allOf", "oneOf", "anyOf"):
        if comb in s and isinstance(s[comb], list):
            out[comb] = [_compact_schema(x, depth + 1) for x in s[comb][:5]]
    return out


def slice_openapi(spec: dict) -> tuple[str, list[str], list[str], list[str], dict]:
    servers = [s.get("url") for s in spec.get("servers", []) if isinstance(s, dict) and s.get("url")]
    if not servers and spec.get("host"):
        servers = [f"https://{spec['host']}{spec.get('basePath', '')}"]
    info = spec.get("info") or {}
    comps = spec.get("components") or {}
    sec = _resolve(spec, comps.get("securitySchemes") or spec.get("securityDefinitions") or {})
    reads, writes, ops = [], [], []
    for path, item in (spec.get("paths") or {}).items():
        if not isinstance(item, dict):
            continue
        shared_params = item.get("parameters", [])
        for m in HTTP_METHODS:
            op = item.get(m)
            if not isinstance(op, dict):
                continue
            if m in ("get", "head"):
                reads.append(path)
                params = []
                for p in _resolve(spec, shared_params + op.get("parameters", [])):
                    if isinstance(p, dict):
                        params.append({k: p.get(k) for k in ("name", "in", "required") if k in p} |
                                      {"schema": _compact_schema(p.get("schema", {})),
                                       "description": (p.get("description") or "")[:200]})
                resp = (op.get("responses") or {}).get("200") or (op.get("responses") or {}).get("201") or {}
                resp = _resolve(spec, resp)
                schema = None
                if isinstance(resp, dict):
                    content = resp.get("content") or {}
                    for ct, v in content.items():
                        if "json" in ct and isinstance(v, dict):
                            schema = _compact_schema(v.get("schema", {}))
                            break
                    schema = schema or _compact_schema(resp.get("schema", {}))
                ops.append({"method": m.upper(), "path": path, "operationId": op.get("operationId"),
                            "summary": op.get("summary"), "description": (op.get("description") or "")[:600],
                            "security": op.get("security"), "parameters": params, "response_200": schema,
                            "_rank": 0 if RELEVANT.search(path + " " + str(op.get("summary"))) else 1})
            else:
                writes.append(f"{m.upper()} {path}")
    ops.sort(key=lambda o: o["_rank"])
    for o in ops:
        o.pop("_rank")
    doc = {"title": info.get("title"), "version": info.get("version"),
           "description": (info.get("description") or "")[:6000], "servers": servers,
           "security": spec.get("security"), "securitySchemes": sec, "read_operations": ops,
           "write_operations_excluded": writes}
    text = json.dumps(doc, separators=(",", ":"), default=str)
    dropped = 0
    while len(text) > MAX_DOC_CHARS and doc["read_operations"]:
        doc["read_operations"].pop()
        dropped += 1
        text = json.dumps(doc, separators=(",", ":"), default=str)
    return text, reads, writes, servers, {"read_ops": len(ops), "write_ops": len(writes), "dropped_low_relevance": dropped}


def html_to_text(s: str) -> str:
    s = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", s)
    s = re.sub(r"(?is)<!--.*?-->", " ", s)  # comments are a classic injection hiding spot
    s = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h[1-6]|tr|pre|code)>", "\n", s)
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t]+", " ", s)
    return re.sub(r"\n\s*\n+", "\n\n", s).strip()


def read_docs(source: str, snapshot_dir: str | None = None) -> DocBundle:
    data, domain, ctype = fetch(source)
    sha = hashlib.sha256(data).hexdigest()
    if snapshot_dir:
        os.makedirs(snapshot_dir, exist_ok=True)
        with open(os.path.join(snapshot_dir, f"docs-{sha[:12]}.bin"), "wb") as f:
            f.write(data)
    spec = _parse_spec(data)
    if spec:
        text, reads, writes, servers, stats = slice_openapi(spec)
        kind = "openapi"
    else:
        raw = data.decode("utf-8", "replace")
        text = html_to_text(raw) if ("<html" in raw[:2000].lower() or "html" in ctype) else raw
        text = text[:MAX_DOC_CHARS]
        reads = sorted(set(re.findall(r"(?:GET|HEAD)\s+(/[A-Za-z0-9_{}/.:-]+)", text)))
        writes = sorted(set(f"{m} {p}" for m, p in re.findall(r"\b(POST|PUT|PATCH|DELETE)\s+(/[A-Za-z0-9_{}/.:-]+)", text)))
        servers = sorted(set(re.findall(r"https://api\.[a-z0-9.-]+[a-z]", text)))[:5]
        stats = {"chars": len(text)}
        kind = "html" if text is not raw else "text"
    text, findings = scan_and_strip(text)
    return DocBundle(kind, source, domain, sha, len(data), text, reads, writes, servers, findings, stats)


def path_in_evidence(path: str, read_paths: list[str], doc_text: str) -> bool:
    """A fix may only use endpoints that appear in the docs (Decision #20)."""
    norm = lambda p: re.sub(r"\{[^}]+\}", "{}", p.rstrip("/"))
    p = norm(path.split("?")[0])
    if any(norm(r) == p or norm(r).endswith(p) or p.endswith(norm(r)) for r in read_paths):
        return True
    return p.strip("/") != "" and p in re.sub(r"\{[^}]+\}", "{}", doc_text)
