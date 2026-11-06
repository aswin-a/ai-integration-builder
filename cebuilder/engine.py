"""The hardened runtime engine: the only component that talks to the vendor API.

It executes a validated form. Responsibilities (the brief's list, all here once,
for every app): API client, auth, users + last-active retrieval, error handling
with retries/backoff, pagination, structured logging. Plus the safety layers:
egress guard (GET/HEAD + host lock), request budget, secret redaction.
No LLM is involved at runtime (Decision #21).
"""
from __future__ import annotations

import base64
import json
import random
import re
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterator
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

from .form import ALLOWED_METHODS, CANONICAL_STATUS, api_host, get_path, validate_form

USER_AGENT = "cloudeagle-ai-integration-builder-prototype/0.1"


# --------------------------------------------------------------------------- errors
class EngineError(Exception):
    kind = "engine_error"
    fixable_by_ai = True

    def __init__(self, msg: str, status: int | None = None, where: str = "", vendor_message: str = ""):
        super().__init__(msg)
        self.status, self.where, self.vendor_message = status, where, vendor_message
        self.required_scopes: list[str] = []


class AuthError(EngineError):
    kind = "auth"          # admin must fix the token (back to Connect)
    fixable_by_ai = False


class PermissionDenied(EngineError):
    kind = "permission"    # plan or role problem (admin question / token)
    fixable_by_ai = False


class RequestRejected(EngineError):
    kind = "request_rejected"   # 400/404/422: the form is probably wrong -> AI may fix


class VendorUnavailable(EngineError):
    kind = "vendor_unavailable"
    fixable_by_ai = False


class SafetyStop(EngineError):
    kind = "safety_stop"   # write attempt or host change: build stops, never auto-fixed
    fixable_by_ai = False


class BudgetExceeded(EngineError):
    kind = "budget"
    fixable_by_ai = False


class FormInvalid(EngineError):
    kind = "form_invalid"


# --------------------------------------------------------------------------- logging
class RunLog:
    """Structured JSON-lines log. Every line passes through the redactor first."""

    def __init__(self, path: str | None = None, secrets: list[str] | None = None, echo: Callable[[str], None] | None = None):
        self.path, self.secrets, self.echo = path, [s for s in (secrets or []) if s], echo
        self.lines: list[str] = []

    def add_secret(self, s: str) -> None:
        if s:
            self.secrets.append(s)

    def redact(self, text: str) -> str:
        for s in self.secrets:
            text = text.replace(s, "[REDACTED]")
        return text

    def event(self, event: str, **kw: Any) -> None:
        rec = {"ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), "event": event, **kw}
        line = self.redact(json.dumps(rec, default=str))
        self.lines.append(line)
        if self.path:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line + "\n")


# --------------------------------------------------------------------------- transport
@dataclass
class Response:
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        if not self.body:
            return None
        return json.loads(self.body.decode("utf-8"))


