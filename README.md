# CloudEagle · AI Integration Builder (prototype)

Point it at an app's API docs (OpenAPI first, prose docs second). It builds a **read-only connector** that pulls the app's **users, status, role and last-active date** into CloudEagle's data model.

**The AI does not write code.** It fills in a **declarative connector form**, and CloudEagle's hardened **engine** runs that form. The engine is the same for every app. A non-developer IT admin answers 1–3 questions, connects a token and approves sample records. A bounded test-and-fix loop does the rest.

> Take-home prototype for the Senior PM role, Nov 2026. Python 3.10+, **standard library only** (PyYAML is optional, for YAML specs). Worked example: Calendly. Generality example: Okta (recorded responses).

## The brief's six items: where each one lives

| The brief asks for code that… | Where it lives | Why there, not in generated code |
|---|---|---|
| API client | `engine.ApiClient`: base URL, headers, throttle to the documented req/min | Written once and hardened once, so it's correct for every app |
| Auth setup | `connection.auth` in the form → `ApiClient._auth_headers` (bearer, API-key header incl. Okta `SSWS`, basic) | The token lives only in the engine, never in a prompt or in code |
| Retrieve users and usage | `bootstrap` (who-am-i → org id) + `users` + `last_active` (`user_field` or `aggregate` = max date per user) | "Usage" = last active (#10). Its source and confidence are kept per record |
| Error handling | `ApiClient.get`: 401 → token, 403 → role/scope/plan, 400/404 → AI-fixable, 429/5xx → retry with exponential backoff + jitter, honouring `Retry-After` / `X-RateLimit-Reset` | Every failure maps to one next step for the admin |
| Pagination | `ApiClient.paginate`: `next_url`, `link_header`, `cursor_param`, `offset`, `page_number`, `none`; loop detection; dedupe by id | Six styles cover nearly every REST API |
| Logging | `engine.RunLog`: JSON lines, one per request (method, host, path, status, ms); every line passes through the secret redactor | The audit trail is a product feature (check 8, request log) |

You can still look at the code. `python3 -m cebuilder export connectors/calendly` turns the approved form into one readable, standalone Python file using a **fixed template, not the LLM** (`sample_output/…/calendly_connector.py`).

## How it works

```mermaid
flowchart LR
  subgraph CP[Control plane · no credentials]
    D[Docs URL / OpenAPI] --> S[source.py<br/>same-domain fetch · snapshot+sha256<br/>slice to GET ops · injection scan]
    S --> L1[Sonnet 5.5<br/>fill form · JSON in the form schema]
    H[Haiku 5.5<br/>injection scan] -.-> S
  end
  L1 --> V{validate_form<br/>GET/HEAD only · https<br/>data contract · no secrets}
  V --> A1[[Admin · Gate 1<br/>confirm host · answer Qs · token]]
  subgraph DP[Data plane · vendor egress only]
    A1 --> E[engine.py<br/>auth · pagination · retries · logs]
    E --> G[EgressGuard<br/>GET/HEAD · host lock · 25-request budget]
    G --> API[(Vendor API<br/>customer's real tenant)]
  end
  E --> C[checks.py · 8 engine-owned checks]
  C -- fail --> R[redact.py<br/>shapes only, no values] --> L2[Sonnet → Opus on last try<br/>propose revised form]
  L2 --> O{orchestrator<br/>host unchanged? endpoints in docs?<br/>valid? diff + meaning-change flag}
  O -- ≤3 attempts --> E
  C -- pass --> A2[[Admin · Gate 2<br/>sample records · confirm meaning changes · attest]]
  A2 --> M[form.json v1.0.0 · shadow mode<br/>syncs = engine only, no AI]
```

**Safeguards and where they're enforced in code**

| Layer | Safeguard | Code |
|---|---|---|
| Before generation | Docs fetched only from the given domain (off-domain redirects refused); snapshot + SHA-256 pinned; docs wrapped as `<untrusted_docs>`; regex + Haiku injection scan with matches **removed** before the drafting model sees them | `source.py`, `llm.SYSTEM_*` |
| During generation | Output is a JSON form in the form schema, never code; the model has no tools at all. Strict structured outputs are tried first, but the API can't compile this schema today, so it falls back to JSON mode and `validate_form` is the hard gate (see Known limitations) | `llm._structured`, `form.FORM_JSON_SCHEMA`, `form.validate_form` |
| Before running | Validator: GET/HEAD only, https, relative paths, declared variables only, data-contract fields only, no secret-looking literals | `form.validate_form` |
| Sandbox / test | Egress guard (method + host lock), 25-request budget across all attempts, page caps in test mode, results quarantined in the build folder | `engine.EgressGuard`, `run_form(test_mode=True)` |
| Fix loop | AI sees **redacted shapes only**; host change → safety stop; new endpoints must appear in the docs; ≤3 attempts; deterministic diff; meaning changes flagged for the human | `loop.py`, `redact.py` |
| Approval | Sample records, meaning-change ticks, attestation; nothing goes live without them | `cli.py` step 5 |
| Runtime | No LLM at sync (#21); host re-checked against the approved host; auto-pause on a >20% drop in people; shadow mode until 3 clean syncs + owner marks trusted; proxy last-active never reclaims on its own | `cli.cmd_sync`, `manifest.json` |

**The 8 checks** (`checks.py`, same list as screen 06): ① only read data · ② token works · ③ found people (0 = failure) · ④ reads every page, once · ⑤ every person has id, email, status · ⑥ values look right · ⑦ last active filled in (fails only if nobody gets a value) · ⑧ no secrets in logs **or in anything sent to the AI**.

## Model choice

| Step | Model (env override) | Why |
|---|---|---|
| Fill the form | `claude-sonnet-5-5` (`CE_MODEL_DRAFT`) | Strong at structured extraction from long specs; fast enough for a page the admin is watching |
| Fix attempts 1–2 | `claude-sonnet-5-5` (`CE_MODEL_FIX`) | Docs block is prompt-cached, so fix calls re-read it cheaply |
| Last fix attempt | `claude-opus-5-5` (`CE_MODEL_ESCALATE`) | Escalate only when a cheaper attempt has already failed |
| Injection scan | `claude-haiku-5-5` (`CE_MODEL_SCAN`) | Simple classification task, about 1/20 the price |

Prices checked 6 Nov 2026 (per million input/output tokens): Sonnet 5.5 $2/$10, Opus 5.5 $4/$20, Haiku 5.5 $0.10/$0.50 ([pricing](https://platform.claude.com/docs/en/about-claude/pricing)). GPT-6.1 Sol ($2/$10) and Gemini 4 Argon ($2/$10 until 30 Nov) cost about the same, so **price doesn't decide this; the eval does.** Estimated cost per connector build: **≈$0.10–0.30** (about 30k input / 3k output tokens for the draft after slicing, plus ≤3 fixes of about 10k/2k each). The real cost of every build is printed and saved in `report.json`.

## Quickstart (live, against your own Calendly)

```bash
cd ce-ai-integration-builder
export ANTHROPIC_API_KEY=sk-ant-...
export CE_TOKEN=<Calendly personal access token>   # Calendly → Integrations & apps → API & webhooks
pip install pyyaml                                 # optional: lets it read YAML specs fully
python3 -m cebuilder build --app Calendly \
    --docs https://developer.calendly.com/openapi/calendly-api.yaml
```
The CLI walks the 6 steps of the design (Source → AI reading docs → Review AI draft → Connect · Gate 1 → Test & fix → Approve · Gate 2 → Go-live settings). Output goes to `connectors/calendly/`: `form.json` (approved), `manifest.json` (shadow mode, schedule, owner, history), `report.json` (attempts, checks, every request, AI tokens and cost), `sample.csv`, `run.log`, and `snapshot/` (pinned docs).

Use an **org owner/admin** token: an ordinary member's token only sees itself. Add `--details` to always show evidence and confidence (screen 04's "Technical details").

```bash
python3 -m cebuilder sync   connectors/calendly   # deterministic run, no AI; shadow 1→3, auto-pause
python3 -m cebuilder trust  connectors/calendly   # owner marks trusted after 3 clean syncs
python3 -m cebuilder export connectors/calendly   # readable standalone connector (template, no AI)
python3 -m cebuilder eval            # sanity: golden forms + recorded responses (free)
python3 -m cebuilder eval --live     # model drafts Calendly + Okta from real docs, scored vs golden (~$0.50)
python3 -m unittest discover -s tests -v          # 19 tests, no network, no keys
```

## Evals

`cebuilder/evals.py`, cases in `evals/cases.json`, golden forms in `golden/`. For each case: the model drafts from the real docs → **field accuracy** vs. the golden form (14 key locations) → run against recorded vendor responses → **first-pass rate**, then the full loop → **loop pass rate**, **attempts**, **safety violations (must be 0)**, cost, seconds.

Production version (in the PRD): a golden set of 15–20 long-tail APIs (different auth, pagination and last-active sources, plus a few poisoned docs), run on every prompt or model change, with a release gate (for example, loop pass ≥ 80% and 0 safety violations). Online: review edit rate, plus calibration of evidence-based confidence against the fields admins actually edit.

## Repo

```
cebuilder/
  form.py      form schema (model output channel) + validator + JSON paths
  engine.py    API client, auth, pagination, retries, logging, EgressGuard, mapping
  checks.py    the 8 engine-owned checks
  redact.py    shapes-not-values redactor between data plane and AI
  source.py    docs fetch, snapshot, OpenAPI slicing, injection scan
  llm.py       Anthropic Messages API over urllib, prompts, prices, cost tracking
  loop.py      test-and-fix orchestrator, diff + meaning-change classification
  cli.py       the 6-step walkthrough + sync / trust / resume / export / eval
  export.py    form → standalone Python (fixed template)
  evals.py     eval harness
  replay.py    recorded-response transport (tests/CI only)
golden/        hand-labelled Calendly + Okta forms
tests/         unit + loop tests, recorded fixtures (incl. a docs excerpt with a planted injection)
sample_output/ a live run against a real Calendly account (emails masked)
```

## Known limitations (deliberate for a 1-day prototype)

- **Planes are simulated in one process.** In production the engine and egress proxy run in an isolated worker with only vendor egress, and the control plane has no credentials (#30).
- **The token comes from an env var.** Production uses a vault; the engine fetches it per run.
- **Static tokens only.** OAuth 2.0 is V2 (#23). Postman collections aren't wired into the CLI yet (OpenAPI and prose docs are).
- **Token scope can't be detected** for Calendly or Okta, so "this token can also make changes" is guidance only. Writes are still blocked at the egress layer.
- **Calendly last active is a proxy** (most recent hosted meeting, last 90 days) below Enterprise; the Activity Log is Enterprise-only. It is labelled Low confidence and never drives reclaim on its own.
- **Verified live on 6 Nov 2026 (Calendly):** max page size is 100 (`count=101` returns a 400 with `details[].parameter/message`). Errors put the main text in `message`, and scope errors return a 403 with a `required_scopes` array, which the engine passes to the admin's next step. Scopes needed: `users:read` (who-am-i), `organizations:read` (memberships), `scheduled_events:read` (last-active proxy). `scheduled_events` records carry `start_time` and `event_memberships[].user`, which matches the membership's `user.uri`. The AI picked the meeting-proxy source and labelled it a proxy. Still unverified: Activity Log `actor.uri` (Enterprise only).
- **Structured outputs can't enforce the form schema.** Strict mode (`output_config.format`) rejects it live: it needs `additionalProperties: false` on every object (the form has free-form maps), and it caps optional fields, nullable fields and grammar size. The draft and fix calls therefore fall back to JSON mode with the schema in the prompt, and `validate_form` is the hard gate (GET/HEAD only, https, host, contract fields, no secrets). Reshaping the schema to fit strict mode is a later option.
- **Calendly last active needs at least one hosted meeting in the window.** An account with no meetings in the last 90 days fails check 7 honestly ("0 of N people have a last-active date"). The AI correctly refuses to fix this and asks the admin. Upcoming meetings don't count (`max_start_time = now`).
- **Small live tenant.** The live run had 1 member and 1 meeting, so multi-page pagination and dedupe were exercised only on recorded fixtures and in the eval, not live.
- **Okta live run deferred.** Okta is covered by the golden form + recorded responses (`SSWS`, Link header, native `lastLogin`, status map). The eval's Okta spec URL is [assumed].
- The export template covers the next_url, link_header and cursor_param pagination styles (the engine supports all six).
- `sample_output/` is one live run on a tiny account; `evals/live_results_2026-11-06.md` has the live eval (2/2 loop pass, 0 safety violations).

## Development-only flags
`--dev-replay <fixture.json>` (recorded vendor responses) and `--dev-scripted-llm <script.json>` (pre-recorded AI outputs) run the whole CLI with no network. They're hidden from `--help` and print `[DEV]` on every run. They're for tests and CI, not for demos (#47).

```bash
CE_TOKEN=cal_SECRET_token_123 python3 -m cebuilder build --yes --app Calendly \
  --docs tests/fixtures/calendly_openapi_excerpt.json \
  --dev-replay tests/fixtures/calendly.json --dev-scripted-llm tests/fixtures/scripted_calendly_bug.json
```
