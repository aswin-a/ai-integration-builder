"""The test-and-fix loop (Decision #20, concept C').

A deterministic orchestrator owns the loop, the attempt limit and the request
budget. The AI only proposes a revised form from redacted observations. Every
proposal is re-validated, host-locked, evidence-checked and diffed by the
engine; changes that alter what data means are flagged for the human."""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

from .checks import Check, run_checks
from .engine import EgressGuard, RunLog, RunResult, run_form
from .form import all_requests, api_host, get_path, validate_form
from .redact import collect_status_values, shape
from .source import DocBundle, path_in_evidence

PAGE_SIZE_KEYS = re.compile(r"^(count|limit|per_page|page_size|pagesize|max_results|size)$", re.I)


@dataclass
class Change:
    location: str
    before: Any
    after: Any
    reason: str
    meaning: bool       # changes what a field means -> admin must confirm at Approve


@dataclass
class Attempt:
    n: int
    passed: bool
    checks: list[Check]
    error: str | None
    requests_used: int
    fix_applied: list[Change] = field(default_factory=list)   # changes made AFTER this attempt
    note: str = ""


@dataclass
class BuildOutcome:
    status: str               # passed | admin_fix | ai_couldnt_fix | safety_stop
    message: str
    next_step: str
    form: dict
    result: RunResult | None
    checks: list[Check]
    attempts: list[Attempt]
    changes: list[Change]
    guard: EgressGuard
    seconds: float
    question: str | None = None


