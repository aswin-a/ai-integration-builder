"""Terminal walkthrough of the 6-step, 2-gate flow (screens 02-09)."""
from __future__ import annotations

import argparse
import csv
import getpass
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

from . import __version__
from .checks import run_checks
from .engine import EgressGuard, RunLog, UrllibTransport, run_form
from .form import (CONTRACT_FIELDS, CONTRACT_REQUIRED, all_requests, api_host, confidence_for, get_dotted,
                   set_dotted, validate_form)
from .loop import test_and_fix
from .source import read_docs

# ------------------------------------------------------------------ tiny UI kit
_TTY = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None
def _c(code: str, s: str) -> str: return f"\033[{code}m{s}\033[0m" if _TTY else s
bold = lambda s: _c("1", s); dim = lambda s: _c("2", s); green = lambda s: _c("32", s)
red = lambda s: _c("31", s); yellow = lambda s: _c("33", s); purple = lambda s: _c("35", s); cyan = lambda s: _c("36", s)
OK, FAIL, INFO = green("✓"), red("✗"), cyan("ℹ")

AUTO_YES = False


def step(n: int | None, title: str) -> None:
    label = f"Step {n} of 6 · {title}" if n else title
    print("\n" + bold(purple("━" * 72)) + "\n" + bold(label) + "\n" + bold(purple("━" * 72)))


def ask(prompt: str, default: str = "") -> str:
    if AUTO_YES:
        print(f"{prompt} {dim('[' + default + ']')} {dim('(auto)')}")
        return default
    v = input(f"{prompt} {dim('[' + default + ']') if default else ''} ").strip()
    return v or default


def yes(prompt: str, default: bool = True) -> bool:
    v = ask(prompt + (" [Y/n]" if default else " [y/N]"), "y" if default else "n").lower()
    return v.startswith("y")


def table(rows: list[list[str]], headers: list[str]) -> None:
    w = [max(len(str(x)) for x in col) for col in zip(headers, *rows)] if rows else [len(h) for h in headers]
    w = [min(x, 46) for x in w]
    fmt = lambda r: "  ".join(str(x)[:46].ljust(w[i]) for i, x in enumerate(r))
    print(dim(fmt(headers)))
    for r in rows:
        print(fmt(r))


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-") or "app"


def describe_request(where: str, form: dict) -> str:
    if where.startswith("bootstrap"):
        return "Who the token belongs to (account check)"
    if where == "users":
        return "List of people in the account"
    return "Last active: " + ((form.get("last_active") or {}).get("label") or "activity")


