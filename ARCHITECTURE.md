# How the generator is built

The tool collects a website's requests and operation documents and turns them into a standalone
Python client. For commands, start with the [README](README.md). This document
explains where the work happens in the code.

## Data flow

```text
Temporary browser session ─┐
Existing HAR file ─────────┼─> discovery manifest JSON
External API definitions ─┘             |
                                   normalize
                                       |
                              select one API
                                       |
                                    generate
                                       |
                            standalone Python client
```

The manifest is the saved handoff between discovery and generation. It contains
operation documents, optional definitions, supporting reports, endpoint associations
and content hashes.
Later steps can run from that file alone, without the browser or original capture
directory. Its [format reference](docs/discovery-manifest-format.md) defines the
versioned JSON contract.

## Components

Paths below are relative to `src/website_client/`.

| Component | Responsibility |
| --- | --- |
| `cli.py`, `pipeline.py` | Parse commands and connect discovery, import, normalization and generation. |
| `browser.py` | Open a temporary browser through Playwright's Python API; close its session and profile. Playwright supplies the underlying browser driver. |
| `capture.py`, `discovery.py` | Collect browser requests or import HAR traffic; extract routes, sample shapes and encountered definitions. |
| `exploration.py`, `exploration_policy.py`, `contracts.py` | Walk pages and controls within explicit limits; classify requests and record declared forms and supported frontend operations. |
| `self_discovery.py` | Look for published API definitions and request GraphQL schema introspection where applicable. |
| `bundle_capture.py`, `discovery_manifest/` | Build the manifest; validate its version, hashes and references; read/write files and streams; combine producer inputs. |
| `normalization.py`, `definitions.py` | Normalize validated, immutable dataclasses; check API definitions and assigned operations, preserve unresolved evidence, and calculate which APIs can generate. |
| `operation_contracts.py`, `operation_requests.py` | Parse operation/variable contracts and preserve captured request methods and URL parameter conventions. |
| `operation_generation.py`, `operation_runtime.py` | Generate callable methods without a schema; send bounded requests and enforce variable constraints and write permission. |
| `generation.py`, `templates/` | Run the upstream code generators and package their output with endpoint commands and authentication support. |
| `client_cli.py`, `session_http.py` | Supply the generated client's command interface and browser-authenticated HTTP transport. |

Project code is Python. Poetry manages dependencies and builds. Generated packages
have their own dependencies and can run independently of this repository.

`discovery_manifest/records.py` supplies immutable dataclasses throughout capture,
import, merging, normalization and generation. JSON is parsed or serialized at
input/output; standard OpenAPI and HAR documents keep their native formats.
Construction and replacement check field types and schema rules. Document hashes
and manifest references are also validated. Nested collections are tuples;
changes create new records rather than mutating producer data.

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

The website owns account records and session validity. The local runtime profile holds only the selected origin's authorization from the user's explicit sign-in. It lives outside the package. A new consumer process opens a Playwright API request context using that profile. Playwright supplies decoded response bytes. The shared HTTP response builder removes transfer encoding, content encoding and the original wire length before handing those bytes to the SDK. The transport restricts the destination, applies TLS verification, and serializes updates to the local session state. An authentication rejection ends the call. The caller signs in again explicitly.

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
checks browser login, discovery, command chaining and both generated client types
against a local HTTPS fixture. Compatibility with a real service requires its
own verification.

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

Follow the [contributor standards](AGENTS.md) when you change a pipeline stage. Use named steps when one stage filters data and another transforms it. In this standalone example, each input record has a method, a path and an integer HTTP status. The function returns each successful GET path once, in a stable order.

```python
def successful_get_paths(exchanges):
    """Return the unique paths of successful GET requests in sorted order."""
    reads = (exchange for exchange in exchanges if exchange["method"] == "GET")
    successful_paths = (
        read["path"] for read in reads if _is_successful_status(read["status"])
    )
    return sorted(set(successful_paths))


def _is_successful_status(status):
    """Return whether the server reported a successful HTTP response."""
    return 200 <= status < 300
```

Both generators are consumed once. Sorting happens after the set removes duplicate paths. If a stage must record a separate reason for each rejected item, use an explicit loop so you can see where each decision takes effect.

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

## Saved request headers for captured reads

Browser discovery writes the starting sign-in URL into the report at export.
The recorder gets the API endpoint from the observed request. The website owns
the session, including the headers it sends during sign-in. During explicit
login, Chrome observes supported headers on ordinary requests from the
recorded website to the recorded API endpoint. It closes after the user
confirms sign-in.

Generation uses the sign-in URL for Chrome and the selected service address for
reads. The installed client looks up the profile by sign-in origin. Request
builders and response models remain owned by the selected SDK generator. The
runtime sends requests over HTTPS to the selected address, without redirect
or retry. Imports without browser sign-in provenance take an explicit address
and runtime credentials.

The saved-session runtime loads the profile into an HTTPX cookie jar and sends
the request directly. The jar checks host, path, Secure and expiration rules
and applies the server's cookie updates. A successful read saves the renewed
cookies under the existing profile lock, preserving other profile state.

The profile store writes the observed values and scoped cookies atomically,
outside the generated package. The read transport can use saved headers only
for the recorded HTTPS endpoint. Cookie domain matching remains independent of
header scope. A caller-provided endpoint or transport does not use the saved
headers. The API owns the current records and decides whether the session is
valid. Each read attempts the request once without following redirects. A
rejected or expired session requires another explicit login.

## Installed read test across hosts

Docker resolves `app.fixture.test` and `api.fixture.test` to container loopback.
The test creates a temporary certificate for both names. The app issues a session
cookie for their shared parent domain and a control cookie for the app host only.
The API records the actual request host, cookie scope, headers and result.

The test captures a GraphQL operation and installs the generated wheel. Installed
login saves a private profile from the app's landing request. Once Chrome exits,
the API replaces its records in memory and the test blocks Playwright startup.
Each installed caller must send one verified HTTPS request to the API and return
the current records in order. The API log identifies a request or authorization
failure. All server state and the private profile are disposable.

The OpenAPI case publishes the API's base URL from the app. The browser
records a normal GET on the sibling API and captures the published definition.
Generation matches that operation to the observed host and route. For a
published GET with scalar path and query parameters, the generated Python
and CLI methods pass the verified arguments to OpenAPI Python Client. Its
request builder formats the path and encodes the query. The client rejects
empty and dot path segments before they can change the intended route. The
saved-session transport applies the profile's cookies to the recorded API
host.

The REST test changes the collection ID, query value and records after login.
The API logs the actual URL, decoded query, cookie scope and status. The test
requires the same one-request and browser shutdown behavior as the GraphQL
case. REST authentication uses the session cookie. The two application
headers are required by the GraphQL fixture.