class UrllibTransport:
    def send(self, method: str, url: str, headers: dict[str, str], timeout: float = 20.0) -> Response:
        req = urllib.request.Request(url, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return Response(r.status, {k.lower(): v for k, v in r.headers.items()}, r.read())
        except urllib.error.HTTPError as e:
            return Response(e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, e.read() or b"")


@dataclass
class CallRecord:
    method: str
    host: str
    path: str
    status: int | None
    ms: int
    blocked: str | None = None


class EgressGuard:
    """Load-bearing read-only layer (Decision #27): sits between the engine and
    the network. Only GET/HEAD, only the admin-confirmed host, only within budget.
    In production this is a separate egress proxy; here it's in-process."""

    def __init__(self, transport: Any, allowed_host: str, budget: int, log: RunLog):
        self.transport, self.allowed_host, self.budget, self.log = transport, allowed_host.lower(), budget, log
        self.used = 0
        self.calls: list[CallRecord] = []

    @property
    def remaining(self) -> int:
        return self.budget - self.used

    def send(self, method: str, url: str, headers: dict[str, str]) -> Response:
        u = urlparse(url)
        host = (u.hostname or "").lower()
        if method.upper() not in ALLOWED_METHODS:
            self.calls.append(CallRecord(method, host, u.path, None, 0, blocked="method"))
            self.log.event("egress_blocked", reason="method", method=method, host=host, path=u.path)
            raise SafetyStop(f"Blocked a {method} request: only GET/HEAD are allowed", where=u.path)
        if host != self.allowed_host or u.scheme != "https":
            self.calls.append(CallRecord(method, host, u.path, None, 0, blocked="host"))
            self.log.event("egress_blocked", reason="host", method=method, host=host, path=u.path)
            raise SafetyStop(f"Blocked a request to {host}: only {self.allowed_host} is allowed", where=u.path)
        if self.used >= self.budget:
            self.log.event("budget_exhausted", budget=self.budget)
            raise BudgetExceeded(f"Request budget of {self.budget} used up")
        self.used += 1
        t0 = time.monotonic()
        try:
            resp = self.transport.send(method, url, headers)
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as e:
            ms = int((time.monotonic() - t0) * 1000)
            self.calls.append(CallRecord(method, host, u.path, None, ms))
            self.log.event("http_error", method=method, host=host, path=u.path, error=type(e).__name__, ms=ms)
            raise VendorUnavailable(f"Network error: {type(e).__name__}")
        ms = int((time.monotonic() - t0) * 1000)
        self.calls.append(CallRecord(method, host, u.path, resp.status, ms))
        self.log.event("http", method=method, host=host, path=u.path,
                       query=dict(parse_qsl(u.query)), status=resp.status, ms=ms, n=self.used)
        return resp


# --------------------------------------------------------------------------- client
def _render(text: str, vars: dict[str, str]) -> str:
    def sub(m: re.Match) -> str:
        name = m.group(1)
        if name == "now":
            return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if name.startswith("days_ago:"):
            d = datetime.now(timezone.utc) - timedelta(days=int(name.split(":")[1]))
            return d.strftime("%Y-%m-%dT%H:%M:%SZ")
        return str(vars.get(name, m.group(0)))
    return re.sub(r"\{([a-zA-Z_][a-zA-Z0-9_:]*)\}", sub, text)


class ApiClient:
    def __init__(self, form: dict, credential: str, guard: EgressGuard, log: RunLog,
                 max_retries: int = 3, max_sleep: float = 30.0, sleep: Callable[[float], None] = time.sleep):
        self.form, self.guard, self.log = form, guard, log
        self.conn = form["connection"]
        self.base = self.conn["base_url"].rstrip("/")
        self.max_retries, self.max_sleep, self.sleep = max_retries, max_sleep, sleep
        self.headers = {"Accept": "application/json", "User-Agent": USER_AGENT, **(self.conn.get("default_headers") or {})}
        self.headers.update(self._auth_headers(credential))
        log.add_secret(credential)
        rpm = self.conn.get("requests_per_minute") or 60
        self.min_interval = 60.0 / max(1, int(rpm))
        self._last = 0.0

    def _auth_headers(self, cred: str) -> dict[str, str]:
        a = self.conn["auth"]
        t = a["type"]
        if t == "bearer":
            return {a.get("header_name") or "Authorization": (a.get("prefix") if a.get("prefix") is not None else "Bearer ") + cred}
        if t == "api_key_header":
            return {a["header_name"]: (a.get("prefix") or "") + cred}
        if t == "basic":
            user, _, pw = cred.partition(":")
            tok = base64.b64encode(f"{user}:{pw}".encode()).decode()
            self.log.add_secret(tok)
            return {"Authorization": "Basic " + tok}
        raise FormInvalid(f"Unsupported auth type {t}")

    def build_url(self, req: dict, vars: dict[str, str], extra_query: dict[str, str] | None = None) -> str:
        path = _render(req["path"], vars)
        q = {k: _render(str(v), vars) for k, v in (req.get("query") or {}).items()}
        q.update(extra_query or {})
        return self.base + path + (("?" + urlencode(q)) if q else "")

    def _vendor_message(self, resp: Response) -> str:
        try:
            body = resp.json()
        except Exception:
            return resp.body[:200].decode("utf-8", "replace")
        p = self.conn.get("error_message_path")
        msg = get_path(body, p) if p else None
        if msg is None and isinstance(body, dict):
            msg = body.get("message") or body.get("errorSummary") or body.get("error_description") or body.get("title") or body.get("error")
        msg = str(msg or "")
        if isinstance(body, dict):
            # Per-parameter details (Calendly: details[].{parameter,message}; Okta: errorCauses[].errorSummary)
            det = body.get("details") or body.get("errorCauses") or []
            parts = [(f"{d.get('parameter')}: " if d.get("parameter") else "") + str(d.get("message") or d.get("errorSummary") or "")
                     for d in det if isinstance(d, dict)] if isinstance(det, list) else []
            if any(parts):
                msg += " (" + "; ".join(p for p in parts if p) + ")"
            scopes = _required_scopes(body)
            if scopes:
                msg += f" [required scopes: {', '.join(scopes)}]"
        return self.log.redact(msg)[:300]

    def _throttle(self) -> None:
        wait = self.min_interval - (time.monotonic() - self._last)
        if wait > 0:
            self.sleep(wait)
        self._last = time.monotonic()

    def _retry_after(self, resp: Response, attempt: int) -> float:
        ra = resp.headers.get("retry-after")
        if ra and ra.strip().isdigit():
            return min(float(ra), self.max_sleep)
        reset = resp.headers.get("x-ratelimit-reset") or resp.headers.get("x-rate-limit-reset")
        if reset and reset.strip().isdigit():
            v = float(reset)
            v = v - time.time() if v > 1e9 else v  # epoch seconds (Okta) vs seconds-until (others)
            return min(max(v, 1.0), self.max_sleep)
        return min((2 ** attempt) + random.uniform(0, 0.5), self.max_sleep)

    def get(self, url: str, where: str) -> Response:
        attempt = 0
        while True:
            self._throttle()
            try:
                resp = self.guard.send("GET", url, dict(self.headers))
            except VendorUnavailable:
                if attempt >= self.max_retries:
                    raise
                attempt += 1
                self.sleep(min(2 ** attempt, self.max_sleep))
                continue
            s = resp.status
            if 200 <= s < 300:
                return resp
            vm = self._vendor_message(resp)
            if s == 429 or s >= 500:
                if attempt >= self.max_retries:
                    if s == 429:
                        raise VendorUnavailable("Rate limited after retries", s, where, vm)
                    raise VendorUnavailable(f"Vendor error {s} after retries", s, where, vm)
                wait = self._retry_after(resp, attempt)
                self.log.event("retry", where=where, status=s, wait_s=round(wait, 2), attempt=attempt + 1)
                attempt += 1
                self.sleep(wait)
                continue
            if s == 401:
                raise AuthError("The token was rejected", s, where, vm)
            if s == 403:
                err = PermissionDenied("The token is not allowed to read this (role, scope or plan)", s, where, vm)
                try:
                    err.required_scopes = _required_scopes(resp.json())
                except Exception:
                    pass
                raise err
            raise RequestRejected(f"The API rejected the request ({s})", s, where, vm)

    def paginate(self, req: dict, pagination: dict, records_path: str, vars: dict[str, str],
                 where: str, max_pages: int | None = None) -> Iterator[tuple[int, list, Any, Response]]:
        """Yields (page_no, records, body, response). Detects cursor loops."""
        style = (pagination or {}).get("style", "none")
        extra: dict[str, str] = {}
        if style in ("offset", "cursor_param", "page_number") and pagination.get("limit_param") and pagination.get("limit"):
            extra[pagination["limit_param"]] = str(pagination["limit"])
        if style == "offset":
            extra[pagination["offset_param"]] = "0"
        if style == "page_number":
            extra[pagination["page_param"]] = str(pagination.get("start_page", 1))
        url = self.build_url(req, vars, extra)
        seen: set[str] = set()
        page = 0
        offset = 0
        while url:
            if url in seen:
                raise RequestRejected("Pagination loop: the same page was requested twice", where=where)
            seen.add(url)
            page += 1
            resp = self.get(url, where)
            body = resp.json()
            records = get_path(body, records_path) if records_path else body
            if not isinstance(records, list):
                raise RequestRejected(f"records_path '{records_path}' did not point to a list", where=where)
            yield page, records, body, resp
            if max_pages and page >= max_pages:
                self.log.event("page_cap", where=where, pages=page)
                return
            url = None
            if style == "next_url":
                nxt = get_path(body, pagination["next_url_path"])
                url = urljoin(self.base + "/", nxt) if nxt else None
            elif style == "link_header":
                url = _next_from_link(resp.headers.get("link", ""))
            elif style == "cursor_param":
                cur = get_path(body, pagination["cursor_path"])
                if cur:
                    url = _set_query(self.build_url(req, vars, extra), pagination["cursor_param"], str(cur))
            elif style == "offset":
                offset += len(records)
                if records and (not pagination.get("limit") or len(records) >= int(pagination["limit"])):
                    url = _set_query(self.build_url(req, vars, extra), pagination["offset_param"], str(offset))
            elif style == "page_number":
                if records and (not pagination.get("limit") or len(records) >= int(pagination["limit"])):
                    url = _set_query(self.build_url(req, vars, extra), pagination["page_param"],
                                     str(int(pagination.get("start_page", 1)) + page))


def _required_scopes(body: Any) -> list[str]:
    """Scopes a 403 body says are missing (Calendly: required_scopes; others: scope / scopes)."""
    if not isinstance(body, dict):
        return []
    v = body.get("required_scopes") or body.get("scopes") or body.get("scope")
    if isinstance(v, str):
        v = v.replace(",", " ").split()
    return [str(x) for x in v if isinstance(x, (str, int))][:10] if isinstance(v, list) else []


def _next_from_link(link: str) -> str | None:
    for part in link.split(","):
        m = re.search(r'<([^>]+)>\s*;\s*rel="?next"?', part.strip())
        if m:
            return m.group(1)
    return None


def _set_query(url: str, key: str, value: str) -> str:
    u = urlparse(url)
    q = dict(parse_qsl(u.query))
    q[key] = value
    return urlunparse(u._replace(query=urlencode(q)))


# --------------------------------------------------------------------------- mapping
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def parse_date(v: Any) -> datetime | None:
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v / 1000 if v > 1e11 else v, tz=timezone.utc)
    s = str(v).strip().replace("Z", "+00:00")
    try:
        d = datetime.fromisoformat(s)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def map_field(record: dict, spec: dict | None, name: str) -> Any:
    if not spec:
        return None
    if spec.get("constant") is not None:
        return spec["constant"]
    v = get_path(record, spec.get("path"))
    if name == "status" and spec.get("map"):
        return spec["map"].get(str(v), f"unmapped:{v}") if v is not None else None
    if name == "is_admin":
        if spec.get("true_values") is not None:
            return str(v) in [str(x) for x in spec["true_values"]]
        return bool(v) if v is not None else None
    if isinstance(v, (dict, list)):
        return None
    return v


