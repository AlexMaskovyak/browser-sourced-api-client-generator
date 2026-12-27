# How the generator is built

The tool collects a website's requests and operation documents and turns them into a standalone
Python client. For commands, start with the [README](README.md). This document
explains where the work happens in the code.

## Follow a request from the browser to a client

A dashboard fetches a collection with an HTTP request. This example uses a synthetic API address.

```http
GET /collections/demo/records?record_kind=active HTTP/1.1
Host: api.example.test
Accept: application/json
```

Capture records the method, host, route, parameter names, status, media type and response shape. An HTTP Archive (HAR) stores the same kind of request and response evidence. A published OpenAPI document can describe the route as `/collections/{collection-id}/records` and define the path and query inputs. The **discovery manifest** is a JSON file that associates evidence and definitions with their API. The API still owns the records and checks authorization when a client sends a request.

```mermaid
flowchart TD
    Browser["Browser HTTP request and response events"] --> Pair["Pair exchanges by request ID"]
    Pair --> Capture["Redact values and record HTTP exchanges"]
    Har["Local HTTP archive"] --> Capture
    Capture --> Rest["Infer REST OpenAPI per origin"]
    Capture --> Gql["Identify supported GraphQL operations"]
    Scripts["Loaded scripts"] --> Gql
    Scripts --> Reports["Record source declarations and forms"]
    Forms["Page forms"] --> Reports
    Rest --> Manifest["Build the discovery manifest"]
    Gql --> Manifest
    Reports --> Manifest
    Definitions["Supplied OpenAPI or GraphQL definitions"] --> Import["Import definitions and associate the API"]
    Import --> Normalize["Validate and combine manifests"]
    Manifest --> Normalize
    Normalize --> Select["Select one service"]
    Select --> Package["Generate a Python package and CLI"]
```

### Collect the request evidence

[Network capture](src/website_client/capture.py) pairs browser events by request ID. [Discovery](src/website_client/discovery.py) reads those exchanges or a HAR, removes sample values, retains recognized definitions and reports omissions. It infers REST separately by origin, meaning the URL's scheme, host and port.

[Frontend inspection](src/website_client/contracts.py) records form declarations and supported literal GraphQL documents. Computed URLs and general JavaScript HTTP calls remain outside its coverage. [Local import](src/website_client/pipeline.py) reads supplied OpenAPI and GraphQL files.

### Associate evidence with a service

[Capture export](src/website_client/bundle_capture.py) stores documents, reports, endpoint associations and hashes. The [merger](src/website_client/discovery_manifest/merging.py) combines matching service evidence. [Normalization](src/website_client/normalization.py) validates definitions and assigns `ready`, `review_required` or `blocked`. A source-only operation with no confirmed endpoint stays unassigned.

### Generate a package and send a request

[Generation](src/website_client/pipeline.py) selects one service and reports source hashes in `generation.json`. OpenAPI Python Client owns REST serialization and response models. Ariadne Codegen owns schema-backed GraphQL generation. The project's operation-document generator handles supported GraphQL without a schema.