# ------------------------------------------------------------------ build
def cmd_build(a: argparse.Namespace) -> int:
    global AUTO_YES
    AUTO_YES = a.yes
    print(bold(f"\nCloudEagle · AI Integration Builder (prototype v{__version__})"))
    print(dim("Read-only connector from API docs. The AI fills a form; CloudEagle's engine runs it. No code is generated."))

    # ---------------- Step 1: Source
    step(1, "Source")
    app = a.app or ask("App name:", "Calendly")
    docs_src = a.docs or ask("Docs URL, OpenAPI spec URL or local OpenAPI file (OpenAPI is best):",
                             "https://developer.calendly.com/openapi/calendly-api.yaml")
    out_dir = os.path.abspath(a.out or os.path.join("connectors", slug(app)))
    os.makedirs(out_dir, exist_ok=True)
    log_path = os.path.join(out_dir, "run.log")
    open(log_path, "w").close()
    log = RunLog(log_path)
    print(dim("What you'll get: people, status, role, last active · read-only. Your token never goes to the AI."))

    # ---------------- AI reading docs (screen 03)
    step(None, "AI is reading the docs")
    t0 = time.monotonic()
    try:
        docs = read_docs(docs_src, snapshot_dir=os.path.join(out_dir, "snapshot"))
    except Exception as e:
        print(f"{FAIL} Couldn't read the docs: {e}\n  Next: check the link, or upload an OpenAPI file.")
        return 2
    print(f"{OK} Fetched {docs.raw_bytes:,} bytes" + (f" from {docs.domain} only" if docs.domain else " from local file")
          + dim(f"  · snapshot sha256 {docs.sha256[:12]}…"))
    if docs.kind == "openapi":
        print(f"{OK} OpenAPI spec found · {docs.stats['read_ops']} read endpoints kept, {docs.stats['write_ops']} write endpoints excluded")
    else:
        print(f"{INFO} No OpenAPI spec: reading prose docs ({len(docs.text_for_model):,} chars). Confidence will be lower.")
    llm = _make_llm(a)
    model_hits = []
    print(f"{dim('…')} Scanning the docs for hidden instructions to the AI", flush=True)
    try:
        model_hits = llm.scan_docs(docs.text_for_model)
    except Exception as e:
        print(f"{INFO} Model-based injection scan skipped ({e}); pattern scan still applied.")
    if model_hits:
        for s in model_hits:
            docs.text_for_model = docs.text_for_model.replace(s, "[removed by CloudEagle: suspected instruction to the AI]")
        docs.injection_findings += [{"type": "model_flagged", "snippet": s[:140]} for s in model_hits]
    if docs.injection_findings:
        print(f"{yellow('!')} Prompt-injection scan: {len(docs.injection_findings)} suspicious passage(s) removed before the AI saw them")
        for f in docs.injection_findings[:3]:
            print(dim(f"    [{f['type']}] {f['snippet']}"))
    else:
        print(f"{OK} Prompt-injection scan: nothing suspicious (docs still treated as untrusted)")
    print(f"{dim('…')} Filling the form ({docs.stats.get('dropped_low_relevance', 0)} low-relevance endpoints trimmed to fit)", flush=True)
    try:
        form = llm.draft_form(docs.text_for_model, app, docs.kind, docs.servers)
    except Exception as e:
        print(f"{FAIL} The AI couldn't fill the form: {e}")
        return 2
    form.setdefault("form_version", "1")
    form.setdefault("app", {"name": app})
    errs = validate_form(form)
    if errs:
        print(f"{yellow('!')} The draft broke {len(errs)} engine rule(s); the test-and-fix loop will see them:")
        for e in errs[:5]:
            print(dim("    - " + e))
    users_ok = bool(get_dotted(form, "users.request.path"))
    if not users_ok:
        print(f"{FAIL} Can't build: these docs don't describe a way to list people.\n  Next: upload a CSV, or request a native connector.")
        return 3
    print(f"{OK} API host found: {api_host(form) or '?'} (confirm next)  · {dim(f'{time.monotonic()-t0:.0f}s')}")

    # ---------------- Step 2: Review AI draft
    step(2, "Review AI draft & answer questions")
    print(bold("Needs your input"))
    host = api_host(form)
    if not yes(f"  ① The AI found {app}'s API at {cyan(form['connection'].get('base_url', ''))}. Is this {app}'s API host?"):
        base = ask("    Enter the correct API base URL (https://…):", "")
        if urlparse(base).scheme != "https":
            print(f"{FAIL} An https API URL is required.")
            return 2
        form["connection"]["base_url"] = base.rstrip("/")
        host = api_host(form)
    print(dim(f"    Host locked: every request must go to {host}."))
    for i, q in enumerate(form.get("questions") or [], start=2):
        print(f"  {'①②③④⑤'[min(i-1, 4)]} {q['text']}")
        opts = q.get("options") or []
        for j, o in enumerate(opts, start=1):
            rec = " (recommended)" if q.get("recommended") == j - 1 else ""
            print(f"      {j}. {o.get('label')}{dim(rec)}")
        default = str((q.get("recommended") or 0) + 1)
        choice = ask("    Your answer:", default)
        try:
            o = opts[int(choice) - 1]
            for loc, val in (o.get("set") or {}).items():
                set_dotted(form, loc, val)
            q["answer"] = o.get("label")
        except (ValueError, IndexError):
            print(dim("    Kept the recommended option."))
    print(bold("\nWhat CloudEagle will read"))
    for where, r in all_requests(form):
        print(f"  • {describe_request(where, form)}  {dim(r.get('method', '') + ' ' + r.get('path', ''))}")
    ex = form.get("excluded_writes") or docs.write_ops
    print(f"  {dim(f'Write actions are excluded ({len(ex)} found in the docs, e.g. ' + ', '.join(ex[:3]) + ')') if ex else dim('Write actions are excluded')}")
    print(bold("\nWhat CloudEagle will store"))
    fields = form["users"]["fields"]
    rows = []
    for f in CONTRACT_FIELDS:
        spec = fields.get(f)
        if spec:
            src = f"always '{spec['constant']}'" if spec.get("constant") else spec.get("path", "")
            rows.append([f, "required" if f in CONTRACT_REQUIRED else "optional", src])
    la = form.get("last_active") or {}
    rows.append(["last_active_at", "required", la.get("label") or la.get("source")])
    table(rows, ["Field", "Need", "Comes from"])
    if la.get("source") == "aggregate":
        print(dim("  Last active here is a proxy. It never triggers a licence reclaim on its own."))
    if a.details or (not AUTO_YES and yes("\nShow technical details?", False)):
        _technical_details(form)

    # ---------------- Step 3: Connect (Gate 1)
    step(3, "Connect  ·  Gate 1")
    label = form["connection"]["auth"].get("credential_label") or "API token"
    print(f"{app} connects with a {bold(label)} ({form['connection']['auth']['type']}).")
    print(dim("Create it with the least access the app allows (read-only if offered). It is used only by the engine, never sent to the AI."))
    token = os.environ.get(a.token_env) or (getpass.getpass(f"Paste the {label}: ") if not AUTO_YES else "")
    if not token:
        print(f"{FAIL} No token. Set {a.token_env} or paste it when asked.")
        return 2
    transport = _make_transport(a)
    probe_log = RunLog(secrets=[token])
    probe_form = json.loads(json.dumps(form))
    probe_form["last_active"] = {"source": "none"}
    pres, pguard = run_form(probe_form, token, transport, probe_log, budget=3, max_user_pages=1, sleep=time.sleep)
    for line in probe_log.lines:
        log.lines.append(line)
    if pres.error and pres.error.kind in ("auth", "permission"):
        print(f"{FAIL} Connection test failed: {pres.error} {dim(pres.error.vendor_message)}")
        print("  Next: create a new token (admin read access) and run again.")
        return 4
    more = "+" if pres.pages.get("users") == 1 and not pres.error and len(pres.records) and pguard.used >= 2 else ""
    print(f"{OK} Connection works" + (f" · token belongs to {bold(pres.account_name)}" if pres.account_name else ""))
    n_vis = len(pres.records)
    print(f"{OK if n_vis else FAIL} Members visible on the first page: {bold(str(n_vis))}{more}"
          + ("" if n_vis else red("  (0 = the token can't see your members)")))
    print(dim("If this token can also make changes, CloudEagle still only reads: writes are blocked at the network layer."))

    # ---------------- Step 4: Test & fix
    step(4, "Test & fix")
    print(dim(f"Read-only test on your real account · up to 3 attempts · {a.budget} requests · results quarantined"))

    def on_event(kind, x):
        if kind == "attempt_start":
            print(f"\n  Attempt {x}: running…", flush=True)
        elif kind == "attempt_done":
            status = green("passed") if x.passed else red("failed")
            print(f"  Attempt {x.n} {status} · {x.requests_used} requests" + (dim(f" · {x.error}") if x.error else ""))
            if not x.passed:
                for c in x.checks:
                    if not c.passed:
                        print(dim(f"    ✗ {c.id}. {c.name}: {c.detail}"))
        elif kind == "fixing":
            print(purple(f"  AI is fixing the draft (it sees response shapes only, no values)…"), flush=True)

    outcome = test_and_fix(form, token, transport, llm, docs, log, host, budget=a.budget, on_event=on_event)
    form = outcome.form
    for att in outcome.attempts:
        if att.fix_applied:
            print(bold(f"\n  What the AI changed after attempt {att.n}:"))
            for c in att.fix_applied:
                tag = yellow("changes what a field means: confirm at review") if c.meaning else green("no change to your data")
                print(f"    • {c.location}: {dim(json.dumps(c.before))} → {json.dumps(c.after)}\n      {c.reason}  [{tag}]")
        if att.note:
            print(dim(f"  Note after attempt {att.n}: {att.note}"))
    print(bold("\n  Checks"))
    for c in outcome.checks:
        mark = INFO if (c.passed and c.info) else (OK if c.passed else FAIL)
        print(f"   {mark} {c.id}. {c.name}  {dim(c.detail)}")
    report = _report(app, docs, form, outcome, llm)
    with open(os.path.join(out_dir, "report.json"), "w") as f:
        json.dump(report, f, indent=1, default=str)
    _draft_path = os.path.join(out_dir, "form.draft.json")
    with open(_draft_path, "w") as f:
        json.dump(form, f, indent=1)
    print(dim(f"\n  {outcome.guard.used} requests · {outcome.seconds}s · AI cost ${llm.total_cost():.3f} · report: {_rel(out_dir)}/report.json"))
    if outcome.status != "passed":
        color = red if outcome.status == "safety_stop" else yellow
        print("\n" + color(bold({"admin_fix": "You need to fix something", "ai_couldnt_fix": "The AI couldn't fix it",
                                 "safety_stop": "Safety stop"}[outcome.status])) + f": {outcome.message}")
        if outcome.question:
            print(f"  Question for you: {outcome.question}")
        print(f"  Next: {outcome.next_step}")
        return 5
    print("\n" + green(bold(outcome.message)))

    # ---------------- Step 5: Approve (Gate 2)
    step(5, "Approve  ·  Gate 2")
    recs = outcome.result.records
    print(bold(f"Sample records ({min(5, len(recs))} of {len(recs)})"))
    table([[r.get("email"), r.get("name") or "", r.get("role") or "", r.get("status"), (r.get("last_active_at") or "—")[:10]]
           for r in recs[:5]], ["Email", "Name", "Role", "Status", "Last active"])
    csv_path = os.path.join(out_dir, "sample.csv")
    _write_csv(csv_path, recs)
    n_la = sum(1 for r in recs if r.get("last_active_at"))
    complete = sum(1 for r in recs if all(r.get(f) not in (None, "") for f in CONTRACT_REQUIRED))
    print(f"\nPeople {bold(str(len(recs)))} · Complete records {bold(f'{complete}/{len(recs)}')} · Last active found {bold(f'{n_la}/{len(recs)}')}"
          + dim(f"   (all records: {_rel(csv_path)})"))
    print(bold("\nNeeds your confirmation"))
    meaning = [c for c in outcome.changes if c.meaning]
    for c in meaning:
        if not yes(f"  ☐ The AI changed {c.location} ({c.reason}). Is that right?"):
            print("  Sent back to Review AI draft. Nothing went live.")
            return 6
    if not yes("  ☐ The records look right. I approve this connector (read-only)"):
        print("  Not approved. Nothing went live.")
        return 6
    approved_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    # ---------------- Step 6: Go-live settings
    step(6, "Go-live settings")
    schedule = ask("Sync how often? (daily/weekly)", "daily")
    at = ask("At what time (UTC)?", "02:00")
    owner = ask("Owner (email):", os.environ.get("CE_OWNER", "it-admin@yourco.example"))
    first = ask("First sync: (1) right after go-live  (2) next scheduled time", "1")
    print(dim("Shadow mode is always on: data is labelled 'Custom (AI-built)' and kept out of automations until\n"
              "3 clean syncs and the owner marks it trusted. Backup owner and second approver: coming in V2."))
    manifest = {"app": app, "version": "1.0.0", "status": "live", "mode": "shadow", "clean_syncs": 0, "trusted": False,
                "schedule": {"every": schedule, "at_utc": at}, "owner": owner, "approved_at": approved_at,
                "approved_meaning_changes": [c.location for c in meaning], "api_host": host,
                "docs": {"source": docs_src, "sha256": docs.sha256}, "credential": {"env": a.token_env,
                "note": "prototype reads the token from an env var; production uses a vault"},
                "auto_pause": {"people_drop_pct": 20}, "history": []}
    with open(os.path.join(out_dir, "form.json"), "w") as f:
        json.dump(form, f, indent=1)
    with open(os.path.join(out_dir, "manifest.json"), "w") as f:
        json.dump(manifest, f, indent=1)
    print(f"\n{OK} {bold('Live in shadow mode')} · {_rel(out_dir)}/form.json (approved v1.0.0)")
    if first == "1":
        os.environ.setdefault(a.token_env, token)
        return cmd_sync(argparse.Namespace(dir=out_dir, token_env=a.token_env, dev_replay=a.dev_replay))
    print(dim(f"Next sync: {schedule} at {at} UTC. Run now with: python3 -m cebuilder sync {os.path.relpath(out_dir)}"))
    return 0


