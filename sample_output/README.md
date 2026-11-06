# Sample output: live run against a real Calendly account (6 Nov 2026)

`python3 -m cebuilder build --yes --details --app Calendly --docs https://developer.calendly.com/openapi/calendly-api.yaml`, run on the real API (`api.calendly.com`) with a real model (Claude Sonnet 5.5 draft, Haiku 5.5 injection scan). The token was an org-owner personal access token with read scopes `users:read`, `organizations:read` and `scheduled_events:read`.

Result: **all 8 checks passed on attempt 1**, 3 requests (budget 25), AI cost $0.084, approved, live in shadow mode, first deterministic sync (no AI) with 0 writes. The account is small: 1 member and 1 meeting booked for the test, so last active = the proxy (most recent hosted meeting, Low confidence).

**Personal data is masked**: email → `user1@example.com`, name → `User One`, Calendly user/org IDs → `USER-0001-masked` / `ORG-0001-masked`. `--yes` takes the default answer at each prompt; the transcript marks those `(auto)`. The transcript's "Sample records (5 of 1)" header came from a display bug, fixed after this run.

- `build_transcript.txt`: the full 6-step terminal session
- `form.json`: approved connector form (the only thing the AI produces)
- `report.json`: attempts, checks, every request, AI tokens and cost
- `run.log` / `sync.log`: JSON-lines request logs (token redacted; check 8)
- `sample.csv`: records in CloudEagle's data contract
- `manifest.json`: shadow mode, 1 of 3 clean syncs
- `calendly_connector.py`: `export` output (fixed template, no AI)

The live eval from the same day is in `evals/live_results_2026-11-06.md`.
