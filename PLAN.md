# Product and implementation plan

Turn supported requests from a signed-in website into a standalone Python package
and CLI. Use the [README](README.md) examples as the acceptance target. A user should
be able to follow them with the generator, a website they can sign in to, and a
clean Python environment. The generator derives operation names and arguments from
saved evidence or supplied definitions. The generated package requires no
manual editing or agent-selected methods.

The current baseline supports [saved-session reads](README.md#use-a-saved-session-for-a-captured-read)
for supported browser-captured REST and GraphQL operations. Follow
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

## Plan the portable evidence handoff

Let a downstream user inspect, mock or generate a client from one reviewed
manifest, even when the browser session and original source files are gone.
Use the [current handoff](ARCHITECTURE.md#follow-a-request-from-the-browser-to-a-client)
as the compatibility baseline and the [proposed stages](ARCHITECTURE.md#design-the-consolidated-output)
as the implementation sequence. Keep private login and runtime authorization
in the current session workflow. These milestones describe future changes.

| Milestone | Component boundary | Acceptance check |
| --- | --- | --- |
| 1. Read private inputs | The capture and import readers turn authorized browser exchanges, local HAR, loaded scripts and supplied definitions into structural observations. | Use invented values in URLs, request and response bodies, and source strings. Check that persisted observations retain useful shapes and source locations without these values. A literal GraphQL query remains identifiable. A computed URL and an unassigned query remain unresolved. |
| 2. Combine evidence | Normalize source facts, group by service before HTTP inference, then combine definitions using the manifest merger. | Give two HTTPS origins the same method and path with different response fields. Both contracts must survive. Two records of the same exchange retain both source links. Disagreement about required fields remains visible. An ambiguous endpoint association never creates a callable operation. |
| 3. Review and publish | The publisher checks the complete proposed export and the manifest writer hashes approved content. | Insert distinct synthetic markers in every input class, including an imported schema description and a source filename. Verify that the manifest and extracted files contain none of them. A file with unresolved private content cannot replace the last approved output. A consumer can validate the approved hashes. |
| 4. Use the handoff independently | A reader selects one manifest service. Existing SDK generators and the installed runtime own the resulting clients. | In a fresh environment with external networking disabled, use only the manifest to produce independent REST and GraphQL projects and load each REST definition in a mock. Install a wheel. With Chrome closed, run Python and CLI reads against changed fixture data and check the current result and each exact authenticated request. Repeat with rejected authentication to verify explicit re-login. |

For each milestone, write the fixture's expected behavior before changing code.
Use the [component and integration tests](tests/README.md#component-and-integration-tests)
for capture, inference, manifest and pipeline coverage. Follow the
[independent acceptance process](tests/README.md#assign-independent-agents)
when generated behavior changes. Check the existing [cross-host installed reads](tests/README.md#verify-saved-rest-and-graphql-reads-across-hosts)
alongside the new acceptance cases. Record results and their limits in the PR.

### Keep adjacent regressions covered

- During schema discovery, recognize a late GraphQL endpoint after both
  headerless traffic and a full session-header store. Keep the header budget and
  origin scope. [PR #9](https://github.com/AlexMaskovyak/browser-sourced-api-client-generator/pull/9)
  describes the defect. [PR #45](https://github.com/AlexMaskovyak/browser-sourced-api-client-generator/pull/45)
  carries the fix against current `main`.
- With a saved capture from a separate GraphQL API origin and unusable REST
  evidence, generate the usable GraphQL service and report the blocked REST
  service. If the capture has only the blocked service, report failure and
  preserve the input. [PR #46](https://github.com/AlexMaskovyak/browser-sourced-api-client-generator/pull/46)
  ports these cases from [PR #13](https://github.com/AlexMaskovyak/browser-sourced-api-client-generator/pull/13),
  which also explores browser asset loading and installed reads across hosts.

Track these cases in their respective PRs. The portable handoff may depend on
them once they land. This documentation update makes no runtime changes.

## Verify current workflows

1. **Discovery and generation.** Verify the saved manifest identifies the website
   and observed operation. Build from that manifest in a separate directory. Check
   that equivalent input preserves stable operation names, documented arguments
   and package contents. For a published OpenAPI GET, expose required scalar path
   arguments only when discovery identifies the API base URL and the SDK's route
   and arguments match the definition.
2. **Installed behavior.** Build and install the wheel in a clean environment.
   Verify separate `login` and read commands. Complete login without visiting the
   recorded read view. After Chrome closes, run the CLI and Python in separate
   processes with Playwright startup blocked. Require the expected result and one
   matching authenticated request per process. Run the [tests with separate
   HTTPS hosts](tests/README.md#verify-saved-rest-and-graphql-reads-across-hosts).
   Verify that the API receives the shared session cookie and that the host-only
   cookie stays on the sign-in host. Verify the REST path and query values and
   both GraphQL application headers. Reject empty and dot path values before any
   request. Verify cookie renewal in a later process. Check missing data and
   expired sessions separately.
3. **Request routing and test diagnostics.** Keep the saved-session connection
   choice explicit in the GraphQL client. Verify that caller-managed connections
   still bypass the private profile and that discovery only accepts its fixed
   probes. Give fixture failures messages that identify the failed expectation.
4. **Developer interface and examples.** Follow the README and generated guide
   using the installed help and package. Verify typed signatures, documented
   parameters, response types where the definition supports them, and the
   installed `py.typed` marker. Review the complete diff against the merge target,
   including inherited changes from stacked branches. Check source, templates,
   fixtures and tests against the [contributor rules](AGENTS.md). Pass the
   OpenAPI path-matching patterns as defaults at the function boundary and
   document how an OpenAPI path parameter maps to a generated Python argument.
   Verify that default matching still exposes both installed REST interfaces.
5. **Regression and service verification.** Reproduce a confirmed product defect
   in a synthetic test before editing its implementation. Use the
   [independent acceptance checks](tests/README.md#acceptance-tests), run the
   standards checker and full relevant Docker suite, and report live service
   evidence separately from fixture results. Include tested commits and
   remaining limits in the review or handoff.
