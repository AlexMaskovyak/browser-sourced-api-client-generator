# Review login pagination code and tests

Describe the optional browser action that follows one evidenced collection page
after sign-in. Keep the existing control selection and browser request rules.
Use only synthetic recordings and browser requests in verification.

## Ownership and milestones

1. Trace the incoming completed exchanges, next-control selection, Playwright
   callbacks and Chrome request decisions in `login_pagination.py`. The browser
   site owns the click handler. The pagination code admits at most one matching
   GET to the recorded collection and keeps its request restrictions active
   until the temporary context closes. Previous reads remain available if
   the optional action cannot complete.
2. Annotate the selection, callback and request-guard inputs and results.
   Check each return value against its callers. Keep the existing control
   inventory, label, timing and continuation rules fixed. Make the synthetic
   tests explain the exact controls and traffic they expect.
3. Run `poetry run pytest tests/capture/test_login_pagination.py` after
   [installing development dependencies](../README.md#run-tests-and-contributor-standards).
   Run the contributor checker and the full Docker suite, including installed
   pagination through the synthetic message site. The work is ready when an
   independent reviewer checks the diff and both the permitted continuation and
   blocked traffic still produce the expected results.