# ------------------------------------------------------------------ sync (no AI)
def cmd_sync(a: argparse.Namespace) -> int:
    d = a.dir
    form = json.load(open(os.path.join(d, "form.json")))
    man = json.load(open(os.path.join(d, "manifest.json")))
    token = os.environ.get(a.token_env or man["credential"]["env"])
    if not token:
        print(f"{FAIL} Set {man['credential']['env']} to the token.")
        return 2
    if man.get("status") == "paused":
        print(f"{yellow('!')} Syncing is paused ({man.get('pause_reason')}). Resume with: python3 -m cebuilder resume {d}")
        return 7
    log = RunLog(os.path.join(d, "sync.log"))
    step(None, f"Sync · {man['app']} · no AI involved")
    if form["connection"].get("base_url") and api_host(form) != man["api_host"]:
        print(f"{FAIL} The form's host differs from the approved host. Refusing to run.")
        return 8
    res, guard = run_form(form, token, _make_transport(a), log, budget=2000, test_mode=False)
    checks = run_checks(form, res, guard, log, token, [])
    ok = all(c.passed or c.id == 7 for c in checks) and res.error is None
    prev = next((h["people"] for h in reversed(man["history"]) if h.get("ok")), None)
    entry = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "people": len(res.records),
             "requests": guard.used, "ok": ok, "writes": 0,
             "last_active_found": sum(1 for r in res.records if r.get("last_active_at"))}
    if ok and prev and len(res.records) < prev * (1 - man["auto_pause"]["people_drop_pct"] / 100):
        man["status"], man["pause_reason"] = "paused", f"people dropped {prev} → {len(res.records)}"
        entry["ok"], entry["paused"] = False, True
        print(f"{yellow('!')} Auto-paused: people dropped {prev} → {len(res.records)} (> {man['auto_pause']['people_drop_pct']}%). "
              "Last good data kept. See what changed, then resume.")
    elif ok:
        _write_csv(os.path.join(d, "records.csv"), res.records)
        if man["mode"] == "shadow":
            man["clean_syncs"] += 1
        print(f"{OK} {len(res.records)} people synced · {guard.used} requests · changes made in {man['app']}: {bold('0')}")
        if man["mode"] == "shadow":
            ready = man["clean_syncs"] >= 3
            print(f"{INFO} Shadow {min(man['clean_syncs'],3)} of 3" + (" · ready: mark as trusted with `python3 -m cebuilder trust " + d + "`" if ready else ""))
    else:
        bad = [c for c in checks if not c.passed]
        print(f"{FAIL} Sync failed: {res.error or '; '.join(f'{c.name}: {c.detail}' for c in bad)}. Last good data kept.")
    man["history"].append(entry)
    json.dump(man, open(os.path.join(d, "manifest.json"), "w"), indent=1)
    return 0 if entry["ok"] else 9


