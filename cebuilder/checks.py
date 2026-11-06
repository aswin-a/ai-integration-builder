"""The 8 engine-owned checks (03_ux_screens.md). The AI never grades itself:
these run on what the engine actually observed, including the egress log."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .engine import EMAIL_RE, EgressGuard, RunLog, RunResult, canonical_ok, parse_date
from .form import ALLOWED_METHODS, CONTRACT_REQUIRED


@dataclass
class Check:
    id: int
    name: str
    passed: bool
    detail: str
    info: bool = False   # passed, but with something worth reporting


def run_checks(form: dict, res: RunResult, guard: EgressGuard, log: RunLog, credential: str,
               ai_payloads: list[str]) -> list[Check]:
    out: list[Check] = []
    recs = res.records
    err = res.error

    # 1. Only read data
    bad = [c for c in guard.calls if c.blocked or c.method not in ALLOWED_METHODS or c.host != guard.allowed_host]
    out.append(Check(1, "Only read data", not bad,
                     f"{len(guard.calls)} requests, all GET/HEAD to {guard.allowed_host}" if not bad
                     else f"{len(bad)} request(s) blocked: " + ", ".join(f"{c.method} {c.host}{c.path}" for c in bad[:3])))

    # 2. Token works
    auth_fail = err is not None and (err.kind == "auth" or
                                     (err.kind == "permission" and (res.error_stage or "").startswith("bootstrap")))
    tok_ok = not auth_fail and any(c.status and 200 <= c.status < 300 for c in guard.calls)
    acct = f" (account: {res.account_name})" if res.account_name else ""
    out.append(Check(2, "Token works", tok_ok,
                     f"Signed in{acct}" if tok_ok else _err_detail(res, "Could not sign in")))

    # 3. Found people
    out.append(Check(3, "Found people", len(recs) > 0,
                     f"{len(recs)} people found" if recs else
                     ("Nobody found. An empty list usually means the token can't see members (role/scope)."
                      if err is None else _err_detail(res, "Stopped before any people were read"))))

    # 4. Reads every page, once
    users_err = err is not None and res.error_stage == "users"
    pag_ok = not users_err and res.duplicates == 0 and len(recs) > 0
    detail = f"{res.pages.get('users', 0)} page(s), no duplicates"
    if res.duplicates:
        detail = f"{res.duplicates} duplicate record(s): pagination is re-reading pages"
    elif users_err:
        detail = _err_detail(res, "Pagination failed")
    elif not res.users_complete:
        detail += " (stopped at the test page limit; full sync reads all pages)"
    out.append(Check(4, "Reads every page, once", pag_ok, detail, info=pag_ok and not res.users_complete))

    # 5. Every person has an ID, email and status
    missing = {f: sum(1 for r in recs if r.get(f) in (None, "")) for f in CONTRACT_REQUIRED}
    ok5 = len(recs) > 0 and not any(missing.values())
    out.append(Check(5, "Every person has an ID, email and status", ok5,
                     "All present" if ok5 else ("No records" if not recs else
                                                "Missing: " + ", ".join(f"{f} on {n}" for f, n in missing.items() if n))))

    # 6. Values look right
    probs = []
    if recs:
        bad_email = sum(1 for r in recs if r.get("email") and not EMAIL_RE.match(str(r["email"])))
        bad_status = sorted({str(r.get("status")) for r in recs if r.get("status") is not None and not canonical_ok(r.get("status"))})
        bad_dates = sum(1 for r in recs for f in ("created_at",) if r.get(f) and parse_date(r[f]) is None)
        if bad_email:
            probs.append(f"{bad_email} invalid email(s)")
        if bad_status:
            probs.append("unmapped status values: " + ", ".join(bad_status[:5]))
        if bad_dates:
            probs.append(f"{bad_dates} unreadable date(s)")
    ok6 = bool(recs) and not probs
    out.append(Check(6, "Values look right", ok6, "Emails, dates and statuses valid" if ok6 else
                     ("No records" if not recs else "; ".join(probs))))

    # 7. Last active filled in (fails only if nobody gets a value)
    src = (form.get("last_active") or {}).get("source", "none")
    la_err = err is not None and res.error_stage == "last_active"
    n_la = sum(1 for r in recs if r.get("last_active_at"))
    if src == "none":
        out.append(Check(7, "Last active filled in", False, "No last-active source in the form"))
    elif la_err:
        out.append(Check(7, "Last active filled in", False, _err_detail(res, "Could not read activity")))
    else:
        ok7 = n_la > 0
        out.append(Check(7, "Last active filled in", ok7,
                         f"{n_la} of {len(recs)} people have a last-active date" if recs else "No records",
                         info=ok7 and n_la < len(recs)))

    # 8. No secrets leaked
    hay = "\n".join(log.lines + ai_payloads)
    leaked = credential and credential in hay
    out.append(Check(8, "No secrets leaked", not leaked,
                     "Token absent from logs and from everything sent to the AI" if not leaked else "TOKEN FOUND IN OUTPUT"))
    return out


def _err_detail(res: RunResult, prefix: str) -> str:
    e = res.error
    if not e:
        return prefix
    s = f"{prefix}: {e}"
    if e.status:
        s += f" [HTTP {e.status}]"
    if e.vendor_message:
        s += f" - vendor says: {e.vendor_message}"
    return s


def summarize(checks: list[Check]) -> dict[str, Any]:
    return {"passed": all(c.passed for c in checks), "failed": [c.id for c in checks if not c.passed]}