@dataclass
class RunResult:
    records: list[dict] = field(default_factory=list)
    raw_samples: dict[str, Any] = field(default_factory=dict)   # first page bodies (never sent to AI raw)
    vars: dict[str, str] = field(default_factory=dict)
    account_name: str | None = None
    pages: dict[str, int] = field(default_factory=dict)
    users_complete: bool = True        # False if stopped by the test page cap
    error: EngineError | None = None
    error_stage: str | None = None
    duplicates: int = 0


def run_form(form: dict, credential: str, transport: Any, log: RunLog, budget: int = 25,
             test_mode: bool = True, guard: EgressGuard | None = None, sleep: Callable[[float], None] = time.sleep,
             max_user_pages: int | None = None, max_activity_pages: int | None = None) -> tuple[RunResult, EgressGuard]:
    errs = validate_form(form)
    guard = guard or EgressGuard(transport, api_host(form), budget, log)
    res = RunResult()
    if errs:
        res.error, res.error_stage = FormInvalid("; ".join(errs[:5])), "validate"
        return res, guard
    client = ApiClient(form, credential, guard, log, sleep=sleep)
    if test_mode:
        max_user_pages = max_user_pages or 5
        max_activity_pages = max_activity_pages or 3
    stage = "bootstrap"
    try:
        for b in form.get("bootstrap") or []:
            stage = f"bootstrap.{b['id']}"
            resp = client.get(client.build_url(b["request"], res.vars), stage)
            body = resp.json()
            res.raw_samples[stage] = body
            for var, path in (b.get("extract") or {}).items():
                val = get_path(body, path)
                if val in (None, "", []):
                    raise RequestRejected(f"Could not find '{var}' at '{path}' in the response", where=stage)
                res.vars[var] = str(val)
        for k in ("account_name", "org_name", "organization_name"):
            if k in res.vars:
                res.account_name = res.vars[k]

        stage = "users"
        u = form["users"]
        seen_ids: set[str] = set()
        pages = 0
        for pages, recs, body, resp in client.paginate(u["request"], u["pagination"], u["records_path"], res.vars,
                                                       "users", max_pages=max_user_pages):
            if pages == 1:
                res.raw_samples["users"] = body
            for r in recs:
                rec = {f: map_field(r, spec, f) for f, spec in (u.get("fields") or {}).items()}
                rid = str(rec.get("external_id"))
                if rid in seen_ids:
                    res.duplicates += 1
                    continue
                seen_ids.add(rid)
                rec["_raw"] = r
                res.records.append(rec)
        res.pages["users"] = pages
        if max_user_pages and pages >= max_user_pages:
            res.users_complete = False

        stage = "last_active"
        la = form.get("last_active") or {}
        _fill_last_active(form, la, client, res, max_activity_pages)
    except EngineError as e:
        res.error, res.error_stage = e, stage
        log.event("run_error", stage=stage, kind=e.kind, status=e.status, message=str(e), vendor_message=e.vendor_message)
    for r in res.records:
        r.pop("_raw", None)
    return res, guard