def cmd_trust(a: argparse.Namespace) -> int:
    p = os.path.join(a.dir, "manifest.json")
    man = json.load(open(p))
    if man["clean_syncs"] < 3:
        print(f"{FAIL} Needs 3 clean syncs first (has {man['clean_syncs']}).")
        return 1
    man.update(mode="trusted", trusted=True, trusted_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    json.dump(man, open(p, "w"), indent=1)
    print(f"{OK} Marked trusted. Data can now feed automations (proxy last-active still never reclaims on its own).")
    return 0


def cmd_resume(a: argparse.Namespace) -> int:
    p = os.path.join(a.dir, "manifest.json")
    man = json.load(open(p))
    man["status"] = "live"
    man.pop("pause_reason", None)
    json.dump(man, open(p, "w"), indent=1)
    print(f"{OK} Resumed.")
    return 0


def cmd_export(a: argparse.Namespace) -> int:
    from .export import export_code
    form = json.load(open(os.path.join(a.dir, "form.json")))
    out = a.output or os.path.join(a.dir, f"{slug(form['app']['name'])}_connector.py")
    with open(out, "w") as f:
        f.write(export_code(form))
    print(f"{OK} Wrote {out} (rendered from the approved form by a fixed template; no AI).")
    return 0


def cmd_ping(a: argparse.Namespace) -> int:
    from .llm import LLMClient, MODELS
    llm = LLMClient()
    for role, model in MODELS.items():
        try:
            llm.ping(model)
            print(f"{OK} {role:<9} {model}")
        except Exception as e:
            print(f"{FAIL} {role:<9} {model}: {e}")
    return 0


def cmd_eval(a: argparse.Namespace) -> int:
    from .evals import main as eval_main
    return eval_main(a)


# ------------------------------------------------------------------ helpers
def _rel(p: str) -> str:
    r = os.path.relpath(p)
    return p if r.startswith("..") else r


def _technical_details(form: dict) -> None:
    c = form["connection"]
    print(bold("\n  Technical details"))
    print(f"    Connection: {c['base_url']} · auth {c['auth']['type']} "
          f"{dim(repr(c['auth'].get('header_name', 'Authorization')) + ' ' + repr(c['auth'].get('prefix', '')))}"
          f" · {c.get('requests_per_minute', '?')} req/min · errors at {c.get('error_message_path', '?')}")
    print(f"    Pagination: {form['users']['pagination']}")
    rows = []
    for loc in ["connection.base_url", "connection.auth", "users.request", "users.pagination"] + \
               [f"users.fields.{f}" for f in form["users"]["fields"]] + ["last_active.path", "last_active.aggregate"]:
        ev = (form.get("evidence") or {}).get(loc)
        if ev or loc.startswith("users.fields"):
            rows.append(["    " + loc, confidence_for(form, loc), (ev or {}).get("type", "—"), ((ev or {}).get("ref") or "")[:60]])
    table(rows, ["    Location", "Confidence", "Evidence", "Ref (evidence)"])


def _report(app, docs, form, outcome, llm) -> dict:
    return {"app": app, "outcome": outcome.status, "message": outcome.message, "next_step": outcome.next_step,
            "docs": {"source": docs.source, "kind": docs.kind, "sha256": docs.sha256,
                     "injection_findings": docs.injection_findings},
            "attempts": [{"n": x.n, "passed": x.passed, "error": x.error, "requests": x.requests_used, "note": x.note,
                          "checks": [vars(c) for c in x.checks],
                          "fix_applied": [vars(c) for c in x.fix_applied]} for x in outcome.attempts],
            "requests": [vars(c) for c in outcome.guard.calls],
            "requests_used": outcome.guard.used, "budget": outcome.guard.budget, "seconds": outcome.seconds,
            "ai": {"cost_usd": llm.total_cost(), "calls": [vars(c) for c in llm.calls]},
            "people_found": len(outcome.result.records) if outcome.result else 0,
            "writes_made": 0 if not any(c.blocked for c in outcome.guard.calls) else "blocked attempts present"}


def _write_csv(path: str, recs: list[dict]) -> None:
    cols = list(CONTRACT_FIELDS) + ["last_active_at", "last_active_source", "last_active_confidence"]
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(recs)


def _make_llm(a):
    if getattr(a, "dev_scripted_llm", None):
        from .llm import ScriptedLLM
        spec = json.load(open(a.dev_scripted_llm))
        print(dim(f"[DEV] scripted AI from {a.dev_scripted_llm}"))
        return ScriptedLLM(spec["draft"], [(t, o) for t, o in spec.get("fixes", [])], spec.get("scan"))
    from .llm import LLMClient
    return LLMClient()


def _make_transport(a):
    if getattr(a, "dev_replay", None):
        from .replay import ReplayTransport
        print(dim(f"[DEV] recorded responses from {a.dev_replay} (tests/CI only)"))
        return ReplayTransport.from_file(a.dev_replay)
    return UrllibTransport()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python3 -m cebuilder", description="CloudEagle AI Integration Builder (prototype)")
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="Build a connector from API docs (interactive)")
    b.add_argument("--app"); b.add_argument("--docs"); b.add_argument("--out")
    b.add_argument("--token-env", default="CE_TOKEN", help="env var holding the app token (else prompted)")
    b.add_argument("--budget", type=int, default=25, help="request budget for the test-and-fix loop")
    b.add_argument("--details", action="store_true", help="always show technical details")
    b.add_argument("--yes", action="store_true", help="accept defaults (for scripted demos)")
    b.add_argument("--dev-replay", help=argparse.SUPPRESS)
    b.add_argument("--dev-scripted-llm", help=argparse.SUPPRESS)
    for name, fn, h in [("sync", cmd_sync, "Run an approved connector (deterministic, no AI)"),
                        ("trust", cmd_trust, "Mark a shadow connector as trusted"),
                        ("resume", cmd_resume, "Resume an auto-paused connector"),
                        ("export", cmd_export, "Render the approved form as a standalone Python connector")]:
        s = sub.add_parser(name, help=h)
        s.add_argument("dir")
        if name == "sync":
            s.add_argument("--token-env", default=None)
            s.add_argument("--dev-replay", help=argparse.SUPPRESS)
        if name == "export":
            s.add_argument("-o", "--output")
        s.set_defaults(fn=fn)
    sub.add_parser("ping", help="Check the API key, network and model names (a few cents)").set_defaults(fn=cmd_ping)
    e = sub.add_parser("eval", help="Score AI drafts against golden forms")
    e.add_argument("--live", action="store_true", help="draft each eval case with the real model (costs a few cents)")
    e.add_argument("--form", help="score one form file"); e.add_argument("--golden", help="golden name, e.g. calendly")
    e.set_defaults(fn=cmd_eval)
    b.set_defaults(fn=cmd_build)
    a = p.parse_args(argv)
    try:
        return a.fn(a)
    except KeyboardInterrupt:
        import traceback
        tb = traceback.extract_tb(sys.exc_info()[2])
        where = next((f"{os.path.basename(f.filename)}:{f.lineno} in {f.name}" for f in reversed(tb)
                      if "cebuilder" in f.filename), "?")
        print(f"\nStopped at {where}. Nothing went live.")
        return 130
