# Review network capture code and tests

Keep the current request pairing, limits and discard rules while making capture
and its synthetic tests easier to read. The Chrome session supplies protocol
events. The network recorder pairs them by request ID and passes completed
exchanges to discovery. Discovery owns the sanitized representation that can be
exported from the process.

## Boundaries and milestones

1. Trace the recorder's event, drain, and capture entry points. Document when
   the recorder holds a request or response body, when it discards one, and
   when it removes listeners. Keep transport and event order unchanged.
   Preserve the fixed Chrome buffer, response body, pending queue and drain
   limits, as well as the existing constructor and manual capture inputs.
2. Review the recorder and the synthetic capture and login-capture tests.
   Check each result against its callers. Annotate inputs and results and
   separate test setup, actions and assertions.
   Keep existing coverage for foreign-origin documents, reordered responses, failed
   body reads, and queue capacity.
3. Run `poetry run pytest tests/capture/test_capture.py tests/capture/test_login_capture.py`
   and the contributor checker, then run the full Docker suite. The review is
   complete when an independent reviewer checks the diff and the fixture results
   still match, including which captured exchanges reach the generated clients.

Follow [the contributor setup](../README.md#run-tests-and-contributor-standards)
to install the development dependencies.
