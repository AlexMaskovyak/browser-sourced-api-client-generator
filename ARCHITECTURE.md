# How the generator is built

The tool collects a website's requests and operation documents and turns them into a standalone
Python client. For commands, start with the [README](README.md). This document
explains where the work happens in the code.

## Follow a request from the browser to a client

Suppose a page loads an item and its JavaScript contains a GraphQL query named
`GetItem`. The network request identifies the API that the page contacted. The
script can supply query text. A saved HTTP Archive (HAR) can supply the same
request from an earlier session. The generator can carry all three kinds of
evidence in one JSON file, the **discovery manifest**. A declaration found only
in a script needs an endpoint association before it can generate a method.

```mermaid
flowchart TD
    A["Browser request and response events"] --> B["Pair exchanges and redact sample values"]
    C["Existing HAR"] --> B
    D["Loaded scripts and forms during exploration"] --> E["Extract literal GraphQL documents and form declarations"]
    B --> F["Capture HAR, observed operations, inferred OpenAPI and reports"]
    E --> F
    F --> G["Build discovery manifest"]
    H["Local OpenAPI or GraphQL files"] --> I["Import definitions with endpoint and source"]
    G --> J["Read and validate input manifests"]
    I --> J
    J --> K["Merge matching services and evidence"]
    K --> L["Normalize definitions and assign readiness"]
    L --> M["Select one service"]
    M --> N["Generate Python project and generation.json"]
```

| Handoff | Owner and current behavior |
| --- | --- |
| Browser or HAR to evidence | [NetworkCapture](src/website_client/capture.py) pairs events by request ID. [Discovery](src/website_client/discovery.py) also reads HAR entries, removes sample values, infers HTTP shapes, retains recognized definitions and records omissions. |
| Frontend to evidence | [FrontendContracts](src/website_client/contracts.py) reads bounded same-origin scripts during [exploration](src/website_client/exploration.py). It parses selected literal GraphQL strings. Dynamic expressions and general REST calls in JavaScript have no equivalent extractor. Form declarations describe fields and actions. |
| Evidence to manifest | [Capture export](src/website_client/bundle_capture.py) embeds documents and reports, records hashes and associates observed operations with their endpoint. [Local import](src/website_client/pipeline.py) can also start a manifest from external definitions. |
| Manifests to combined contract | [Merge](src/website_client/discovery_manifest/merging.py) matches service IDs, checks endpoint and protocol, and combines source references. [Normalization](src/website_client/normalization.py) validates definitions and computes `ready`, `review_required` or `blocked` per service. Conflicting schemas of comparable authority can stop a merge. Unassigned documents remain available for explicit association. |
| Contract to client | [Generation dispatch](src/website_client/pipeline.py) selects one service and records source hashes in `generation.json`. OpenAPI goes to openapi-python-client. GraphQL uses Ariadne Codegen with a schema or the project's operation-document generator without one. The website owns the records returned at runtime. |

The diagram follows the portable `discover` / `import` path. The separate
`login` command publishes a login package before opening the browser. Its
capture path passes eligible, sanitized JSON reads to har2sdk and upgrades
the package when it can describe those reads. The portable discovery path
builds its own inferred OpenAPI in `Discovery.files`. See the
[login command](src/website_client/cli.py) and [login capture](src/website_client/login_capture.py).

## Design the consolidated output

Keep the versioned manifest as the downstream handoff. A build can already
read it on another machine without the original capture directory. To add another
evidence source, first convert its output into observations with a source and
endpoint when known. Then combine those observations and check every document
that will leave the capture environment. The [project comparison](docs/api-generator-research.md)
identifies candidate tools for these roles.

```mermaid
flowchart TD
    A["Private inputs from an authorized session: HAR, loaded scripts and definitions"] --> B["Read each source and remove private values"]
    B --> C["Normalize observations with source references"]
    C --> D["Combine evidence by service and operation"]
    D --> E["Review every export field for private data"]
    E -->|approved| F["Publish one versioned manifest"]
    E -->|unresolved| G["Hold output and identify the source field locally"]
    F --> H["Extract API definitions and coverage reports"]
    F --> I["Generate a selected Python client"]
```

