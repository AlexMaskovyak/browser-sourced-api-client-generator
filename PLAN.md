# Product and implementation plan

Turn supported requests from a signed-in website into a standalone Python package
and CLI. Use the [README](README.md) examples as the acceptance target. A user should
be able to follow them with the generator, a website they can sign in to, and a
clean Python environment. The generator derives operation names and arguments from
saved evidence or supplied definitions. The generated package requires no
manual editing or agent-selected methods.

The current baseline supports [saved-session reads](README.md#use-a-saved-session-for-a-captured-read) for supported browser-captured REST and GraphQL operations. Follow [Architecture](ARCHITECTURE.md) for component ownership and [the test guide](tests/README.md) for runnable checks.

## Review repository-wide contributor standards

Review all tracked files on `main` against [the contributor rules](AGENTS.md). Keep this work on a separate branch. The generator, its package templates and the synthetic test sites remain the sources for their current behavior. Use [the architecture guide](ARCHITECTURE.md) to trace browser observations through the manifest and into an installed client before editing across a boundary.

1. **Inventory.** List the tracked source, templates, test sites, tests, scripts, configuration and documentation. Check which files the changed-Python standards checker covers. Review annotations, parameter and result descriptions, keyword-only defaults, function structure and test diagnostics directly. Use generated output to review template behavior.
2. **Correct in focused passes.** Group changes by the component or test boundary they affect. Keep published commands, package layout, API arguments, capture and session behavior, and expected fixture requests compatible. Run focused tests and the standards checker before each commit. Compare affected files with open PRs [#45](https://github.com/AlexMaskovyak/browser-sourced-api-client-generator/pull/45) and [#46](https://github.com/AlexMaskovyak/browser-sourced-api-client-generator/pull/46) before editing their behavior. Keep proposed architecture and plan changes with [#42](https://github.com/AlexMaskovyak/browser-sourced-api-client-generator/pull/42).
3. **Verify and hand off.** Review the complete diff against `main` and compare affected generated signatures, command help and examples with installed output. Run the [full Docker suite](tests/README.md#component-and-integration-tests) and the [host Chrome sign-in checks](tests/README.md#check-the-sign-in-from-your-own-chrome-installation) against synthetic sites. Record the tested revision, results, overlap with open PRs and any deferred findings in the review. Leave merging to the maintainer.

### Rework the standards changes after review

Read every inline review against its original diff. Follow the same question through the rest of the changes. Explain concrete inputs, results and failure messages from the perspective of a caller or test reader. Remove changes that add labels or types without clarifying the behavior.

Explain REST and GraphQL through the same manifest fields. Check Python line length with the contributor checker. Keep Markdown paragraphs on a single source line so the viewer handles wrapping. Run the affected tests and contributor checks before each commit. Ask an independent reviewer to trace the workflow, check test assertions and follow the instructions from a clean environment. Run the complete synthetic suite at the proposed head and record the result in the draft before reporting review readiness.

## Workflows to support

- **Prepare a client during login.** The generator creates a login-capable package before opening Chrome. A supported dashboard JSON read produces an inferred OpenAPI operation, a Python method and a CLI command. Keep the starter package if login is interrupted or discovery finds no supported operation. [Quick start](README.md#quick-start).
- **Capture and generate offline.** Record an operation during normal navigation. Keep the sign-in address and selected API address with the saved evidence. Normalize the manifest, select a service, and build offline. [Record requests](README.md#record-requests-manually) and [generate from a manifest](README.md#generate-from-a-discovery-manifest).
- **Read with a saved session.** Run the installed client's `login` command. Sign in, return to the signed-in site and confirm. Chrome closes after saving the private session. Both interfaces then send a direct request to the recorded API. Supply only the operation arguments. [Use a saved session](README.md#use-a-saved-session-for-a-captured-read).
- **Generate from OpenAPI.** Preserve the supplied REST methods, routes, inputs and response types in the Python and CLI interfaces. Use caller-supplied connection settings when the evidence lacks a recorded sign-in address. [Generate from OpenAPI](README.md#generate-directly-from-openapi).
- **Generate from GraphQL operation documents.** Use an optional schema for stronger validation and models. Document the Python methods, CLI commands and connection inputs. [Generate from GraphQL operations](README.md#generate-from-graphql-operations).
- **Keep other installed workflows working.** Preserve the documented inputs and request behavior for pagination, linked HTML reads, per-operation sign-in, confirmed writes and selected downloads. [Other installed workflows](README.md#using-generated-clients).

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
- A saved-session read uses a standard HTTP client to send one direct HTTPS request to the recorded API with normal TLS verification. Playwright runs only during sign-in or an explicitly browser-backed workflow. Opening, attaching to, navigating or running a fetch in Chrome is outside this workflow. Follow no redirects and perform no automatic retries. Use saved cookies and headers only within their allowed scope. If the session is missing or rejected, tell the caller to run the installed `login` command.
- Keep explicit browser-backed commands and low-level attachment separate from
  saved-session reads. A borrowed browser remains under its owner's control.
  Business writes require explicit confirmation. An uncertain write requires
  checking the server before any retry. A documented download may make a
  separate request for the selected file.

## Keep schema discovery working when header storage fills

1. Replay synthetic browser request events to reproduce two failures. A late GraphQL request should be found after headerless requests from many origins and after the observer has stored headers for the maximum number of origins.
2. Keep candidate recognition independent of the in-memory session-header store in the discovery observer. Store allowed headers only for their own origin, and preserve the request filters, candidate limits and probe limits. If the store is full, a new origin can still supply a candidate. A probe may be rejected if the origin requires headers the observer could not retain.
3. Verify both regressions, existing observer and probe behavior, contributor standards and the full Docker suite before submitting for review. The change is complete when both late requests supply a candidate, headerless requests consume no slots, and headers remain bounded and origin-scoped. Keep each observer test focused on one action, with separate setup and assertions that identify whether discovery or header storage failed.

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

Start with REST over ordinary HTTP. Let a downstream user take one reviewed manifest, extract the REST service's OpenAPI definition, and use that definition with a standard HTTP client, a mock, or a generated Python package. The user supplies endpoint inputs and runtime authorization separately. The manifest also supports GraphQL operation documents and any available schema. Use the [current handoff](ARCHITECTURE.md#follow-a-request-from-the-browser-to-a-client) as the compatibility baseline and the [proposed stages](ARCHITECTURE.md#design-the-consolidated-output) for the component boundaries.

### Deliver a REST read end to end

1. **Capture the request.** Use a local HTTPS website and API with disposable data. Capture a list read such as `GET /collections/demo/records?record_kind=active`. The capture must retain the method, route, path and query field names, status, media type and response shape. Inspect the browser's exchange and verify that the saved evidence omits its cookie and record values.
2. **Describe and publish the service.** Associate the exchange with the API's OpenAPI definition. For traffic-only inference, require a review before use. Keep the API base URL and sign-in URL separate. Export the approved definition and verify that a fresh consumer can extract it from the manifest without the original capture files. Load the extracted definition in an independent mock and check the route and response shape.
3. **Call the service.** Install the generated wheel in a clean environment. After login closes Chrome, run the Python method and CLI against a different collection or filter. Call the same route separately from a standard HTTP client using fixture authorization. Compare each result with the current backend record. Check one matching GET per caller, including the encoded path, exact query name and value, and cookie scope.
4. **Check failures.** An unknown collection returns the fixture's HTTP 404. Empty or dot path values fail before any generated request. An expired session asks the installed caller to sign in again. Check the request log for duplicate requests and credentials sent outside their allowed scope.

The existing [REST manifest test](tests/acceptance/message_site/test_manifest_saved_session.py) and [cross-host installed reads](tests/README.md#verify-saved-rest-and-graphql-reads-across-hosts) check the current capture, generation and installed-request behavior. Export approval and an independent consumer of the approved OpenAPI definition need new acceptance coverage.

### Extend coverage after the REST path

1. **Preserve HTTP request and response details.** Capture and import readers keep the method, API address, path and query names, body shape, content types, response statuses and safe source references. Inject synthetic values in a URL, JSON body, headers and source strings. Check that the fields and shapes survive while private values are absent. Keep an unresolved JavaScript URL with its source reference.
2. **Combine evidence by service.** Discovery groups evidence by service before HTTP inference. The manifest merger retains the source of each observed or published contract. Give two HTTPS origins the same method and path and different responses. Require each origin to retain its own response definition. In a separate case, give one service two sources that disagree about a required field and verify the disagreement remains visible. Preserve repeated source references and count copies of one exchange as one observation.
3. **Review the entire export.** The publisher checks filenames, reports and document content before the manifest writer hashes approved bytes. Inject distinct fixture markers into requests, imported descriptions and filenames. Require zero occurrences of those markers in the published manifest and every extracted file. Verify that a failed review leaves the last approved output available.
4. **Cover other supported calls.** The existing generators and runtimes execute requests. Keep caller authorization outside the portable manifest. Verify REST body serialization and write confirmation on a local record. Compare downloaded bytes to the selected file. Check that a supported GraphQL operation generates and runs from its associated endpoint and document. An unassigned operation must remain visible and unavailable for generation.

Write each fixture's expected result before changing code. Run the existing [component and integration tests](tests/README.md#component-and-integration-tests) and follow the [independent acceptance process](tests/README.md#assign-independent-agents) for generated behavior. Report which parts passed against the controlled backend and which still require verification.

### Verify a real service

Run these steps separately for each site the operator provides. Use the exact generator revision under review and an account authorized to read the selected records. Start with the [generator prerequisites](README.md#installation-and-prerequisites). Keep the capture directory, installed client profile and request evidence local and private. Share only sanitized results.

1. **Choose the read in the website.** In the site's ordinary UI, choose a read-only action that is safe to repeat. Record the selected inputs and expected fields and values privately. Use the same view for [manual discovery](README.md#record-requests-manually). The operator completes sign-in and MFA, then performs that read after capture starts. Confirm the request method, destination and read-only purpose from authorized observation. Use only observed or supplied contract details.
2. **Generate and install.** Use the [saved manifest workflow](README.md#generate-from-a-discovery-manifest) to inspect the service and choose the operation. Review any inferred OpenAPI before use. Build and install the generated package in a clean Python environment using its README. Save the tested generator revision and package digest with the private evidence. Stop if the capture cannot establish a supported read or its required inputs. Check that installed help offers separate login and a read that can run after Chrome closes.
3. **Compare both installed interfaces.** Run the installed client's documented `login` command. The operator signs in and completes MFA. After Chrome closes, run the Python method and CLI in separate processes with the same input. Compare both results with the current record in the authorized UI. Use an authorized service log or local request trace to verify the method and destination. For GraphQL over POST, verify the selected operation is a query. Check an authoritative service audit record for business writes when the method and operation leave side effects uncertain. Record which checks the available evidence supports. Stop if a client opens Chrome again or any result, destination or request differs.
4. **Record the result.** Mark each target pending until the exact candidate completes these checks. Record the first failed or unavailable step and whether it concerns capture, generation, sign-in or an installed read. A failure blocks a support claim for that target and completion of the combined live acceptance requirement. Synthetic fixture results remain a separate record.

### Keep adjacent regressions covered

- During schema discovery, recognize a late GraphQL endpoint after both headerless traffic and a full session-header store. Keep the header budget and origin scope. [PR #9](https://github.com/AlexMaskovyak/browser-sourced-api-client-generator/pull/9) describes the defect. [PR #45](https://github.com/AlexMaskovyak/browser-sourced-api-client-generator/pull/45) merged the fix.
- With a saved capture from a separate GraphQL API origin and unusable REST evidence, generate the usable GraphQL service and report the blocked REST service. If the capture has only the blocked service, report failure and preserve the input. [PR #46](https://github.com/AlexMaskovyak/browser-sourced-api-client-generator/pull/46) merged coverage for these cases from [PR #13](https://github.com/AlexMaskovyak/browser-sourced-api-client-generator/pull/13), which also explores browser asset loading and installed reads across hosts.

Include both regression cases when changing discovery or service selection.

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

## Verify generation when a saved API definition is invalid

1. Import a synthetic HTTP archive that records a named GraphQL query on an API host but has no response. Discovery supplies the operation document and its endpoint. The archive uses a reserved `.test` address.
2. Save a manifest that combines this discovery evidence with an inferred OpenAPI definition that omits a required path parameter. Normalization checks each service independently. Generation selects a usable service and publishes a package with a report that identifies the selected service and blocked services.
3. Check that the GraphQL package includes the recorded query and that the report names its endpoint and the blocked REST service. With only the invalid REST definition, check that generation exits with status 1, leaves the manifest intact, and creates no package.
4. Combine a published OpenAPI definition with a GraphQL query that selects a field absent from its schema. Check that generation selects the REST service, publishes its operations and definition, and reports the GraphQL service as blocked. Run both blocked-only cases and verify exit status 1, an unchanged input, and no published package. Run the manifest recovery tests, contributor standards check, and complete Docker suite before handoff.

## Record each submitter's form encoding

During bounded exploration, inspect form declarations without submitting them. In `exploration.json`, each submitter keeps its action and method and gains an effective `enctype`. Use the submitter's explicit encoding when present, otherwise inherit the form's encoding. Apply HTML defaults for missing form encodings and invalid encodings. Preserve field constraints, inspection limits and the existing manifest format. Omit field values, selected options and hidden tokens.

1. Reproduce the missing encoding on a synthetic multipart form with two submitters before changing inspection.
2. Normalize declared encoding keywords using HTML defaults. Distinguish an absent override from an empty one. Document the inventory and leave navigation and request policy unchanged.
3. Check inherited multipart, overridden plain text, URL-encoded defaults, action and method overrides, required PDF uploads and field constraints. Verify zero submissions, unchanged backend writes and no seeded values in output. Run discovery and manifest tests, contributor checks and the Docker suite. Review the full diff independently.
