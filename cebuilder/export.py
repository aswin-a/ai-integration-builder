"""Render an approved form as one readable, standalone Python file (Decision #48).

This answers the brief's "generate the code" literally, without letting the
LLM write code: a fixed template, filled with the approved form's values.
The output is for transparency, portability and code review; CloudEagle
itself runs the form on the engine."""
from __future__ import annotations

import json
from datetime import datetime, timezone

TEMPLATE = '''"""{app} connector: read-only users + last active.

GENERATED FROM AN APPROVED CLOUDEAGLE CONNECTOR FORM by a fixed template
(no AI-written code). Generated {ts}. Standard library only.
Usage:  {env}=<token> python3 {fname}
"""
import json, logging, os, random, re, sys, time, urllib.error, urllib.request
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

FORM = json.loads(r"""{form_json}""")

# ---- Logging (structured, token redacted) ---------------------------------
TOKEN = os.environ.get("{env}", "")
class Redact(logging.Filter):
    def filter(self, rec):
        if TOKEN:
            rec.msg = str(rec.msg).replace(TOKEN, "[REDACTED]")
        return True
logging.basicConfig(level=logging.INFO, format='{{"ts":"%(asctime)s","level":"%(levelname)s","msg":%(message)s}}')
log = logging.getLogger("{slug}"); log.addFilter(Redact())

# ---- API client + auth ----------------------------------------------------
BASE = FORM["connection"]["base_url"].rstrip("/")
HOST = urlparse(BASE).hostname
AUTH = FORM["connection"]["auth"]
HEADERS = {{"Accept": "application/json", **FORM["connection"].get("default_headers", {{}})}}
HEADERS[AUTH.get("header_name") or "Authorization"] = (AUTH.get("prefix") if AUTH.get("prefix") is not None else ("Bearer " if AUTH["type"] == "bearer" else "")) + TOKEN
MIN_INTERVAL = 60.0 / max(1, int(FORM["connection"].get("requests_per_minute") or 60))
_last = [0.0]

class ApiError(Exception):
    pass

def render(s, vars):
    def sub(m):
        n = m.group(1)
        if n == "now": return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if n.startswith("days_ago:"): return (datetime.now(timezone.utc) - timedelta(days=int(n[9:]))).strftime("%Y-%m-%dT%H:%M:%SZ")
        return vars.get(n, m.group(0))
    return re.sub(r"\\{{([a-zA-Z_][a-zA-Z0-9_:]*)\\}}", sub, s)

def get(url, max_retries=3):
    """GET with host lock, throttling, retries + exponential backoff (honours Retry-After)."""
    if urlparse(url).hostname != HOST:
        raise ApiError(f"refusing request to another host: {{url}}")
    for attempt in range(max_retries + 1):
        wait = MIN_INTERVAL - (time.monotonic() - _last[0])
        if wait > 0: time.sleep(wait)
        _last[0] = time.monotonic()
        req = urllib.request.Request(url, method="GET", headers=HEADERS)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                log.info(json.dumps({{"event": "http", "path": urlparse(url).path, "status": r.status}}))
                return r.headers, json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            log.info(json.dumps({{"event": "http", "path": urlparse(url).path, "status": e.code}}))
            if (e.code == 429 or e.code >= 500) and attempt < max_retries:
                ra = e.headers.get("Retry-After")
                time.sleep(min(float(ra), 30) if ra and ra.isdigit() else 2 ** attempt + random.random() / 2)
                continue
            raise ApiError(f"HTTP {{e.code}}: {{e.read()[:200]!r}}")
        except urllib.error.URLError as e:
            if attempt < max_retries:
                time.sleep(2 ** attempt); continue
            raise ApiError(str(e))

# ---- JSON paths -----------------------------------------------------------
def path(obj, p):
    if p in (None, ""): return obj
    cur, flat = [obj], False
    for name, idx in re.findall(r"([^.\\[\\]]+)|\\[(\\d*)\\]", p):
        nxt = []
        for it in cur:
            if name and isinstance(it, dict) and name in it: nxt.append(it[name])
            elif not name and idx == "" and isinstance(it, list): flat = True; nxt.extend(it)
            elif not name and idx and isinstance(it, list) and int(idx) < len(it): nxt.append(it[int(idx)])
        cur = nxt
    return cur if flat else (cur[0] if cur else None)

# ---- Pagination ({pag_styles}) ---------------------------------------------
def pages(req, pag, records_path, vars):
    q = {{k: render(v, vars) for k, v in req.get("query", {{}}).items()}}
    url = BASE + render(req["path"], vars) + ("?" + urlencode(q) if q else "")
    seen = set()
    while url and url not in seen:
        seen.add(url)
        headers, body = get(url)
        recs = path(body, records_path)
        yield recs or []
        url = None
        if pag["style"] == "next_url":
            n = path(body, pag["next_url_path"]); url = urljoin(BASE + "/", n) if n else None
        elif pag["style"] == "link_header":
            m = re.search(r'<([^>]+)>\\s*;\\s*rel="?next"?', headers.get("Link", "") or "")
            url = m.group(1) if m else None
        elif pag["style"] == "cursor_param":
            c = path(body, pag["cursor_path"])
            if c:
                u = urlparse(url); qq = dict(parse_qsl(u.query)); qq[pag["cursor_param"]] = c
                url = urlunparse(u._replace(query=urlencode(qq)))

# ---- Users + last active --------------------------------------------------
def field(rec, spec, name):
    if not spec: return None
    if spec.get("constant") is not None: return spec["constant"]
    v = path(rec, spec.get("path"))
    if name == "status" and spec.get("map"): return spec["map"].get(str(v), f"unmapped:{{v}}")
    if name == "is_admin" and spec.get("true_values") is not None: return str(v) in spec["true_values"]
    return v

def run():
    if not TOKEN:
        sys.exit("Set {env}")
    vars = {{}}
    for b in FORM.get("bootstrap", []):
        _, body = get(BASE + render(b["request"]["path"], vars))
        for k, p in b["extract"].items(): vars[k] = str(path(body, p))
    u = FORM["users"]; people = {{}}
    for recs in pages(u["request"], u["pagination"], u["records_path"], vars):
        for r in recs:
            row = {{f: field(r, s, f) for f, s in u["fields"].items()}}
            row["_raw"] = r
            people[str(row["external_id"])] = row
    la = FORM["last_active"]
    if la["source"] == "user_field":
        for row in people.values(): row["last_active_at"] = path(row["_raw"], la["path"])
    elif la["source"] == "aggregate":
        a = la["aggregate"]; latest = {{}}
        for recs in pages(a["request"], a.get("pagination", {{"style": "none"}}), a["records_path"], vars):
            for ev in recs:
                d = path(ev, a["date_path"]); ks = path(ev, a["user_key_path"])
                for k in (ks if isinstance(ks, list) else [ks]):
                    if k and d and d > latest.get(str(k), ""): latest[str(k)] = d
        for pid, row in people.items(): row["last_active_at"] = latest.get(pid)
    for row in people.values():
        row.pop("_raw", None); row["last_active_source"] = la.get("label")
    return list(people.values())

if __name__ == "__main__":
    try:
        out = run()
        print(json.dumps(out, indent=1, default=str))
        log.info(json.dumps({{"event": "done", "people": len(out)}}))
    except ApiError as e:
        log.error(json.dumps({{"event": "error", "error": str(e)}})); sys.exit(1)
'''


def export_code(form: dict, env: str = "CE_TOKEN") -> str:
    styles = {form["users"]["pagination"]["style"]}
    if (form.get("last_active") or {}).get("source") == "aggregate":
        styles.add(((form["last_active"]["aggregate"].get("pagination")) or {"style": "none"})["style"])
    unsupported = styles - {"next_url", "link_header", "cursor_param", "none"}
    if unsupported:
        raise ValueError(f"export template does not cover pagination {sorted(unsupported)} yet (engine does)")
    app = form["app"]["name"]
    slug = "".join(ch if ch.isalnum() else "_" for ch in app.lower())
    return TEMPLATE.format(app=app, ts=datetime.now(timezone.utc).isoformat(timespec="seconds"), env=env,
                           fname=f"{slug}_connector.py", slug=slug,
                           form_json=json.dumps(form, indent=1).replace('"""', '\\"\\"\\"'),
                           pag_styles="next_url, link_header, cursor_param")
