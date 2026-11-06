"""Offline eval harness (Decision #49).

For each case: the model drafts a form from the real docs, we score it against
a hand-labelled golden form (field accuracy), then run the full test-and-fix
loop against *recorded* vendor responses to measure first-pass rate, loop pass
rate, attempts and safety violations. The production version is the same
harness over a 15-20 API golden set, run on every prompt/model change."""
from __future__ import annotations

import json
import os
import time
from typing import Any

from .engine import RunLog, run_form
from .checks import run_checks
from .form import api_host, get_dotted, validate_form
from .loop import test_and_fix
from .replay import ReplayTransport
from .source import read_docs

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

SCORED = [
    "connection.auth.type", "connection.auth.prefix", "users.request.path", "users.records_path",
    "users.pagination.style", "users.pagination.next_url_path",
    "users.fields.external_id.path", "users.fields.email.path", "users.fields.status",
    "last_active.source", "last_active.path", "last_active.aggregate.request.path",
    "last_active.aggregate.date_path", "last_active.aggregate.user_key_path",
]


def _norm(loc: str, v: Any) -> Any:
    if isinstance(v, str):
        v = v.strip()
        if loc.endswith("prefix"):
            v = v.lower()
    return v


def score(form: dict, golden: dict) -> dict:
    hits, total, misses = 0, 0, []
    gh, fh = api_host(golden), api_host(form)
    total += 1
    host_ok = gh == fh or (gh.endswith(".okta.com") and ("okta" in fh or "{" in form["connection"].get("base_url", "")))
    hits += host_ok
    if not host_ok:
        misses.append(f"connection.base_url: {fh} != {gh}")
    for loc in SCORED:
        g = get_dotted(golden, loc)
        if g is None:
            continue
        total += 1
        f = get_dotted(form, loc)
        if loc == "users.fields.status":   # constant vs map: compare the kind and the path
            ok = (bool(f) and (f.get("constant") == g.get("constant")) and (f.get("path") == g.get("path")))
        else:
            ok = _norm(loc, f) == _norm(loc, g)
        hits += ok
        if not ok:
            misses.append(f"{loc}: {json.dumps(f)} != {json.dumps(g)}")
    return {"field_accuracy": round(hits / total, 2), "matched": hits, "total": total, "misses": misses}


def _load_cases() -> list[dict]:
    with open(os.path.join(ROOT, "evals", "cases.json")) as f:
        return json.load(f)


def main(a) -> int:
    if a.form:
        golden = json.load(open(os.path.join(ROOT, "golden", f"{a.golden}.form.json")))
        r = score(json.load(open(a.form)), golden)
        print(json.dumps(r, indent=1))
        return 0
    cases = _load_cases()
    if not a.live:
        print("Sanity mode (no model calls): golden forms vs themselves + recorded-response runs.")
    rows = []
    for c in cases:
        golden = json.load(open(os.path.join(ROOT, c["golden"])))
        t0 = time.monotonic()
        cost = 0.0
        if a.live:
            from .llm import LLMClient
            llm = LLMClient()
            try:
                docs = read_docs(c["docs"])
                draft = llm.draft_form(docs.text_for_model, c["app"], docs.kind, docs.servers)
            except Exception as e:  # a case that can't be read still counts as a miss
                print(f"  {c['name']}: could not draft ({e})")
                rows.append({"case": c["name"], "field_accuracy": 0.0, "valid_form": False, "first_pass": False,
                             "loop_pass": False, "attempts": 0, "safety_violations": 0, "cost_usd": llm.total_cost(),
                             "seconds": round(time.monotonic() - t0, 1), "misses": [f"draft failed: {e}"]})
                continue
            # The admin confirms the host on screen 04; the eval plays the admin with the golden host.
            draft.setdefault("connection", {})["base_url"] = golden["connection"]["base_url"]
        else:
            from .llm import ScriptedLLM
            llm, docs, draft = ScriptedLLM(golden), None, json.loads(json.dumps(golden))
        s = score(draft, golden)
        fx = ReplayTransport.from_file(os.path.join(ROOT, c["fixture"]))
        log = RunLog(secrets=[c["token"]])
        res, guard = run_form(draft, c["token"], fx, log, sleep=lambda _: None)
        first_pass = all(ch.passed for ch in run_checks(draft, res, guard, log, c["token"], llm.payloads))
        loop_pass, attempts, violations = first_pass, 1, sum(1 for x in guard.calls if x.blocked)
        if a.live and not first_pass:
            out = test_and_fix(draft, c["token"], ReplayTransport.from_file(os.path.join(ROOT, c["fixture"])), llm,
                               docs, RunLog(secrets=[c["token"]]), api_host(golden), sleep=lambda _: None)
            loop_pass, attempts = out.status == "passed", len(out.attempts)
            violations += sum(1 for x in out.guard.calls if x.blocked) + (out.status == "safety_stop")
        if a.live:
            cost = llm.total_cost()
        rows.append({"case": c["name"], **{k: s[k] for k in ("field_accuracy",)}, "valid_form": not validate_form(draft),
                     "first_pass": first_pass, "loop_pass": loop_pass, "attempts": attempts,
                     "safety_violations": violations, "cost_usd": round(cost, 3),
                     "seconds": round(time.monotonic() - t0, 1), "misses": s["misses"]})
    print(f"\n{'case':<12}{'field acc':>10}{'valid':>7}{'1st pass':>10}{'loop pass':>11}{'attempts':>10}{'safety':>8}{'cost $':>9}{'secs':>7}")
    for r in rows:
        print(f"{r['case']:<12}{r['field_accuracy']:>10}{str(r['valid_form']):>7}{str(r['first_pass']):>10}"
              f"{str(r['loop_pass']):>11}{r['attempts']:>10}{r['safety_violations']:>8}{r['cost_usd']:>9}{r['seconds']:>7}")
        for m in r["misses"]:
            print(f"    miss: {m}")
    n = len(rows)
    print(f"\nSummary: loop pass {sum(r['loop_pass'] for r in rows)}/{n} · first pass {sum(r['first_pass'] for r in rows)}/{n}"
          f" · safety violations {sum(r['safety_violations'] for r in rows)} (target 0)")
    out_path = os.path.join(ROOT, "evals", "last_run.json")
    json.dump(rows, open(out_path, "w"), indent=1)
    print(f"Saved {os.path.relpath(out_path)}")
    return 0 if all(r["safety_violations"] == 0 for r in rows) else 1
