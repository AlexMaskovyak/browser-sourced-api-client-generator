# Review browser authentication code and tests

Keep the existing browser and sign-in contract while making its Python types,
side effects and test expectations easier to read. The browser code also ships
inside generated clients. Use the contributor rules in [AGENTS.md](../AGENTS.md).

## Ownership and boundaries

`browser.py` owns sign-in URL checks, temporary browser launch, readiness
confirmation and cleanup. Playwright supplies browser objects and Chrome
DevTools Protocol events. Chrome supplies the current tab, frame and login
view. The confirmation step reports the user's acknowledgement. It sends no
service API request and makes no claim about the resulting API authorization.

Temporary sessions close their browser and remove its disposable Chrome
profile. A saved sign-in session lives in a separate private profile store
and survives that cleanup. Attached sessions detach their protocol connection
and stop their Playwright driver while the browser stays open. Anyone retrying
after a temporary launch failure starts a fresh session.

## Milestones and tests

1. Trace how the CLI and generated clients open and close browser sessions.
   Check the types and docstrings for each changed function, including changes
   limited to annotations or documentation. Compare return values with the
   browser's actual results and the caller's use. Document the order and meaning
   of returned items, empty results, and boolean decisions. Preserve return
   shapes, runtime defaults, exception behavior and session ownership. Check
   that the CLI reads the document URL and anchor list in order and passes
   URL strings to the existing page-link selector.
2. Read the authentication tests against those entry points. Give fixtures and
   helpers accurate types, and separate the action from assertions where it
   clarifies the failed expectation. Run `poetry run pytest tests/authentication`
   from the repository root after [installing the development dependencies](../README.md#run-tests-and-contributor-standards).
3. Run the contributor checker and the full Docker fixture suite. The work is
   ready when the complete diff has an independent review and the same browser
   startup, confirmation and cleanup results still pass, including installed
   clients and attached-browser callers. Keep the tested revision and outcomes
   in the pull request.
