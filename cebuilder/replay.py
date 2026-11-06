"""Recorded-response transport for tests and CI only (Decision #47).

Not a demo server: the product always tests against the customer's real
tenant (Decision #25). Fixtures are JSON lists of rules; first match wins."""
from __future__ import annotations

import json
from urllib.parse import parse_qsl, urlparse

from .engine import Response


class ReplayTransport:
    def __init__(self, rules: list[dict], expect_header: tuple[str, str] | None = None):
        self.rules, self.expect_header = rules, expect_header
        self.sent: list[tuple[str, str, dict]] = []

    @classmethod
    def from_file(cls, path: str, **kw) -> "ReplayTransport":
        with open(path, encoding="utf-8") as f:
            return cls(json.load(f), **kw)

    def send(self, method: str, url: str, headers: dict[str, str], timeout: float = 20.0) -> Response:
        self.sent.append((method, url, dict(headers)))
        if self.expect_header:
            k, v = self.expect_header
            if headers.get(k) != v:
                return Response(401, {"content-type": "application/json"},
                                json.dumps({"title": "Unauthenticated", "message": "The access token is invalid",
                                            "errorSummary": "Invalid token provided"}).encode())
        u = urlparse(url)
        q = dict(parse_qsl(u.query))
        for r in self.rules:
            m = r["match"]
            if m.get("method", "GET") != method or m["path"] != u.path:
                continue
            if any(q.get(k) != str(v) for k, v in (m.get("query_has") or {}).items()):
                continue
            if any(k in q for k in (m.get("query_lacks") or [])):
                continue
            if any(k not in q for k in (m.get("query_keys") or [])):
                continue
            body = r.get("body")
            raw = json.dumps(body).encode() if body is not None else b""
            return Response(r.get("status", 200), {"content-type": "application/json", **(r.get("headers") or {})}, raw)
        return Response(404, {"content-type": "application/json"},
                        json.dumps({"title": "Resource Not Found", "message": f"No route for {u.path}"}).encode())
