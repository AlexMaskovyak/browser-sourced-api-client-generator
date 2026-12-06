# Product and implementation plan

Turn supported requests from a signed-in website into a standalone Python package
and CLI. Use the [README](README.md) examples as the acceptance target. A user should
be able to follow them with the generator, a website they can sign in to, and a
clean Python environment. The generator derives operation names and arguments from
saved evidence or supplied definitions. The generated package requires no
manual editing or agent-selected methods.

For this change, implement the same [saved-session read](README.md#use-a-saved-session-for-a-captured-read)
for browser-captured REST and GraphQL operations. Follow
[Architecture](ARCHITECTURE.md) for component ownership and
[the test guide](tests/README.md) for runnable checks.

## Workflows to support

| README workflow | Completion criterion |
| --- | --- |
| [Quick start](README.md#quick-start) | The generator creates a login-capable package before opening Chrome. When a dashboard makes a supported JSON read, infer its OpenAPI operation and expose it in Python and the CLI. Keep the starter package if login is interrupted or no supported operation is found. |
| [Record requests](README.md#record-requests-manually) and [generate from a manifest](README.md#generate-from-a-discovery-manifest) | Observe the operation during normal navigation. Keep the website sign-in address and selected API address with the saved discovery evidence. Normalize, select a service and build the package offline from the saved input. |
| [Use a saved session](README.md#use-a-saved-session-for-a-captured-read) | Run the installed client's `login` command, sign in, return to the signed-in site and confirm. The browser closes after saving the private session. Call the installed read with only its operation arguments. The CLI and Python both use the recorded API address and make a direct request after Chrome closes. |
| [Generate from OpenAPI](README.md#generate-directly-from-openapi) or [GraphQL operations](README.md#generate-from-graphql-operations) | Support supplied definitions. When they lack a recorded sign-in address, use caller-supplied connection settings as documented. Show the exact CLI command and Python method names in the generated README. |
| [Other installed workflows](README.md#using-generated-clients) | Keep documented pagination, linked HTML reads, explicit per-operation sign-in, confirmed writes and selected downloads working. Each keeps its documented inputs and request behavior. |

## Boundaries

- Discovery observes a manual website session. Automatic exploration follows its
  documented limits and never submits business writes. Keep sanitized evidence
  and inferred definitions identifiable so users can review what supports each operation.
- Generation reads local inputs and writes a package. Keep credentials, private
  profiles, and account records out of captures intended for export, packages,
  logs and committed fixtures. OpenAPI Python Client owns REST request building
  and response models. Schema-backed GraphQL uses Ariadne Codegen. Captures without
  a GraphQL schema use the operation's declared variables and supported response shapes.
- Installed login establishes the private session. It can finish from the signed-in
  site without opening the recorded view or waiting for its read.
- A saved-session read uses HTTPX and the recorded destination to send one direct
  HTTPS request with normal TLS verification. Playwright runs only during sign-in
  or an explicitly browser-backed workflow. Opening, attaching to, navigating or
  running a fetch in Chrome is outside this workflow. Follow no redirects and
  perform no automatic retries. Use saved cookies and headers only within their
  allowed scope. If the session is missing or rejected, tell the caller to run
  the installed `login` command.
- Keep explicit browser-backed commands and low-level attachment separate from
  saved-session reads. A borrowed browser remains under its owner's control.
  Business writes require explicit confirmation. An uncertain write requires
  checking the server before any retry. A documented download may make a
  separate request for the selected file.

## Lessons that affect implementation

- The login page and API can have different origins. An origin is a URL's
  scheme, host and port. Store the two addresses separately. Cookie matching
  follows cookie domain rules. API-specific headers
  may accompany requests only to their recorded HTTPS endpoint. An explicit
  endpoint or transport override keeps its own credentials.
- A cookie can be accepted while the API still requires session headers. Observe
  supported headers on ordinary API requests during login and save them with
  the scoped cookies.
  Keep older cookie-only profiles readable.
- Preserve the request details that the server observes. Use the selected REST
  operation's method, path and parameter names. For captured GraphQL, preserve the
  method, selected document, and recorded JSON fields and order where available.
  Use fresh caller arguments. An omitted argument and an explicit null can mean
  different things.
- A successful response can contain stale or wrong data. Change fixture records
  after generation and compare the returned values with the backend's current
  records and request log. For pagination, verify the ordered pages and each
  continuation cursor. For downloads, compare the bytes.

## Implement and verify

1. **Discovery and generation.** Verify the saved manifest identifies the website
   and observed operation. Build from that manifest in a separate directory. Check
   that equivalent input preserves stable operation names, documented arguments
   and package contents.
2. **Installed behavior.** Build and install the wheel in a clean environment.
   Verify separate `login` and read commands. Use disposable HTTPS fixtures for
   REST and GraphQL, including a separate API origin. Complete login without
   visiting the recorded read view. After Chrome closes, run the CLI and Python
   in separate processes with Playwright startup blocked. Require the expected
   result and one matching authenticated request per process. Verify cookie
   scope and response cookie renewal in a later process. Check missing data and expired sessions
   separately.
3. **Request routing and test diagnostics.** Keep the saved-session connection
   choice explicit in the GraphQL client. Verify that caller-managed connections
   still bypass the private profile and that discovery only accepts its fixed
   probes. Give fixture failures messages that identify the failed expectation.
4. **Developer interface and examples.** Follow the README and generated guide
   using the installed help and package. Verify typed signatures, documented
   parameters, response types where the definition supports them, and the
   installed `py.typed` marker. Review the complete diff against the merge target,
   including inherited changes from stacked branches. Check source, templates,
   fixtures and tests against the [contributor rules](AGENTS.md).
5. **Regression and service verification.** Reproduce a confirmed product defect
   in a synthetic test before editing its implementation. Use the
   [independent acceptance checks](tests/README.md#acceptance-tests), run the
   standards checker and full relevant Docker suite, and report live service
   evidence separately from fixture results. Include tested commits and
   remaining limits in the review or handoff.

## Verify saved GraphQL reads across sibling hosts

1. Extend the synthetic header-protected test to serve its sign-in app at
   `app.fixture.test` and its API at `api.fixture.test`. Docker maps both names
   to loopback, and the fixture certificate covers both. The app owns sign-in,
   the parent-domain session cookie and the host-only control cookie. The API
   owns current records and the request log used to verify the generated client.
2. Capture the operation in Chromium and install the generated wheel in a
   separate environment. Complete installed login without visiting the read
   view. Verify Chrome exits, block Playwright startup and change the API's
   records in memory. For each installed interface require one HTTPS POST with
   both recorded headers, the current session cookie, no app-only cookie and
   the fresh records in server order. Check the existing cookie and header
   scope tests alongside both installed cases.
3. Run those two cases through Docker for pull requests to `main`, merge queue
   candidates and pushes to `main`. Keep the contributor standards check on
   proposed changes. Use the same test command in CI and locally. A build,
   sign-in or assertion failure fails the job. To investigate, rerun the
   focused command and inspect the first failure before rerunning CI.
4. Run the full Docker suite and contributor checker before pushing. Verify
   both checks at the pull request head. Require the installed test on
   `main` once GitHub reports it on the pull request and preserve existing
   protection settings. The first push run follows the merge.

## Verify saved OpenAPI reads across sibling hosts

1. Reuse the two loopback HTTPS servers and the app's cookie setup. Publish an
   OpenAPI definition from the app that names the separate API and its path
   prefix. The API owns the ordered records and request log. Have the browser
   visit the records view to make a credentialed GET with path and query
   arguments, then record the definition before ending discovery.
2. Generate from the discovery manifest, build the wheel and install it in a
   clean environment. Run installed login with the recorded sign-in URL and
   confirm Chrome exits. Block Playwright startup before running the installed
   Python and CLI interfaces with new operation arguments and no URL flags.
   Require exactly one API GET in each case. Compare the host, path, decoded
   query, shared session cookie, absence of the app-only cookie, and current
   records in server order. Keep GraphQL's header checks on the GraphQL tests.
3. The published definition reaches generation, but the saved-session entry
   points reject operations with path parameters. Extend the generated
   interface for captured, published GETs with required scalar path
   parameters. OpenAPI Python Client still builds the URL, encodes the
   query and parses the response. Only expose a read when the generated
   method arguments can be matched to the definition. Reject empty and dot
   path segments before the HTTP client can normalize the URL. Keep the
   preceding checkout as the failing comparison and rerun both installed
   cases after the change.
4. Run both REST and both GraphQL cases in the existing required check.
   Preserve its name, triggers and branch protection. Run the focused tests,
   contributor checker and full Docker suite before pushing. Confirm both
   required checks pass on the final head of PR #43.
