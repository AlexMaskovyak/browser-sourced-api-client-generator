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
| [Generate from OpenAPI](README.md#generate-directly-from-openapi) | Generate Python methods and CLI commands from a supplied REST definition. Preserve its methods, routes, inputs and response types. Use caller-supplied connection settings when the evidence lacks a recorded sign-in address. |
| [Generate from GraphQL operations](README.md#generate-from-graphql-operations) | Generate from supplied operation documents. Use the optional schema for validation and models. Document the generated method names, CLI commands and connection inputs. |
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
- A saved-session read uses a standard HTTP client to send one direct HTTPS request
  to the recorded API with normal TLS verification. Playwright runs only during sign-in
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

Start with REST over ordinary HTTP. Let a downstream user take one reviewed
manifest, extract the REST service's OpenAPI definition, and use that
definition with a standard HTTP client, a mock, or a generated Python package.
The user supplies endpoint inputs and runtime authorization separately.
The manifest also supports GraphQL operation documents and any available
schema. Use the [current handoff](ARCHITECTURE.md#follow-a-request-from-the-browser-to-a-client)
as the compatibility baseline and the [proposed stages](ARCHITECTURE.md#design-the-consolidated-output)
for the component boundaries.

### Deliver a REST read end to end

1. **Capture the request.** Use a local HTTPS website and API with disposable data.
   Capture a list read such as `GET /collections/demo/records?record_kind=active`.
   The capture must retain the method, route, path and query field names,
   status, media type and response shape. Inspect the browser's exchange
   and verify that the saved evidence omits its cookie and record values.
2. **Describe and publish the service.** Associate the exchange with the API's
   OpenAPI definition. For traffic-only inference, require a review before use.
   Keep the API base URL and sign-in URL separate. Export the approved
   definition and verify that a fresh consumer can extract it from the manifest
   without the original capture files. Load the extracted definition in an
   independent mock and check the route and response shape.
3. **Call the service.** Install the generated wheel in a clean environment.
   After login closes Chrome, run the Python method and CLI against a
   different collection or filter. Call the same route separately from a
   standard HTTP client using fixture authorization. Compare each result with
   the current backend record. Check one matching GET per caller, including
   the encoded path, exact query name and value, and cookie scope.
4. **Check failures.** An unknown collection returns the fixture's HTTP 404.
   Empty or dot path values fail before any generated request. An expired
   session asks the installed caller to sign in again. Check the request log
   for duplicate requests and credentials sent outside their allowed scope.

The existing [REST manifest test](tests/acceptance/message_site/test_manifest_saved_session.py)
and [cross-host installed reads](tests/README.md#verify-saved-rest-and-graphql-reads-across-hosts)
check the current capture, generation and installed-request behavior. Export
approval and an independent consumer of the approved OpenAPI definition need
new acceptance coverage.

### Extend coverage after the REST path

| Milestone | Component boundary | Acceptance check |
| --- | --- | --- |
| Preserve HTTP request and response details | Capture and import readers retain method, service address, path and query names, body and content types, response status and shapes, and safe source references. | Inject synthetic values in a URL, JSON body, headers and source strings. Retain the fields and structural information without retaining the values. Preserve an unresolved JavaScript URL with its source reference. |
| Combine evidence by service | Group evidence by service before running HTTP inference. The manifest merger retains the source of each observed or published contract. | Give two HTTPS origins the same method and path and different responses. Keep both definitions. Record disagreement about required fields. Preserve repeated source references without counting copies of the same exchange as independent evidence. |
| Review the entire export | The publisher checks filenames, reports, and all document content before the manifest writer hashes approved bytes. | Inject distinct fixture markers into captured requests, imported descriptions and filenames. Check the published manifest and extracted definitions for every marker. If a candidate fails review, keep the last approved output available. |
| Cover other supported calls | Existing generators and runtimes own request execution. Keep caller authorization outside the portable manifest. | Verify REST body serialization and write confirmation with a local record, and compare download bytes to the selected file. Verify that a supported GraphQL operation still generates and runs from its associated endpoint and document. Keep an unassigned operation visible and unavailable for generation. |

Write each fixture's expected result before changing code. Run the existing
[component and integration tests](tests/README.md#component-and-integration-tests)
and follow the [independent acceptance process](tests/README.md#assign-independent-agents)
for generated behavior. Report which parts passed against the controlled backend
and which still require verification.

### Verify a real service

Run these steps separately for each site the operator provides. Use the exact
generator revision under review and an account authorized to read the selected
records. Start with the [generator prerequisites](README.md#installation-and-prerequisites).
Keep the capture directory, installed client profile and request evidence local
and private. Share only sanitized results.

1. **Choose the read in the website.** In the site's ordinary UI, choose a
   read-only action that is safe to repeat. Record the selected inputs and
   expected fields and values privately. Use the same view for
   [manual discovery](README.md#record-requests-manually). The operator completes
   sign-in and MFA, then performs that read after capture starts. Confirm the
   request method, destination and read-only purpose from authorized observation.
   Use only observed or supplied contract details.
2. **Generate and install.** Use the [saved manifest workflow](README.md#generate-from-a-discovery-manifest)
   to inspect the service and choose the operation. Review any inferred OpenAPI
   before use. Build and install the generated package in a clean Python
   environment using its README. Save the tested generator revision and package
   digest with the private evidence. Stop if the capture cannot establish a
   supported read or its required inputs. Check that installed help offers
   separate login and a read that can run after Chrome closes.
3. **Compare both installed interfaces.** Run the installed client's documented
   `login` command. The operator signs in and completes MFA. After Chrome
   closes, run the Python method and CLI in separate processes with the same
   input. Compare both results with the current record in the authorized UI.
   Use an authorized service request log or a local trace limited to request
   metadata to verify the method, destination and absence of business writes.
   If no such evidence is available, leave request behavior unverified. Stop
   if a client opens Chrome again or any result, destination or request differs.
4. **Record the result.** Mark each target pending until the exact candidate
   completes these checks. Record the first failed or unavailable step and
   whether it concerns capture, generation, sign-in or an installed read.
   A failure blocks a support claim for that target and completion of the
   combined live acceptance requirement. Synthetic fixture results remain a
   separate record.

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