This diagram proposes the following boundaries. Only the current behaviors
in the middle column are available today.

| Stage and owner | Available today | Proposed change and completion test |
| --- | --- | --- |
| Raw input, owned by the capture operator | Browser events are transient. An existing HAR is a local input. The capture directory contains a redacted HAR. | Keep raw files private to their owner and reference them locally only when needed to repeat processing. Check that downstream outputs can be rebuilt from approved evidence after raw inputs are removed. |
| Normalize, owned by each source reader | Network events become sanitized HAR and operation shapes. Script literals become GraphQL documents with source locations. | Give each proposed reader a common observation record for protocol, service when known, method or operation, source kind and source reference. A fixture with an unresolved script declaration must retain its origin and uncertainty. |
| Combine, owned by the manifest merger | Matching evidence can share source history. One service can acquire a schema from another manifest. Structural normalization runs **after** the merge today. | Group HTTP exchanges by origin before sending them to a converter. Within each service, correlate method, path, query arguments and observed response shape. Require two captures of one call to retain both sources, and identical paths on different origins to keep both response contracts. |
| Sanitize for export, owned by the publisher | Capture redacts traffic. Imports retain source text. Format validation checks structure and hashes. | Apply an export policy to every attachment, including examples, descriptions, URLs, frontend literals and diagnostics, before computing public hashes. Inject distinct synthetic private values into each input kind. Require their absence from every published byte, including embedded originals. Hold ambiguous documents for local review. |
| Publish, owned by the manifest writer and client generator | A manifest embeds evidence, definitions and service statuses. Generation creates one package per selected service. | Publish an approved manifest as the canonical output and derive per-service OpenAPI or GraphQL files and coverage reports from it. Test that a consumer starting with only that manifest can extract the definitions and generate a client offline. Compare an installed method's result with a changed record on a local fixture server. |

Capture redaction and export review serve different purposes. In an offline check
we placed a synthetic marker in the OpenAPI fixture's `info.description`.
After `import` the source document contained it. After `normalize` both the
source and normalized definitions contained it, and the service was `ready`.
The current status describes suitability for generation. A publisher therefore
needs an independent content check before distributing a manifest that contains
third-party definitions. If that check changes document bytes, derive new hashes
and references from the approved content before publication.

When a capture is incomplete, retain the omission counts and unresolved evidence.
If the merge rejects conflicting schemas, select the intended source or separate
the services, then rerun from the saved inputs. If export review fails in the
proposed design, correct the private input or exclude the affected document and
rebuild into a new destination. Keep the last approved manifest available. The
[offline workflow](docs/discovery-pipeline.md) shows today's commands and status
handling. The [manifest reference](docs/discovery-manifest-format.md) defines the
current downstream format.

### Reproduce the current handoff on local fixtures

With Docker running, execute these commands from the repository root. The first
builds a local test image and may download dependencies. The second starts a
disposable container with external networking disabled. It reads the repository's
sample inputs and writes generated files only inside the container.

```sh
docker build -t browser-evidence-architecture-review -f docker/Dockerfile .
docker run --rm --network none --init browser-evidence-architecture-review python -m pytest -q -p no:cacheprovider tests/capture tests/contracts tests/inference tests/integration/test_pipeline.py
```

At the reviewed revision, 140 tests passed. The [pipeline
tests](tests/integration/test_pipeline.py) check source hashes in a client built
from a manifest alone. They also check a frontend declaration that becomes
usable when explicitly associated with the captured GraphQL service. The
[merge tests](tests/contracts/test_manifest_validation_and_selection.py) cover
schema conflicts, unresolved operations and inferred definitions that require
review. If a check fails, inspect the first failing test and its input before
using the affected contract. The proposed export policy needs its own fixtures
when implemented.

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