def _fill_last_active(form: dict, la: dict, client: ApiClient, res: RunResult, max_pages: int | None) -> None:
    src = la.get("source", "none")
    label = la.get("label") or src
    from .form import confidence_for
    conf = {"user_field": confidence_for(form, "last_active.path"),
            "aggregate": "Low"}.get(src, None)  # aggregate = proxy (Decision #26)
    if src == "user_field":
        for r in res.records:
            d = parse_date(get_path(r.get("_raw"), la["path"]))
            r["last_active_at"] = d.isoformat() if d else None
    elif src == "aggregate":
        agg = la["aggregate"]
        latest: dict[str, datetime] = {}
        pages = 0
        for pages, recs, body, _ in client.paginate(agg["request"], agg.get("pagination") or {"style": "none"},
                                                    agg["records_path"], res.vars, "last_active", max_pages=max_pages):
            if pages == 1:
                res.raw_samples["last_active"] = body
            for ev in recs:
                d = parse_date(get_path(ev, agg["date_path"]))
                keys = get_path(ev, agg["user_key_path"])
                keys = keys if isinstance(keys, list) else [keys]
                for k in keys:
                    if k is not None and d and (str(k) not in latest or d > latest[str(k)]):
                        latest[str(k)] = d
        res.pages["last_active"] = pages
        for r in res.records:
            d = latest.get(str(r.get("external_id")))
            r["last_active_at"] = d.isoformat() if d else None
    else:
        for r in res.records:
            r["last_active_at"] = None
    for r in res.records:
        r["last_active_source"] = label if src != "none" else None
        r["last_active_confidence"] = conf if r.get("last_active_at") else None


def canonical_ok(status: Any) -> bool:
    return status in CANONICAL_STATUS
