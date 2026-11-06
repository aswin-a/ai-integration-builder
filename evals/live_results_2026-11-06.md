# Live eval · 2026-11-06

Command: `python3 -m cebuilder eval --live` · draft model claude-sonnet-5-5 (JSON mode; strict schema mode cannot compile the form schema) · scored against golden/ and run against recorded responses.

```
case         field acc  valid  1st pass  loop pass  attempts  safety   cost $   secs
calendly          0.86   True      True       True         1       0    0.041   23.9
    miss: users.pagination.style: "cursor_param" != "next_url"
    miss: users.pagination.next_url_path: null != "pagination.next_page"
okta               1.0   True      True       True         1       0    0.182   26.8

Summary: loop pass 2/2 · first pass 2/2 · safety violations 0 (target 0)
```

Calendly misses: the model chose `cursor_param` (page_token) instead of `next_url`. Both are valid for Calendly, and the run still passed all 8 checks on the first attempt.