def _flatten(obj: Any, prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.update(_flatten(v, f"{prefix}.{k}" if prefix else k))
    else:
        out[prefix] = obj
    return out


def diff_forms(old: dict, new: dict, reasons: dict[str, str]) -> list[Change]:
    a = {k: v for k, v in _flatten(old).items() if not k.startswith(("evidence", "questions"))}
    b = {k: v for k, v in _flatten(new).items() if not k.startswith(("evidence", "questions"))}
    out = []
    for loc in sorted(set(a) | set(b)):
        if json.dumps(a.get(loc), sort_keys=True) == json.dumps(b.get(loc), sort_keys=True):
            continue
        reason = next((r for k, r in reasons.items() if loc == k or loc.startswith(k + ".") or k.startswith(loc)), "")
        out.append(Change(loc, a.get(loc), b.get(loc), reason or "(no reason given)", _is_meaning_change(loc)))
    return out


def _is_meaning_change(loc: str) -> bool:
    if loc.startswith("users.fields.") or loc == "users.request.path":
        return True
    if loc.startswith("last_active.") and ".pagination" not in loc and not _is_page_size(loc):
        return True
    if loc.startswith("users.request.query.") and not _is_page_size(loc):
        return True   # a filter could silently drop people
    return False


def _is_page_size(loc: str) -> bool:
    return ".query." in loc and bool(PAGE_SIZE_KEYS.match(loc.rsplit(".", 1)[-1]))


_SCRUB = [(re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+"), "<email>"),
          (re.compile(r"https?://\S+"), "<url>"),
          (re.compile(r"\b[0-9a-fA-F-]{16,}\b"), "<id>")]


def _scrub(s: str) -> str:
    for rx, rep in _SCRUB:
        s = rx.sub(rep, s)
    return s


def build_observation(form: dict, res: RunResult, checks: list[Check], guard: EgressGuard) -> dict:
    obs: dict[str, Any] = {
        "failed_checks": [{"id": c.id, "name": c.name, "detail": _scrub(c.detail)} for c in checks if not c.passed],
        "request_log": [{"method": c.method, "path": re.sub(r"/[A-Za-z0-9_-]{16,}", "/<id>", c.path),
                         "status": c.status} for c in guard.calls[-12:]],
        "response_shapes": {k: shape(v) for k, v in res.raw_samples.items()},
        "people_found": len(res.records),
    }
    if res.error:
        obs["error"] = {"kind": res.error.kind, "stage": res.error_stage, "http_status": res.error.status,
                        "message": _scrub(str(res.error)), "vendor_message": _scrub(res.error.vendor_message or "")}
    users_body = res.raw_samples.get("users")
    rp = (form.get("users") or {}).get("records_path", "")
    raw = get_path(users_body, rp) if users_body is not None else None
    spath = ((form.get("users") or {}).get("fields", {}).get("status") or {}).get("path")
    if isinstance(raw, list) and spath:
        obs["observed_status_values"] = collect_status_values(raw, spath)
    return obs


def classify_failure(res: RunResult, checks: list[Check], guard: EgressGuard) -> tuple[str | None, str, str]:
    """Returns (outcome or None if the AI should try, message, next step)."""
    e = res.error
    if any(c.blocked for c in guard.calls) or (e and e.kind == "safety_stop"):
        return "safety_stop", f"Safety stop: {e}", "Build stopped and the fix discarded. Back to Review AI draft; security is alerted."
    if e and e.kind == "auth":
        return "admin_fix", f"The token was rejected{': ' + e.vendor_message if e.vendor_message else ''}", "Back to Connect: paste a new token."
    if e and e.kind == "permission" and getattr(e, "required_scopes", None):
        sc = ", ".join(e.required_scopes)
        return "admin_fix", f"The token is missing a scope needed for {e.where}: {sc}.", \
            f"Back to Connect: create a new read-only token that also has {sc}, then run again."
    if e and e.kind == "permission":
        return "admin_fix", (f"The token isn't allowed to read {e.where}{': ' + e.vendor_message if e.vendor_message else ''}. "
                             "This is usually the token's role/scope, or a feature not on your plan."), \
            "Back to Connect for a token with admin read access, or answer the plan question again."
    if e and e.kind == "vendor_unavailable":
        return "admin_fix", f"The app's API is unavailable or rate-limiting ({e})", "Try the test again later."
    if e and e.kind == "budget":
        return "ai_couldnt_fix", "The test used its whole request budget", "Answer one question, or exit honestly (CSV upload / request a native connector)."
    if e is None and not res.records:
        return "admin_fix", "Nobody found: the API answered, but returned no people.", \
            "The token probably can't see members (e.g. Okta needs an admin role). Back to Connect."
    return None, "", ""


def _new_endpoints_ok(old: dict, new: dict, docs: DocBundle) -> list[str]:
    old_paths = {r.get("path") for _, r in all_requests(old)}
    bad = []
    for where, r in all_requests(new):
        p = r.get("path")
        if p not in old_paths and not path_in_evidence(p, docs.read_paths, docs.text_for_model):
            bad.append(f"{where}: {p}")
    return bad


def test_and_fix(form: dict, credential: str, transport: Any, llm: Any, docs: DocBundle, log: RunLog,
                 confirmed_host: str, budget: int = 25, max_attempts: int = 3, sleep=time.sleep,
                 on_event=lambda *_: None) -> BuildOutcome:
    t0 = time.monotonic()
    guard = EgressGuard(transport, confirmed_host, budget, log)
    attempts: list[Attempt] = []
    all_changes: list[Change] = []
    res: RunResult | None = None
    checks: list[Check] = []

    def done(status, msg, nxt, question=None):
        return BuildOutcome(status, msg, nxt, form, res, checks, attempts, all_changes, guard,
                            round(time.monotonic() - t0, 1), question)

    for n in range(1, max_attempts + 1):
        if api_host(form) != confirmed_host:
            return done("safety_stop", "The form points to a different host than the one you confirmed.",
                        "Build stopped. Back to Review AI draft.")
        before = guard.used
        on_event("attempt_start", n)
        res, guard = run_form(form, credential, transport, log, guard=guard, sleep=sleep)
        checks = run_checks(form, res, guard, log, credential, llm.payloads)
        passed = all(c.passed for c in checks)
        att = Attempt(n, passed, checks, str(res.error) if res.error else None, guard.used - before)
        attempts.append(att)
        on_event("attempt_done", att)
        if passed:
            return done("passed", f"Test passed on attempt {n}", "Review the sample records and approve.")
        outcome, msg, nxt = classify_failure(res, checks, guard)
        if outcome:
            return done(outcome, msg, nxt)
        if n == max_attempts:
            return done("ai_couldnt_fix", f"The AI couldn't make the test pass in {max_attempts} attempts.",
                        "Answer one question for a fresh test, or exit honestly (CSV upload / request a native connector).")
        if guard.remaining < 3:
            return done("ai_couldnt_fix", "Not enough request budget left for another attempt.",
                        "Answer one question for a fresh test, or exit honestly.")

        obs = build_observation(form, res, checks, guard)
        on_event("fixing", n)
        tool, out = llm.fix_form(docs.text_for_model, form, obs, n, final=(n == max_attempts - 1))
        if tool == "give_up":
            att.note = f"AI stopped: {out.get('reason', '')}"
            return done("ai_couldnt_fix", f"The AI couldn't fix it: {out.get('reason', '')}",
                        "Answer the question below for a fresh test, or exit honestly.", out.get("question_for_admin"))
        new_form = out.get("form") or {}
        if api_host(new_form) != confirmed_host:
            log.event("fix_rejected", reason="host_change", proposed=api_host(new_form))
            return done("safety_stop", f"A proposed fix pointed to a different host ({api_host(new_form)}).",
                        "Fix discarded and build stopped. Back to Review AI draft; security is alerted.")
        errs = validate_form(new_form)
        bad_eps = _new_endpoints_ok(form, new_form, docs)
        if errs or bad_eps:
            att.note = "Fix rejected by the engine: " + "; ".join((errs + [f"endpoint not in docs: {b}" for b in bad_eps])[:3])
            log.event("fix_rejected", errors=errs[:5], endpoints=bad_eps)
            continue  # next attempt re-tests the unchanged form; the AI sees the same failure
        reasons = {c.get("location", ""): c.get("reason", "") for c in out.get("changes", []) if isinstance(c, dict)}
        new_form["questions"] = form.get("questions", [])
        new_form["evidence"] = {**form.get("evidence", {}), **(new_form.get("evidence") or {})}
        changes = diff_forms(form, new_form, reasons)
        for c in changes:
            new_form["evidence"][c.location] = {"type": "seen_in_test", "ref": f"fixed after attempt {n}"}
        att.fix_applied = changes
        all_changes.extend(changes)
        log.event("fix_applied", attempt=n, changes=[{"location": c.location, "meaning": c.meaning} for c in changes])
        form = new_form
    return done("ai_couldnt_fix", "Out of attempts.", "Exit honestly.")
