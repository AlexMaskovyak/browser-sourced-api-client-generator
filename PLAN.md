# Product specification

**Input:** a website URL and an output directory. **Output:** an installable Python package whose methods call the server operations the website uses. Assume the website publishes no API description. The user supplies the initial login and MFA. Everything after confirmation runs programmatically.

## The installed Python interface

The first milestone builds an installable distribution named `login-client`. Its Python import is `login_client`. The example application loads a message after sign-in by requesting `GET /message?message_id=m1`. A developer who installs the generated wheel can ask the backend for a different message:

```python
from login_client import Client

client = Client()
message = client.get_message(message_id="m2")
print(message.subject)
```

`Client()` uses the website origin recorded at generation and the current user's private sign-in profile. `get_message` sends an authenticated GET with the caller's keyword argument. It returns a generated Python model with `id` and `subject` attributes. Changing the subject on the server after installation must change what the caller receives. Neither the sample message nor its subject belongs in the wheel.

The installed shell command is `login-client get-message --message-id m2`. It calls the same Python method and prints the returned model as JSON. Both interfaces work after the original browser exits, with standard input closed. A missing record reports HTTP 404. An expired session reports `authentication_required` and requires a new explicit login. The calling process never asks for a password or MFA code.

For this milestone the method is directly on `Client`. A dashboard link and a background GET have different contracts. The link returns HTML. The GET returns the inferred data model. The dashboard identifies where the request occurred. The HTTP verb, route and query names determine the method and its arguments. The [architecture](ARCHITECTURE.md#planned-public-operation-names-and-groups) specifies how later milestones group multiple services and resources.

### What the generator must do

1. **Observe the application.** Attach capture before the dashboard’s first data request. Pair requests with responses and retain sanitized evidence of method, target, arguments, status and data structure. Record which page and action produced the exchange when known. One screen can use several operations; several screens can share one operation.
2. **Describe the server operation.** For HTTP, pass sanitized traffic in HTTP Archive (HAR) format to har2sdk’s `generateFromHar()`. Validate and save the inferred OpenAPI document. Generate the Python request code and models with `openapi-python-client`. For GraphQL, use the captured operation document and the schema when available. Reuse Ariadne Codegen for schema-backed generation. Supplied definitions remain an optional input.
3. **Expose a deterministic interface.** Use protocol and endpoint to identify services. Derive methods from the HTTP verb and route or from a declared operation name. Use tags or evidenced collection/member paths for resource groups. Unambiguous methods also appear on the root client. Python and CLI share one operation mapping. Preserve aliases and resolve collisions predictably. The [naming and grouping rules](ARCHITECTURE.md#planned-public-operation-names-and-groups) define the algorithm. No agent chooses methods or names.
4. **Publish what the evidence supports.** Generate a usable login client before sign-in. Report coverage and a reason for each exclusion. Zero executable application operations leaves the login client available and produces a nonzero discovery status. Identical inputs and versions must generate identical output offline. Discovery never submits an upload or business write; explicit client invocation authorizes it. Require explicit mappings for multi-step workflows.

### How we prove it, one milestone at a time

**Use Docker for routine development and review.** Run [`./scripts/test-message-site.sh`](scripts/test-message-site.sh) from the repository root. The fixture owns its website, backend, credentials and expected records. The fixture issues a username, password and MFA code in memory for each test. The driver enters them through the real forms for both the generator and the installed generated client. Each must reach the protected dashboard in its own browser and receive the expected message from the backend. The backend must deny a message read after the password alone or an incorrect MFA code. Contributors only need Docker.

| Milestone | Pass condition |
| --- | --- |
| Login and page navigation | Already demonstrated in [PR #14](https://github.com/AlexMaskovyak/browser-sourced-api-client-generator/pull/14) and [PR #15](https://github.com/AlexMaskovyak/browser-sourced-api-client-generator/pull/15). Interrupted login and zero links leave a working client. One selected link yields a working HTML read. |
| Local site and backend | A real browser signs in, loads an HTML shell and fetches message `m1` as JSON. The browser response and rendered subject match the backend’s own request log and record. Report the generator’s emitted operations separately. |
| Capture and inference | Give the generator only the starting site URL and output location. Its own capture must contain the paired message exchange. Its inferred OpenAPI must contain the verb, route, query parameter and response structure. The fixture supplies no schema, endpoint hints or method names. |
| Installed application client | Install the wheel in a clean environment. Change the backend’s `m2` subject after generation. Run the Python and CLI examples above in separate processes. Verify both the received argument on the server and the updated subject in each result. Exercise missing IDs and expired sessions. A fresh reader must succeed from the package documentation without coaching. |
| Next capabilities | Add one proven behavior at a time: pagination, a GraphQL read, a settings change, a download or an upload. Compare downloaded bytes and verify the exact server effect of each explicitly invoked write. Never retry an uncertain write. |

## Acceptance and delivery order

Each stage has a named input and an observable output. The primary implementer may write unit tests for a component. A different author writes acceptance tests from these contracts before implementation. Keep the original failing result with the test commit. Change an expectation only when the contract changes or an independent review identifies an incorrect test.

| Stage | Input | Required output and evidence |
| --- | --- | --- |
| Sign-in | Starting URL and valid fixture credentials entered through both forms | The backend accepts the password and MFA and serves the protected dashboard. The dashboard makes its own authenticated read. |
| Capture | Browser events from the dashboard's first navigation onward | A paired same-origin GET and successful JSON response with the route, argument name and field types. The capture must exclude credential and sample values. |
| Inference | Sanitized HTTP exchanges with the browser closed | Valid OpenAPI with a GET on the observed path, its string query parameter and the response object's fields. |
| Generation | That operation definition | An installable wheel with a discoverable public method, result model, CLI command and instructions. Empty input still produces a package with login. |
| Installed use | The installed wheel, private profile and a caller-supplied argument | Both Python and CLI make one request each. Each returns the backend value set for that call. Missing data and expired authorization produce distinct errors. |

1. An independent adversary writes the installed-client test against this public interface. Run it against the current generator and commit the failing test before changing product code.
2. Attach the recorder before the dashboard loads, infer the operation from the dashboard's request and generate the wheel. Confirm the recorded operation, query parameter and response fields.
3. Install the wheel in a clean environment. Give it a private local profile from the initial sign-in. Invoke Python and the CLI in separate processes. For each, change the backend subject first and compare both the caller's result and the backend's request log.
4. Run the default Docker test, including missing-record and expired-session cases. A missing operation fails the default test. The local site's own sign-in and rendering checks diagnose failures separately. Run the existing regressions before pushing.

A zero-link dashboard with no observed API read still produces a login client. Add another capability only after the installed-client example passes. The total count of tests is never a milestone result.

The page-link regressions from PR #15 also apply here. With no observed API read, a 24-character hexadecimal record ID as the only link leaves the login client with empty OpenAPI paths. When an ordinary link follows it, the client exposes only that link.

## Maintainability checks

1. Check package generation for each client variant. Preserve upstream metadata and configure the installed command and its dependencies together. Verify the emitted package metadata and run installed-client tests.
2. Inspect converter, browser, capture and runtime limits. Give policy values names with units and make invalid-result checks explain the failure. Preserve the current limits and error behavior.
3. Apply the same review to test fixtures and generated source. Verify the affected tests first, then run the Docker message-client acceptance tests and the full regression suite.
4. Document function contracts across the generator, generated Python clients, and reusable test drivers. State what each function accepts, returns, changes or rejects when that matters. Review the generated package as well as its templates, verify executable behavior is preserved, and rerun the Docker suite.
5. Audit every test function against the contributor rules. Document the scenario and observable outcome, clarify setup and assertions, and enforce test docstrings in the normal test run. Verify that the full suite still collects the same behavioral cases and that the installed client passes the Docker scenarios.

## Installed GET compatibility checks

Exercise gzip JSON and an endpoint query argument named `operation` separately through the installed Python method and CLI. Start with a real dashboard fetch, change the backend record after sign-in, and verify the returned subject, wire argument and authenticated request count. Run these checks before changing either runtime component. The transport owns the headers for the decoded response body. The CLI owns command selection separately from the endpoint's arguments. Completion requires both interfaces to pass each case, the existing Docker suite to pass, and review of the tested revision.

For a dashboard on a subdomain, verify the browser and installed clients can both use a session cookie issued for its parent domain. Keep host-only cookies limited to their exact host, exclude unrelated cookie domains, and keep every API request restricted to the recorded origin.

## Apply contributor standards

1. Publish the shared rules for contributors and coding assistants. Verify that the instruction files match, the documentation links resolve, and the Python example runs.
2. Publish separate assignments for the acceptance-test author and the generated-client user. Verify both with fresh agents on a disposable local fixture. Record what each agent could run from its own inputs.
3. Apply the rules to one pipeline stage in a separate PR. Identify the stage’s inputs and observable outputs first. Preserve public interfaces and generated behavior during a readability change. Run the stage tests and the full Docker suite before handoff.

## Apply the standards to browser sign-in

1. Record the sign-in contract on the merged baseline. A caller supplies an HTTPS URL, a browser and an interactive terminal. The website handles password and MFA. Confirmation accepts a live page on the requested origin after login. Cancellation or failure releases the temporary browser and profile.
2. Apply the naming, spacing, helper placement and guard-clause conventions within the existing sign-in methods. Use explicit scenarios in the authentication tests. Preserve confirmation, error messages, cancellation, event delivery and cleanup for both the generator and the generated client. Leave discovery, inference and request execution to their existing stages.
3. Run the authentication tests and full Docker suite. Generate a zero-operation client on the disposable site and give the package and README to a fresh user. Verify a second password and MFA sign-in, a protected dashboard visit and browser closure.

The installed login command is a sign-in interface for every dashboard, including dashboards with zero links and dashboards with one link. Both packages must list `login` in command help and run `login-client login` through browser confirmation and cleanup. Keep the delivered Python launcher available. For one link, also execute the existing protected page read.

## Standardize pull request descriptions

1. Add a GitHub pull request template and link it from the contributor and assistant instructions. Cover the reader’s problem, resulting behavior, usage and verification.
2. Write this PR with the template. Check that the links resolve, the assistant instructions match, and the published description gives a reviewer enough information to verify the change.

## Enforce contributor standards on pull requests

1. Run Black, isort and Flake8 against edited Python code. Check added and modified functions for docstrings and compare the three contributor instruction files. Use the same Poetry lock locally and on GitHub. Verify an expression between 88 and 160 columns stays on one line and a breakable expression over 160 columns wraps.
2. Remove a docstring on the PR branch and observe the required job fail. Restore it and observe the same job pass. Require the check and one independent approval on `main`. Reviewers own naming, justified nesting, helper placement, scope and the usability of generated interfaces.

## Apply the standards to passive browser capture

1. Run the recorder tests and the Docker capture contract on the merged sign-in and standards baseline. The browser supplies request, response and completion events. The saved HTTP archive must pair the dashboard read with its response, preserve field names and types, and remove private values.
2. Apply the contributor rules to the recorder, the login capture listener and their component tests. Preserve when bodies are read, which exchanges qualify, pending request and byte limits, redirect handling, failure counts and cleanup.
3. Run the same capture checks and the full Docker suite. Verify that the installed Python method and CLI still read changed backend data, and that zero-link and one-link clients can sign in. Have a separate reviewer check the tested commit before merge.

## Read two pages with the installed client

1. Use a Docker dashboard that fetches the first page after sign-in. Its **Next** button asks the same endpoint for the second page using the cursor returned with the first. The fixture owns the records, issues the cursors and logs requests. Give the generator only its usual login inputs. After confirmation, the generator must discover the second read without help from the test driver.
2. Run an independent acceptance test against the merged baseline before editing the generator. Locate the earliest failing step in the sequence from real browser requests through sanitized capture, offline inference, package generation and installed calls. Fix and rerun that step before changing another.
3. Install the generated wheel outside the source tree after the browser closes. For Python, call `client.get_messages()`, then `client.get_messages(cursor=first_page.next_cursor)`. For the CLI, run `login-client get-messages`, then pass the first result's cursor to `--cursor`. Refresh the fixture's records and cursor before testing each interface.
4. Compare each returned page with its expected slice of the ordered backend records, saved before the caller runs. A repeated first page must fail even when the server accepts the cursor and returns HTTP 200. Each interface must make exactly two authenticated GET requests in order and pass back its own fresh cursor. The second page must indicate the list has ended. For a detected cursor argument and continuation field, the generated README must show how to keep the first result and use its cursor to read page two in both Python and the CLI. Verify the documented calls with a fresh package user, then run the full Docker suite, including zero-link login and single-message reads.

## Prove the payroll test sites

1. Build two disposable local sites with the same employee workflows. One uses REST. The other uses GraphQL for application data and returns a URL for an authenticated PDF download.
2. Have an independent author specify the browser tests before building either site. Start at sign-in, use the website controls and compare results with the backend's own records. Check both expense pages, details for a selected expense, paystubs and the exact PDF for a selected paystub.
3. Check the write boundary separately. Signing in, viewing records or canceling a draft creates no expense. The server must reject unconfirmed creation. One explicit confirmation must create exactly one record with the submitted values. A repeated confirmation must leave the count unchanged.
4. Run the same acceptance suite in Docker for both protocols. A fresh reviewer must be able to start the sites and reproduce the results from the published instructions. This milestone proves the websites and their APIs. Installed generator clients are a separate milestone.

### Sign in from an ordinary desktop browser

1. Open each Docker site in a fresh Chrome profile using the documented address. The employee must reach the form without configuring certificates. Keep the HTTPS address available for generator tests.
2. Use that running site's private employee credentials. Reject an incorrect password or verification code with visible instructions. Let the employee retry and reach the protected expense list.
3. Verify both published addresses from the host, with normal browser settings, and run the Docker payroll suite. Both browser addresses for a site must share its records and its login checks.

## Verify the installed client against the payroll sites

1. Start a disposable REST or GraphQL payroll site. Use the public generator to record an employee signing in and using the five workflows. Generate a package from that recording and install its wheel outside the source tree. Record which stage failed if the package cannot be installed.
2. Use each installed interface to read both expense pages, look up a different expense by ID and list paystubs. Compare the results and actual requests with the backend's records after capture.
3. Call a generated write without opting in. Require a confirmation error, zero outgoing write requests and an unchanged ledger. For the authorized case, grant permission with `allow_writes=True` in Python or `--confirm-write <operation>` on the CLI. Check that exactly one record with the supplied values appears.
4. Select a paystub by ID and compare the downloaded bytes with its original PDF. A returned download address alone leaves this workflow incomplete. The milestone passes when both the installed Python and CLI interfaces complete these checks for both sites.

### Download a selected PDF from the full REST capture

1. Record the existing full employee workflow and keep its PDF response in the inferred OpenAPI definition. Generate and install the package with the upstream warning checks enabled.
2. Use the installed Python endpoint and the CLI to request a different paystub from the one opened during capture. Preserve the server's PDF bytes when the CLI saves the file.
3. Run both existing REST download cases. Each must make one authenticated GET for the selected ID and match the backend's changed PDF byte for byte.

### Read a selected REST expense after capture

1. Capture the employee opening one expense. Infer a detail endpoint that accepts a record ID when the collection and the detail response identify the record.
2. Install the generated wheel and use both Python and the CLI to read an expense whose detail page was never opened. Compare every returned field with the current backend record and verify the authenticated request used the chosen ID.
3. Run the existing detail tests against both the full REST capture and the smaller read-only capture.

### Confirm a write in the installed REST Python client

1. Generate and install a wheel from the full REST capture. Call its expense submission endpoint with the default client. Require a local confirmation error, zero backend requests, and an unchanged expense ledger.
2. Opt in with `Client(..., allow_writes=True)`. Authorize the expense, submit it once with the returned confirmation token, and read the new record by ID. Compare the returned fields, ledger count and actual requests with the backend.
3. Run the existing installed Python write tests and verify the CLI still requires its operation-specific confirmation.

### Confirm a GraphQL expense in installed Python and CLI clients

Capture can include both sign-in approvals and approvals for a business write. Include the authorization method only when the recording shows a successful submission using its token and the same input at the same endpoint. Keep credentials and captured values out of the package.

1. Capture the full GraphQL payroll workflow and install the generated wheel. Try submitting an expense through Python and the CLI with their default permissions. Each must report the missing confirmation locally and leave the backend request log and ledger unchanged.
2. Confirm a distinct expense through each interface. Use the same signed-in session to authorize the expense and submit it once. Read it by its new ID and compare every field with the stored record.
3. Run the existing Docker write tests. For each interface, verify one authorization, one submission, one new ledger entry, and one readback. Never retry a submission with an unknown outcome.

### Download a selected PDF through a captured GraphQL query

1. Record the browser requesting a download address through GraphQL and fetching the PDF. Preserve enough evidence to identify that query and response field without saving the employee's file, credentials or download address.
2. Generate and install the client. For a caller-selected paystub, resolve the current download address and fetch the PDF using the signed-in session. Python returns the bytes and the CLI saves them with `--output`. Ordinary GraphQL queries keep their JSON results.
3. Run the existing installed-client tests against a paystub the browser never opened. Change its backend PDF after capture, compare each saved file byte for byte with the new original, and check the backend recorded one query and one file request per interface. Run the full Docker suite.

## Preserve the captured GraphQL request

1. Capture a named query with deliberate spacing and two fragments. Record which standard JSON fields the website sends and their order.
2. Generate a client that keeps the captured query text and field order. Remove comments and unrelated definitions. Keep caller-supplied variables separate from the query.
3. Install the wheel and run the Python method and CLI against a recording server. Verify the query text, field order, new variable values and current response independently for each interface. Check that older captures still generate working clients.
4. Verify a local Chromium `JSON.stringify` POST against the saved capture and the installed client's outgoing body. Record the independent failure first. Save sanitized GraphQL bodies as compact UTF-8 JSON while preserving standard field presence and order. Compare the complete body when no values need redaction; check fresh caller variables and existing privacy exclusions separately. This covers standard compact browser JSON, not arbitrary original JSON formatting or captured identity.

## Verify reads from the signed-in page

1. Run a read from the local test website and from the installed client. Compare the method, body, session and browser request context at the receiving server.
2. Check three cases with both the Python method and the CLI. Reads should succeed on the application's origin and on an API that explicitly allows the application to read with credentials. When the API denies the preflight request, it should receive no protected POST.
3. Check the transport boundaries in Chromium. A read must stop on a blocked connection, redirect, response over the size limit, timeout, cancellation or replacement of the signed-in document.
4. Have independent callers read changing records from one retained local browser session. Compare each returned list with the backend's current records and verify browser network observations against the server's receipts.

5. Preserve the separate schema-probe stage after exploration closes active pages. Use a repository-only adapter for its exact internally constructed introspection POST or selected definition GET. Select that adapter before sending; retain the blank-page guard, request/response limits and zero business writes. Rerun the exploration harness and generated-client CORS-denial cases.

6. Require the local GraphQL server to check the Apollo application name. Confirm
   that the website read passes and the installed browser-backed read fails when
   the runtime drops that header. Retain the observed name in the existing
   origin-scoped session state and check the receiving server again.

## Attach a generated read to existing Chrome

1. Prove the missing `BrowserLoginTransport.attach` entry point with an independent
   synthetic installed-client test before changing runtime code.
2. Read only Chrome's `DevToolsActivePort` in the explicitly supplied user-data
   directory. Connect to its loopback browser socket without default context
   overrides. Select exactly one existing HTTPS tab for the declared login origin.
3. Install the existing origin-scoped header observer before returning the transport.
   Reuse the guarded page-read path for one request. Reject attached writes before
   any navigation. Do not launch, navigate, copy profiles, inspect credential stores,
   or close user-owned pages, contexts or Chrome.
4. Verify missing or malformed discovery files, absent or ambiguous tabs, startup
   failure, cancellation and repeat cleanup with focused tests. Run the independent
   installed read against synthetic HTTPS and verify Chrome remains open.
5. Document normal Chrome permission, the required native website read after attach,
   runtime-only installation without regeneration, and rollback. Completion requires
   passing focused and relevant regression tests, reviewable commits and no live
   account access.

Attachment milestone evidence: independent installed-wheel baseline at `8279e51`
failed because `attach` did not exist. The unchanged independent tests in `36e3222`
pass after implementation. The affected runtime, authentication and installed
attachment suite passes all 134 cases. It covers Chrome's actual UUID socket in a
fresh synthetic profile; a focused test covers Chrome's bare consent socket path.
The normal user's Chrome consent dialog and real accounts remain untested. No
browser launch, profile-copy, live-account read, private-client regeneration or
push is part of this milestone.

### Allow time for Chrome's attachment permission

A normal Chrome connection can wait for a new human approval on each attachment.
Give that approval a dedicated 120-second timeout while preserving the existing
20-second browser launch timeout. A Playwright connection timeout must tell the
caller to click **Allow** in Chrome's remote debugging permission prompt and retry.
Prove the timeout message and detach-only cleanup with a simulated timeout, then
rerun the runtime, authentication and installed attachment checks. No live Chrome
or account access is needed for this change.

Permission-timeout evidence: the new simulated Playwright timeout test first failed
because callers received only a generic connection error. After the fix, all 135
runtime, authentication and installed attachment cases pass. The dedicated timeout
is 120 seconds, the existing launch timeout remains 20 seconds, and the regression
checks that timeout diagnostics reveal no connection details or close user resources.

## Read through an existing application's own request

1. Add an independent installed-wheel acceptance test and retain its failing result
   before changing production code. The local application chooses its own profile
   and supplies changing backend records and request receipts.
2. Add opt-in `BrowserLoginTransport.attach(..., read_from_page=True)`. Observe
   the selected tab before navigating its current HTTPS document with GET. Match
   the generated parameterless GraphQL query's endpoint, method and complete JSON
   body, then return only a bounded successful fresh network response. Keep direct
   fetch and normal attachment behavior unchanged.
3. Package the transport helper into every generated runtime. Test focused runtime
   safeguards and installed-wheel behavior, run contributor checks and the relevant
   regression suite, and document recovery and refresh limitations.

Completion requires current backend values on two successive generated calls,
no generated fetch or credential copying, preservation of the selected tab and
profile, rejection of mismatched/cached/failed responses and clear read-only errors.
The application owns refresh traffic and profile selection. This mode does not
claim that refreshing an arbitrary website has no side effects.


Implementation evidence: the independent installed test failed first on missing
`read_from_page`, then passed unchanged. Focused runtime, authentication, generation
and installed acceptance checks passed (153 tests before the additional size,
timeout and operation-name routing checks). Final runtime coverage also checks that
base-endpoint attachment permits only the generated operation-name routing value,
while the application response must match the complete generated URL. New packages
include `native_page_read.py`; existing clients can update the shared runtime files
without regenerating their captured operations or models.


A separate cache-revalidation follow-up rejects HTTP 304 status metadata even when
Chrome presents its cached body with status 200. Its targeted regression failed
first (304 did not raise), then passed after subscribing to response status details.
Reads with response status details wait for those details before returning data.

## Hand off an authenticated read from Chrome to Python

1. Use the open signed-in tab to observe one successful request for a specified
   parameterless GraphQL query. Match the selected document, endpoint, method
   and body before reading request headers. Detach before the generated read.
2. Keep the observed session headers in memory in a one-use Python HTTP
   transport. Restrict the outgoing method, destination and body to the captured
   query. Use default TLS verification. Return failures without a retry or
   automatic sign-in. Keep session values out of generated files and test logs.
3. Install a generated wheel and prove the transport still works after the test
   browser closes. Verify current backend records and reject out-of-scope calls
   before sending. Then run the installed client in the live signed-in session
   and compare all 125 ordered IDs against the saved baseline.

### Use the handoff from an installed client

1. Start from the independent installed-wheel test. Record the first failure
   against `f9aa385` before editing the runtime.
2. Let a caller select one generated parameterless GraphQL POST query and an
   existing signed-in Chrome profile. Use the same generated request builder for
   capture and execution. The caller supplies the endpoint, application URL and
   profile directory. Session values stay in memory, and Chrome can close once
   capture returns. Reuse the existing one-request Python transport and its
   endpoint, body, TLS, redirect and retry limits. Reject writes and downloads
   before attaching. Keep the existing temporary-browser and write behavior.
3. Route the installed CLI command through that Python entry point. Document
   installation, Chrome attachment permission, the three caller inputs,
   the operation result and how to recover after a failed or expired session.
4. Run the independent Docker tests against installed wheels. For Python and
   CLI, close Chrome after capture, change the synthetic backend, and compare
   the returned records and their order with one authenticated HTTP request.
   Run the full Docker suite and contributor checks before handoff. This
   milestone uses only synthetic data and leaves GitHub merge to the owner.

## Report Chrome command failures during an installed handoff

1. Simulate a failed browser control command through the generated handoff path
   and record the failing diagnostic. Verify that browser URLs and tokens are
   absent from the emitted error.
2. Preserve the failed command name and a fixed, safe reason through the
   Chrome adapter. The installed handoff reports this detail before any
   direct Python request when Chrome cannot supply the session.
3. Run the installed synthetic Chrome handoff tests, contributor standards
   and the full Docker suite before publishing. Verify the exact PR head.

## Carry API request headers from sign-in into saved GraphQL reads

1. Reproduce HTTP 403 in a synthetic HTTPS service with separate website and
   API origins. The signed-in landing page sends ordinary traffic to the
   recorded endpoint. The read view makes a different query during discovery.
   Run separate installed CLI and Python processes and record the baseline
   failure against the server's request log before changing the runtime.
2. During explicit login, observe supported headers on requests from the
   recorded website to the recorded API endpoint. Save the observed values
   with the origin-scoped cookies in the private profile. The browser closes
   after confirmation without opening the read view or waiting for its query.
3. Send the saved headers only to the recorded endpoint, preserving existing
   cookie scope, TLS verification, and redirect and retry restrictions. Accept
   older cookie-only profiles. When the API rejects authentication, tell the
   caller to run the installed login command.
4. Install a fresh wheel. Confirm each interface returns the current synthetic
   records after Chrome exits and sends exactly one authenticated HTTPS
   request. Check the server log for the method, endpoint, body and required
   headers. Run the standards checker, full Docker suite and live verification.

Baseline evidence at `e9ac1a4`: both installed interfaces sent one HTTPS
POST with an accepted session cookie. The fixture returned HTTP 403 and
recorded both required headers as absent. The browser capture returned HTTP
200 and installed login requested only the ordinary landing operation.

## Lead generated GraphQL instructions with saved-session reads

Render the saved-session example from the same command and argument definitions
used by the installed CLI. List the separate operation-name commands that
require an API URL and tell the reader where to find that endpoint. Keep the
runtime interfaces unchanged. Verify the rendered README for captured and
imported operations, compare it with installed help, and regenerate a wheel
from the private capture to check the guide against the real command names.

## Keep the saved-session workflow separate from explicit overrides

1. Export the browser's starting sign-in URL as capture metadata. Keep
   recording independent of that value and preserve prior manifest readers.
2. Have installed login save a private session for its recorded endpoint.
   Keep the header allowlist, origin checks and on-disk profile format.
3. Use the existing Chrome handoff code to decide whether an explicit
   attachment can run an operation. Keep its restrictions out of the
   normal login instructions and preserve error-before-network behavior.
4. Check capture and export, saved-session login, and the explicit override
   with the relevant unit and installed-wheel tests. Check the regenerated
   README against installed command help.

## Show the supported OpenAPI workflows in the usage guide

Distinguish the one-step login workflow from OpenAPI generation from a
manifest. Check that the generated OpenAPI README uses the recorded sign-in
address and that an installed CLI and Python client read through a saved
session after Chrome exits. Keep the available runtime modes unchanged.

## Use the same saved-session workflow for recorded REST and GraphQL reads

1. Reproduce the missing installed login and default read after generating an
   OpenAPI package from a browser discovery manifest. Verify the subsequent
   request against a synthetic HTTPS server.
2. Carry the recorded website and selected API address to generation for each
   backend. Keep upstream request builders and response types. Store sign-in
   state outside the package and keep credentials scoped to the recorded
   destination. A sign-in URL opens Chrome, while the API address is used by
   the direct read.
3. Verify the same installed login, argument-only CLI read and default Python
   read for recorded REST and GraphQL. Retain explicit address inputs for
   imports that have no recorded sign-in. Check older profiles and confirm
   invalid or expired sign-in tells the caller how to renew it.
4. Align the generated guides with the supported workflow. Run independent
   installed-wheel checks and the relevant synthetic and live verification
   before publishing.

The generated CLI and Python API retire the live-tab refresh option. Explicit
API address and credential inputs still work for callers that use their own
configuration. The direct read never opens or refreshes a browser.

## Make generated Python clients usable from an IDE

1. Generate OpenAPI and GraphQL packages and check that exported signatures
   communicate the accepted inputs, defaults, and return types.
2. Carry parameter descriptions into the generated method docstrings. Use
   the upstream definition or captured declaration as the source. Keep
   request serialization, sign-in and credential handling in their existing
   components.
3. Mark the installed wheels as typed and verify the installed package
   exposes the annotations and docstrings. Check that omitted arguments
   still behave differently from explicit null values.

Apply the signature and docstring audit against the actual PR base, including
the fixture and test functions. In each changed block, name inputs and results
for their role, separate preparation from actions and assertions, and document
constraints that the syntax does not convey. Check the generated interface and
the repository standards separately.