The installed runtime uses standard HTTP. On a [saved-session read](#saved-sessions-for-captured-reads), the installed `login` command saves private session state outside the package. Python and CLI send a direct HTTPS request after Chrome closes. The API returns the current response.

The diagram follows the portable `discover` and `import` workflows. The separate generator `login` workflow packages a login client before Chrome opens. Its [recorder](src/website_client/login_capture.py) uses har2sdk for OpenAPI inference from eligible dashboard reads. Portable discovery builds its own inferred OpenAPI in `Discovery.files`.

## Design the consolidated output

The current manifest embeds definitions for multiple services. The following design adds a publication step and separately usable files, starting with one REST service. Its approved OpenAPI file should be usable by a standard HTTP client, a mock or a client generator. A caller chooses the method and path from OpenAPI, supplies the path and query values, and provides runtime authorization separately. The manifest also carries supported GraphQL documents and available schemas. See the [plan's acceptance checks](PLAN.md#plan-the-portable-evidence-handoff).

```mermaid
flowchart TD
    Inputs["Authorized HTTP exchanges, scripts and definitions"] --> Read["Remove private values and keep safe source references"]
    Read --> Group["Group evidence by service and origin"]
    Group --> Rest["Describe REST methods, paths, inputs and responses"]
    Group --> Gql["Associate GraphQL documents with their endpoint"]
    Rest --> Review["Check all candidate export content"]
    Gql --> Review
    Review -->|approved| Manifest["Publish a manifest with approved files and coverage"]
    Review -->|unresolved| Hold["Keep the candidate private and retain the last approved export"]
    Manifest --> OpenApi["Extract OpenAPI for standard HTTP callers and mocks"]
    Manifest --> Package["Generate a client for a selected service"]
```

### Read private inputs and describe the exchange

The operator owns raw captures, scripts and supplied definitions. In the proposed design, each reader must remove private values before storing observations, temporary conversion inputs or diagnostics. Keep retained originals under the operator's control.

The reader records the API address, HTTP method, route, path and query names, request encoding, and available response variants by status and media type. A REST definition can use those fields directly. A GraphQL observation also has an operation document and fragments. A computed URL stays unresolved.

### Combine evidence by service

Discovery groups by origin before inferring REST shapes. The manifest merger combines source references and keeps published definitions, observed facts and inferred fields identifiable. Two origins that serve the same path stay separate. Report incompatible definitions and unassigned documents.

### Review, publish and use the result

The proposed publisher must check filenames, descriptions, source copies, examples, reports and structured fields. It keeps ambiguous content private and explains local failures without printing private values. The manifest writer hashes approved bytes and preserves the last approved export if publication fails.

The approved manifest supplies per-service definitions and a coverage report. A standard HTTP caller uses the extracted OpenAPI with its own connection settings. The existing generators produce Python and CLI commands. Keep runtime credentials outside the manifest.

Imported definitions retain source text, including descriptions and examples. A service marked `ready` can generate a client. Before sharing its files, the proposed publisher must also check that text for private values.

If the current merger rejects conflicting schemas, choose the intended source or separate the services, then rerun with the saved inputs. If the proposed publisher holds a candidate, correct or exclude the affected input and rebuild in a new destination. The [pipeline guide](docs/discovery-pipeline.md#handle-failure-and-restart) covers current commands and recovery. The [manifest format](docs/discovery-manifest-format.md) covers the file structure.

### Keep dependency versions in configuration

Declare Python dependencies in [`pyproject.toml`](pyproject.toml) and resolve their versions in [`poetry.lock`](poetry.lock). The dashboard inference converter uses its [npm declaration](src/website_client/har_backend/package.json) and [lockfile](src/website_client/har_backend/package-lock.json). A generated package declares its own runtime requirements in its package metadata. The design uses HTTP, OpenAPI and GraphQL contracts across component boundaries. Dependency selection and version resolution belong to the package tools.

### Reproduce the current handoff on local fixtures

Start Docker and run this command from the repository root. The first build may download dependencies. The tests use disposable credentials and records, disable external networking and write generated packages inside the container.

```sh
./scripts/test-docker.sh \
  tests/capture tests/contracts tests/inference tests/integration/test_pipeline.py \
  tests/acceptance/message_site/test_manifest_saved_session.py \
  tests/integration/test_public_auth_only_client.py::test_installed_openapi_read_uses_saved_cookie_at_sibling_host \
  tests/integration/test_public_auth_only_client.py::test_installed_read_uses_app_headers_observed_at_recorded_api_origin
```

Expect exit status zero. The REST cases install a wheel and check the client's Python and CLI results against fresh fixture records. The cross-host cases check the destination and authorization scope. The component and pipeline cases cover inference, service selection, portability and source hashes. If the build fails, check Docker and dependency access. If a test fails, read the first failing expectation and its fixture inputs. The [real-service acceptance procedure](PLAN.md#verify-a-real-service) checks each operator-provided site separately.

## Components

Paths below are relative to `src/website_client/`.

| Component | Responsibility |
| --- | --- |
| `cli.py`, `pipeline.py` | Parse commands and connect discovery, import, normalization and generation. |
| `browser.py` | Open a temporary browser through Playwright's Python API; close its session and profile. Playwright supplies the underlying browser driver. |
| `capture.py`, `discovery.py` | Collect browser requests or import HAR traffic; extract routes, sample shapes and encountered definitions. |
| `exploration.py`, `exploration_policy.py`, `contracts.py` | Walk pages and controls within explicit limits; classify requests and record declared forms and supported frontend operations. |
| `self_discovery.py` | Look for published API definitions and request GraphQL schema introspection where applicable. |
| `manifest_capture.py`, `discovery_manifest/` | Build discovery manifests from captured evidence and read, validate, write or merge manifests from other tools. |
| `normalization.py`, `definitions.py` | Normalize validated, immutable dataclasses; check API definitions and assigned operations, preserve unresolved evidence, and calculate which APIs can generate. |
| `operation_contracts.py`, `operation_requests.py` | Parse operation/variable contracts and preserve captured request methods and URL parameter conventions. |
| `operation_generation.py`, `operation_runtime.py` | Generate callable methods without a schema; send bounded requests and enforce variable constraints and write permission. |
| `generation.py`, `templates/` | Run the upstream code generators and package their output with endpoint commands and authentication support. |
| `public_generation.py`, `public_cli.py`, `public_runtime.py` | Map supported OpenAPI reads to saved-session methods and commands, then call the SDK with scoped session cookies. |
| `client_cli.py`, `session_http.py` | Supply the generated client's command interface and browser-authenticated HTTP transport. |

Project code is Python. Poetry manages dependencies and builds. Generated packages
have their own dependencies and can run independently of this repository.

`discovery_manifest/records.py` supplies immutable dataclasses throughout capture,
import, merging, normalization and generation. JSON is parsed or serialized at
input/output; standard OpenAPI and HAR documents keep their native formats.
Construction and replacement check field types and schema rules. Document hashes
and manifest references are also validated. Nested collections are tuples;
changes create new records rather than mutating producer data.

The document and service class methods convert string inputs to the enums stored by the records. Use `Manifest.create()` to assemble records and `Manifest.from_dict()` to validate decoded JSON. Each record's `to_dict()` returns the corresponding version 1 dictionary shape declared in `discovery_manifest/wire_format.py`. The JSON schema remains the authority for validation.

## HTTP discovery and supported API definitions

| API | Generation input | Upstream generator |
| --- | --- | --- |
| REST/HTTP | Published OpenAPI 3.0/3.1, or inferred OpenAPI accepted after review. | `openapi-python-client` |
| GraphQL | Named query/mutation documents; complete schema optional. | Operation-document client, or Ariadne Codegen when a schema is available. |

Both use the same manifest and commands. Other contract formats need additional
readers and generators. Observed routes and form fields alone may be insufficient
to generate a usable client.

During automatic exploration, request checks permit ordinary GET/HEAD, OPTIONS
and recognized GraphQL queries, subject to navigation and action checks. Unknown
POSTs and write methods are blocked; forms are inventoried without submission.
Consequently a REST search using POST can be missed. OpenAPI does not currently
control request authorization. This policy belongs to `exploration_policy.py`.

## Authentication and service changes

The website remains authoritative for authentication and business records. A
human signs in through a temporary browser. Discovery exports sanitized evidence.
For a generated application read the runtime saves the confirmed session in a
private profile tied to the website origin, outside the generated directory. The profile retains host-only cookies for that exact hostname
and domain cookies that apply to it, including a session issued by a parent domain.

Login starts with a valid OpenAPI document with empty paths. The same
`openapi-python-client` generation function handles that document and imported
definitions with endpoints. It owns the Python SDK. We add a browser login
command, package dependencies and the operation inventory before publishing the
directory. The launcher uses the packaged BrowserSession. Only the HTTPS origin
of the login URL is embedded. Publication finishes before the browser opens, so
an interrupted login can be retried from the generated directory.

After sign-in, `website-client login` takes a single snapshot of the confirmed
dashboard. The browser resolves ordinary anchor addresses, including relative
links. The page-link module selects the first eligible path within the login
origin. It supplies a GET operation with an HTML response to the same OpenAPI
generator used for login. The completed package replaces the original client in
the same directory after checking for local edits. When neither a link nor a supported JSON read is available, or sign-in is
interrupted, the original login client remains available. Only the generated client's explicit read sends a request to the
linked page, using a new browser session.

Discovery and client execution are separate sessions. A generated client's
`--login` operation opens a fresh browser. Its HTTPX adapter sends the typed
method's request through that session, scoped to the selected API origin and
method. Writes require explicit command confirmation. Redirects are not followed
and failed requests are not retried automatically. Additional session header names
are explicit command inputs. The adapter observes their values only for the API
origin and holds them in memory. A caller sharing an existing browser session can
supply the same bounded header selection without transferring browser ownership.
HTTP rejection diagnostics report status codes without response bodies or tokens.

Generated operation methods document the captured operation name, declared variable
types, omission behavior and mutation permission. The generator supplies these
from compiled contracts; it does not invent business descriptions from names.
Shared runtime docstrings explain HTTP client ownership and failure behavior.
Identical saved manifests and generator versions must produce identical output.

## Pair browser events during capture

The browser supplies a request ID for each network exchange. `NetworkCapture` uses it to pair requests, response metadata and completion events in memory. It limits pending requests and bytes. A failed body read keeps the endpoint metadata and counts the gap. Controlled exploration can defer body reads until the browser has delivered its queued events.

During sign-in, `LoginCapture` admits eligible same-origin GET requests. If a redirect reuses an ID for an excluded request, the listener discards its pending entry before a response can attach to it. At confirmation, it passes sanitized, successful JSON object responses to offline inference. With no eligible exchange, generation keeps the login client.

## One captured JSON read

The login milestone uses a fresh temporary browser. The recorder attaches before its first navigation. On confirmation it supplies sanitized, same-origin HTTP exchanges to har2sdk for offline inference. The publisher gives an eligible JSON GET to OpenAPI Python Client, which owns query serialization and response models. The public `Client` method calls that generated operation. Its CLI adapter selects the method from the command name. Endpoint flags supply only method arguments, including a query argument named `operation`. An interrupted login leaves the initial package available.

The installed read uses the [saved-session transport](#saved-sessions-for-captured-reads)
after Chrome closes. It bounds the decoded response size and removes the original
`Transfer-Encoding`, `Content-Encoding` and `Content-Length` headers before passing
the decoded body to the SDK.

## Failure and recovery

A valid manifest can contain blocked APIs. Normalization records their issues;
generation revalidates and requires one selected, usable API. Conflicting inputs
are rejected or leave that API blocked rather than silently choosing a contract.

Commands preserve existing output. On failure, inspect any newly created partial
output and retry with a new path. Browser cleanup runs on normal exit and
cancellation; forced termination can leave temporary profile files. For an
uncertain service write, check the service before retrying.

The shell sequences commands. Pipes carry complete JSON documents, so an upstream
failure after emitting valid JSON cannot undo downstream generation. Use staged
files and `&&` when each command must succeed before the next starts. Runnable
examples and recovery steps belong in the [pipeline guide](docs/discovery-pipeline.md).

Unit tests exercise parsing and policies. Docker installs the built wheel and
checks browser login, discovery and command chaining. The [installed read
tests](tests/README.md#verify-saved-rest-and-graphql-reads-across-hosts) verify
cookie scope and direct requests to a separate HTTPS API host. Compatibility
with a real service requires its own verification.

## Bounded pagination after login

Normal login may follow one Next control after the user confirms sign-in. The website owns the outgoing continuation request and its cursor. Eligibility comes only from sanitized successful JSON evidence containing a list and a string continuation field. Multiple possible collections or controls cause no action.

During the click, browser request interception admits one same-origin GET to the observed collection with one continuation query argument. It blocks repeated requests, redirect destinations and other HTTP traffic before send. Worker and popup HTTP traffic is blocked through context routing. New WebSockets remain disconnected, and an observed existing socket or page worker prevents the click. Capture continues to redact values before offline inference.

Ordinary sign-in keeps service workers enabled. Only an eligible single-frame dashboard in a single-tab context receives a restrictive `worker-src` browser policy before the click. A fixed safety script runs in an isolated browser execution world, checks native service-worker registrations and controller state, and declines pagination if either exists. It checks registrations again after applying the policy. This blocks later worker creation without replacing registration methods that sign-in scripts may already have retained. Live worker and socket state is rechecked after queued events drain and immediately before the click.

The policy covers HTTP traffic and the WebSocket behavior described above. WebTransport or WebRTC channels newly created by a handler are not covered by these request guards. A control's label and a successful read do not establish that arbitrary page code has no other effects. This is bounded pagination discovery, not a general browser isolation boundary. A blocked or unavailable Next preserves previously observed reads without retrying or exploring other controls.

## Planned public operation names and groups

- Identify a service by protocol and normalized endpoint. Identify a REST operation by verb and validated route template. For GraphQL, use operation kind, name and canonical document with its referenced fragments. Repeated observations add evidence to an operation. Conflicting contracts produce a reported exclusion.
- For inferred REST, use the verb and literal route segments. A path parameter becomes `by_<parameter>`. Thus `GET /message?message_id=m1` gives `get_message(message_id=...)`. Preserve wire argument names in the mapping. When available, use the authored OpenAPI operation ID or GraphQL operation name. Use the root field for a supported schema-only GraphQL operation.
- Generate one canonical service subclient from protocol, host, non-default port and endpoint path. Use the first declared OpenAPI tag as a group. For traffic-only REST, a shared literal collection path and its parameterized member path can establish a resource group. Otherwise keep the operation on the service. A unique public method also appears on the root client. Record page-to-method associations separately so a method used on two screens has one implementation.
- Normalize public names to snake case with the existing acronym and camel-case rules. Preserve existing public aliases and reserve lifecycle names. Prefix invalid leading digits, keywords and reserved names according to scope (`operation_`, `service_`, `group_`). Sort by canonical identity. For collisions within a scope, append the first eight hexadecimal characters of its SHA-256 identity digest and extend until unique. Omit ambiguous root aliases. CLI names follow the same mapping using hyphens and qualified command words. Use an explicit package name when provided, otherwise the normalized starting hostname plus `-client`.

## Rules for readable code and tests

Name intermediate values for what they contain. This excerpt from the
generated read-method renderer builds a list of docstring lines. The renderer
has already put the required parameters first in `required_first`. The
`operation` provides the API path and the Python return annotation.

```python
argument_help = [_render_argument_help(parameter) for parameter in required_first]
argument_section = ["", "Args:", *argument_help] if argument_help else []
return_section = ["", "Returns:", f"    The parsed response model ({operation.annotation})."]
docstring = [f"Read GET {operation.path} using the recorded API and private login profile.", *argument_section, *return_section]
```

`argument_help` contains one help entry per parameter. `argument_section` adds
the heading only when there are parameters to document. `return_section` names
the model the method returns. The final line puts those pieces in reading order.

## Synthetic payroll websites

Each local site owns a separate, disposable employee dataset. Browser pages fetch records through its REST or GraphQL API. The backend owns the ordered expenses, detail fields, paystub metadata and original PDF bytes. Tests read expected values from that state independently of what the website renders.

An authenticated employee reviews an expense before confirming it. The server authorizes the reviewed values for that session and permits one creation. The backend rejects missing, mismatched or consumed authorization. Restarting the site discards its records, credentials and authorizations.

REST serves a selected paystub directly. GraphQL resolves a selected paystub to a download URL; the browser then requests the PDF with its session. Browser tests compare the downloaded file with that paystub's stored bytes.

The standalone Docker launcher optionally adds an HTTP listener with `--http-port`. Both listeners use the same `PayrollSite` and request handler, so credentials, sessions and backend records have one owner. Compose publishes HTTP on localhost ports 18080 and 18081 for Chrome access without trusting a test certificate, alongside the existing HTTPS ports. Cookies retain `Secure`; Chrome permits them on `localhost`. Stopping the launcher closes both listeners. Tests that construct `PayrollSite` directly remain HTTPS-only.

## Captured GraphQL requests

When a site sends a named query without a published schema, capture saves the query text and removes comments. It omits documents that contain scalar literals, which can include private values. The compiler keeps the selected operation and its referenced fragments in their original order. When the whole document is eligible, it also keeps the original spacing and line endings.

The discovery report records which standard JSON fields the site used and their order. For example, a POST containing only `query` produces a client that sends only `query` for an empty call. If the caller supplies variables, the client adds `variables` with the caller’s values. Older reports use the default order of `operationName`, `query`, and `variables`.

Saved sanitized GraphQL POST bodies use compact UTF-8 JSON, matching ordinary browser `JSON.stringify` requests and the installed transport. Redaction still removes captured variable values, comments and extra fields. The saved body does not preserve arbitrary original JSON formatting.

The runtime validates these field names before sending the request. Schema-backed clients use Ariadne Codegen’s request builder.

## Browser-backed reads

For browser-login reads, the signed-in document supplies the request context. The transport first validates the actual frame origin against the approved application origin. It then executes a normal fetch from a browser-isolated world tied to that document, without using replaceable page globals or setting browser-managed headers. Cross-origin credentialed responses require the server's ordinary CORS permission. Content-security restrictions and redirects remain browser-enforced; a denial has no navigation or direct-HTTP fallback.

The transport uses known generated HTTP/GraphQL metadata before inspecting a body. Ordinary REST fields named `query` or `operationName` remain HTTP inputs. For GraphQL, it validates the selected parsed operation rather than treating every POST as a write; invalid, ambiguous or oversized GraphQL documents fail without a navigation fallback. Existing mutation confirmations remain in generated methods and CLI validation. One selected read consumes the existing request permission; a successful documented download query may permit its exact PDF GET. Request bytes, decoded response bytes and elapsed time remain bounded. Generated runtimes package the JavaScript source alongside Python, while upstream SDKs retain serialization and response models. Browser closure or document navigation aborts the read without retry, and a borrowed session remains owned by its caller.

Schema discovery runs after exploration replaces active application pages with a blank tab, stopping page timers and business actions. Its repository-only probe adapter uses the existing separate-target request mechanism for a selected definition GET or the fixed introspection POST. It checks the exact endpoint, method and body before sending. Generated packages do not contain this adapter, and a failed page read never selects it as a fallback.

## Existing Chrome attachment

Chrome remains the owner of its user-data directory, browser contexts, pages and
credentials. The caller explicitly supplies that directory and the HTTPS login
origin. The runtime reads only `DevToolsActivePort`, validates its port and browser
socket path, and connects on `127.0.0.1` without applying Playwright context defaults.
Exactly one existing page must match the login origin, including its effective
port. Missing or ambiguous pages fail without opening or navigating anything.

The attachment owns only its Playwright driver and page-specific protocol session.
It installs the existing network header observer before returning. The user then
performs the website's native read, allowing selected origin-scoped request headers
to be retained only in memory. No credential-store or page-storage extraction is
used. A generated read uses the existing document validation, isolated-world fetch,
CORS, redirect policy, byte limits and one-request permission. Attached writes fail
before the navigation-based write path. Cleanup detaches the page protocol session
and stops the local driver; it never closes the browser, context or page. Connection
failure and cancellation use that same cleanup path. Recovery requires correcting
Chrome permission or tab selection and making a new explicit attachment.

## Optional application-owned reads in an attached tab

`attach(..., read_from_page=True)` uses the already-open application view as the
request sender. The generated method still owns serialization and response models.
Chrome and the application own all authentication and selected-profile state. This
mode installs no authentication-header observer and never copies or supplies the
application's request headers.

Each parameterless GraphQL query installs a temporary network listener before a
GET navigation to the selected document's current HTTPS URL. It does not reload a
possibly POST-created document. Requests must belong to that main frame and its
new document, and match the generated endpoint, method and full JSON body. The
configured base endpoint may accept the generated `operationName` query parameter
only when it matches the JSON body; no other URL change is authorized. Response
capture waits for network completion and rejects redirects, service-worker or
browser-cache responses, failure status and oversized bytes. Earlier responses and
HTML or rendered page contents cannot supply a result. Cleanup removes the listener
without closing Chrome or changing profile selection. Failure never retries or
switches to a generated fetch.

A refresh can send other application requests and background traffic. This mode
observes that traffic without replaying, cancelling or changing it. It cannot make
an application refresh read-only or ensure that a site issues the desired query.
Use it only on a view whose ordinary refresh is appropriate. Wrong views time out
with an explicit no-match error; failed matching responses stop promptly. The
application must preserve the intended profile across GET navigation. Caller
arguments, mutations, downloads and cached-only views are outside this mode.

## Low-level browser attachment transport

`BrowserSessionHandoff.capture` attaches to the existing signed-in Chrome tab.
It observes a fresh, successful native request for one parameterless GraphQL
query and reads only that request's headers. It checks the exact HTTPS URL and
request body, then detaches from Chrome. In-memory session state includes the
cookie and application context from the matched request. The handoff never
writes that state to a generated package or session file.

The generated Python method sends its request through the returned HTTPX
transport. The transport uses Python HTTP with TLS verification and consumes
the handoff on the first matching request. A different URL or body is rejected.
The transport follows no redirects and permits no retry. A new capture is
required for another read or after the service expires the session.

This lower-level transport is available for callers that explicitly construct
and inject a transport. The generated CLI and default Python client use the
saved-session workflow below.

The Chrome connection maps failed control commands to fixed, safe reasons.
The installed handoff can report the command and reason before Python sends
the API request. It does not retain or print the underlying browser diagnostic.

## Saved sessions for captured reads

Browser discovery records the starting sign-in URL and the evidence used to
select an API. The installed client uses the sign-in URL to open Chrome and
the selected service address to send reads. These addresses can have different
hosts. Imports without a recorded sign-in URL take an explicit address and
runtime credentials.

For a published OpenAPI definition with a recorded API base URL, generation
can expose a GET that returns a JSON object. It looks for a single matching
SDK route and verifies that the SDK arguments map to the definition's scalar
query inputs and required scalar path inputs. OpenAPI Python Client builds the
path and query, encodes the values and parses the response. The saved-session
runtime rejects empty, `.` and `..` path values before sending a request.

During installed login, the website issues cookies. For saved GraphQL reads,
Chrome also observes supported application headers on ordinary requests to the
recorded endpoint. When the user confirms sign-in, the profile store saves the
scoped state atomically outside the package, keyed by the sign-in origin.
Chrome then closes.

The runtime uses HTTPX to send one verified HTTPS request without following
redirects or retrying. Its cookie jar checks host, path, Secure and expiration
rules. A shared parent-domain cookie can reach the API, while a host-only cookie
goes only to its issuing host. Saved GraphQL headers go only to the recorded
HTTPS endpoint. An explicit GraphQL endpoint or transport supplies its own
authorization.

The API owns the current records and decides whether the session is valid. A
successful read saves renewed cookies under the profile lock and preserves other
profile state. If the API rejects the session, the caller runs installed login
again.
