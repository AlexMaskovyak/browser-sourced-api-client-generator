# Browser-Sourced API Client Generator

Generate a standalone Python client for the REST or GraphQL operations a website uses. This is
useful when you can access the website through a browser and want to call the same operations from a
script or terminal, even when the website publishes no API documentation.

The generator can observe a signed-in browser, look for published API definitions, or read an HTTP
Archive (HAR) exported from a browser's Network panel. It can also build clients directly from local
OpenAPI specifications and GraphQL operation documents. You can install and run the resulting
package independently of this repository.

On the sample message dashboard, the browser requests `GET /message?message_id=m1` and receives a
JSON object with an `id` and a `subject`. The generator describes that exchange in OpenAPI and turns
it into a reusable operation. With the sample client installed and signed in, these two calls fetch
message `m2` from the server.

**Python**

```python
from login_client import Client

message = Client().get_message(message_id="m2")
print(message.subject)
```

**Command line**

```sh
login-client get-message --message-id m2
```

With the sample site's initial data, Python prints `Second fixture message`. The command prints this JSON object.

```json
{"id": "m2", "subject": "Second fixture message"}
```

[Install the generator](#installation-and-prerequisites) · [Quick start](#quick-start) · [Discover operations](#discovery-workflows) · [Generate a client](#client-generation) · [Use a client](#using-generated-clients)

[Security and limits](#security-guarantees-and-limitations) · [Examples and verification](#examples-and-verification) · [Architecture](#architecture-and-project-structure) · [Development](#development-and-contribution)

## Installation and prerequisites

| What you need | When you need it |
| --- | --- |
| Python 3.11 or newer in the Python 3 series | To run the generator and install its clients. |
| [Poetry](https://python-poetry.org/docs/#installation) 2.2 or newer, below 3.0 | To install and run the generator from this checkout. You can install a generated client in its own Python environment. |
| Installed Chrome or Chromium, a desktop session and an interactive terminal | For browser discovery, initial dashboard login and generated commands that open a browser. Offline import and generation need no browser. |
| Node.js 20 or newer and npm | When `website-client login` infers OpenAPI from dashboard JSON reads. The first inference installs a pinned converter in the local cache and needs access to its npm dependencies. General discovery, HAR import, direct generation and installed clients need no separate Node.js installation. Playwright's Python package includes its own browser driver. |
| Docker | To run the disposable websites and browser acceptance tests in [Examples and verification](#examples-and-verification). An uncached image build needs network access. |

Clone the repository and enter it if you need a checkout.

```sh
git clone https://github.com/AlexMaskovyak/browser-sourced-api-client-generator.git
cd browser-sourced-api-client-generator
```

Install the generator from the checkout root, where its `pyproject.toml` lives.

```sh
poetry sync --only main
poetry run website-client --help
```

The first command installs the locked runtime dependencies into the checkout's `.venv/`. The second
prints the generator's commands. If installation fails, check `python3 --version` and `poetry
--version`, then resolve the reported dependency or interpreter error.

Chrome is the default. For a Chromium installation, add `--browser chromium` to the command that
opens the browser. If the browser is in an unusual location, pass an absolute executable path with
`--browser-path`. The one-step generator also accepts `WEBSITE_CLIENT_BROWSER_PATH` when you omit
that flag.

Run generator commands from the checkout root unless a step changes directories. Run generated
commands from the generated package's directory or with its environment active. Choose a new output
directory and create its parent first. Keep captures and generated clients out of Git. The checkout
ignores `captures/` and `generated/`.

## Quick start

Use `website-client login` for a signed-in dashboard that loads JSON data from the same HTTPS
origin. An origin is the URL's scheme, host and port. To capture several screens or target GraphQL,
see [Discovery workflows](#discovery-workflows).

1. **Generate the client.** From the generator checkout, run the following and enter the real HTTPS
   address where sign-in starts. These commands create a local package under `generated/`. Use a new
   name if `generated/my-login-client` already exists.

   ```sh
   mkdir -p generated
   printf 'Website sign-in URL: '
   read -r login_url
   poetry run website-client login --url "$login_url" --output generated/my-login-client
   ```

   The generator prints the location of a login-capable package before it opens Chrome. If you omit
   `--output`, it creates a new directory under `~/website-clients/`.

2. **Sign in and confirm the dashboard.** Enter your credentials and complete multi-factor
   authentication (MFA) in the browser. In the same tab, return to the requested site and wait until
   the intended dashboard displays its data. Then press **Enter** in the terminal. Recording starts
   before the browser first navigates, so it can observe the dashboard's first eligible JSON reads
   during sign-in. After confirmation the generator can try one guarded pagination action and select
   one eligible dashboard link. It closes the browser and prints JSON with `operations` and
   `linkedPath`.

3. **Install the generated package.** From the checkout root, enter the directory created in step 1.
   Run these commands in a macOS or Linux shell.

   ```sh
   cd generated/my-login-client
   python3 -m venv .venv
   . .venv/bin/activate
   python -m pip install -r requirements.txt
   login-client --help
   ```

   If the package lists only `login`, skip the read in step 5. A successful run can return an empty
   `operations` list and a null `linkedPath`. The login command still works. If sign-in was
   interrupted, install the initial package and retry authentication in step 4. To capture
   operations again, rerun the **generator** from the checkout root with a new output directory.

4. **Sign in with the installed client.** If the dashboard generation produced JSON methods, the
   generator has already saved its confirmed session on this machine. To verify the installed login
   command or renew that session, run the command below. In the new browser, sign in, wait for the
   dashboard and press **Enter**. Pass the original sign-in address again because the package saves
   only its origin. If the origin itself opens the sign-in page, you can omit `--url`. The source
   directory also includes `python3 client.py login`.

   ```sh
   login-client login --url "$login_url"
   ```

   Expect `{"authentication": "user-confirmed", "sessionClosed": true}`. This records your
   confirmation. For a client with a read operation, the next step checks that the endpoint accepts
   your session.

5. **Call an operation.** Open the generated README for that site's Python calls and arguments. Run
   `login-client --help` to find the CLI command, then run it with `--help` to list its flags. For
   the message dashboard, run the [Python or CLI call above](#browser-sourced-api-client-generator)
   with `m2`. A successful call returns the current message from the server. For a package that has
   only `read_linked_page` plus login, follow [Read a linked HTML page](#read-a-linked-html-page)
   instead. If a JSON read reports `authentication_required`, confirm that you selected the intended
   profile and repeat step 4 before retrying the read. Run `deactivate` or open a new terminal
   before returning to generator commands.

## Discovery workflows

Use `website-client discover` to save API traffic and definitions for later
generation. REST and GraphQL have supported generation paths. SOAP/WSDL,
gRPC/protobuf and other custom RPC definitions need another client generator. Run these commands
from the generator repository root. For browser
examples, replace `https://app.example.com` with your HTTPS sign-in address.
Choose a new output directory for each run.

| Mode | Choose it when | Requests after sign-in | How it ends |
| --- | --- | --- | --- |
| Manual | You know which screens or actions make the requests you need. | The recorder watches traffic from your reload and clicks. | Press **Enter** a second time to save and close. |
| Automatic (`--auto`) | One page gives you a starting point and you want published API definitions. | The browser reloads that page. The generator then sends schema probes. | Saves and closes after observation and probing. |
| Exploratory (`--explore`) | Requests appear across linked pages, menus, tabs or dialogs. | The browser follows eligible links and clicks eligible controls. The generator then sends schema probes. | Saves and closes after the bounded walk and probing. |
| Offline HAR (`--har`) | You already have a browser network recording. | No browser or service requests. | Saves after analyzing the file. |

### Record requests manually

```sh
mkdir -p captures
poetry run website-client discover --url https://app.example.com --output ./captures/manual
```

1. Sign in in the temporary browser, complete any verification codes and return to
   the requested website. Press **Enter** in the terminal to start recording.
2. Wait for the capture prompt, then reload the page to record requests made on
   load. Open the screens you want to capture in that same tab. For example, open
   **Expenses**, then select an expense to record an eligible list and detail read.
3. Press **Enter** again to finish capture, save the files and close the browser.
   Open `captures/manual/discovery.json` to see which requests it found.

Manual recording accepts eligible Fetch, XHR and document requests from the
requested website's origin in the tab it opened. The destination of a request
can be a separate API origin. The recorder observes traffic passively and never
replays business requests. Your clicks are live. Clicking **Submit** on a real
expense form can create an expense.

To collect a published definition, open its known URL while recording and return
to the starting site before any further actions you want captured. The recorder
only sees requests within its capture scope. You can also import a HAR containing
the definition response.

### Find schemas automatically

```sh
mkdir -p captures
poetry run website-client discover --url https://app.example.com --auto --output ./captures/auto
```

1. Sign in in the temporary browser, complete verification codes and open the
   application page you use. Press **Enter** in the terminal.
2. Leave the browser alone. The command records traffic during the reload and
   for five seconds after the page's initial HTML loads, by default. It then
   looks for definition links and GraphQL endpoints. The reload runs the page's
   normal scripts.
3. Open `captures/auto/self-discovery.json` after the browser closes. Check for
   definitions found, redirects, authorization failures, missing or invalid
   definitions and candidates left unprobed.

The generator sends schema GET requests and GraphQL introspection queries.
Introspection asks the service to describe its types and fields. The generator
checks at most 200 page links and probes at most 12 distinct candidates by
default across all probe types. It tries explicit and observed GraphQL endpoints
first, then eligible schema links and common paths. Common OpenAPI paths include
`/openapi.json`, `/openapi.yaml`, `/api/openapi.json`, `/v3/api-docs`,
`/.well-known/openapi.json` and `/swagger.json`.

If observation misses your GraphQL endpoint, take the endpoint from service
documentation or a prior capture. Replace both example addresses in this command.

```sh
poetry run website-client discover --url https://app.example.com --auto \
  --graphql-endpoint https://api.example.com/graphql --max-probes 8 \
  --observe-seconds 10 --output ./captures/auto-graphql
```

OpenAPI links and common paths stay on the website origin. GraphQL targets can
be on a separate origin if explicitly supplied or observed in in-scope page
traffic. Probes borrow browser cookies under browser rules. Observed
`Authorization` and supported CSRF (cross-site request forgery) headers stay
in memory and are scoped to the probe target's origin. Each probe has a
30-second request timeout. Redirects are blocked and failed probes are not
retried.

OpenAPI probes accept valid 3.0 or 3.1 JSON or YAML. GraphQL definitions must be
valid complete introspection responses or schema definition language (SDL).
Services can hide their definitions, disable introspection or require other
headers or formats. Check the report, use the validated files for generation, or
record the workflows that were missed. The scan reloads one page, leaves its
controls alone and never replays captured business operations. It never invents
a GraphQL schema from examples. GraphQL generation still needs operation
documents.

### Explore linked pages and controls

```sh
mkdir -p captures
poetry run website-client discover --url https://app.example.com --explore --output ./captures/explore
```

1. Sign in in the temporary browser, complete verification codes and open the
   page where the walk should start. Press **Enter** in the terminal.
2. Leave the browser alone. The walk opens eligible same-origin links in
   breadth-first order, visiting nearer pages first. It tries supported
   navigation menus, tabs, pagination controls and form dialogs. After the walk
   it runs the schema probes described above.
3. Open `captures/explore/exploration.json` for attempted pages and controls,
   declared forms, blocked requests, inspection limits and unfinished work.
   Use `discovery.json` for observed requests and `self-discovery.json` for
   probe results.

The walk uses fixed rules and needs no language model, account for one or API
key. It may open **Add**, **New**, **Edit**, **Create** or **Upload** dialogs.
It leaves submit controls alone. Form declarations record the action, method, encoding, accepted upload types, named fields and constraints. Each entry in `submitters` records the effective `action`, `method` and `enctype`. A submit button inherits the form’s encoding unless it sets `formenctype`. A missing form encoding or an invalid encoding defaults to `application/x-www-form-urlencoded`. The report leaves out input contents, selections and hidden tokens.

The walk reads loaded same-origin scripts for literal `gql` or `graphql`
templates and supported `body` strings. Exportable named queries and mutations
can become operation documents. Inline literal values are excluded.
Computed and minified formats can be missed. Forms and frontend documents are
unexecuted declarations. Inspect them before using them, especially for writes.

Service workers are blocked for the browser context. After you sign in, the
explorer replaces the tab and guards traffic before starting its walk. The
guards block off-site document navigation, including document redirects off
site, and close popups. Routed WebSockets are not connected to a server.
Eligible GET, HEAD, OPTIONS and parseable GraphQL queries can pass. GraphQL
mutations, unrecognized POSTs, other write methods and recognized action paths
are blocked. Blocked requests can contribute inferred input shapes without
payload values. OpenAPI definitions do not give blocked requests an exemption.
An API search implemented as a REST POST can therefore be missed.

Each state has separate caps of 200 links, 200 controls and 30 forms inspected.
The report retains up to 100 forms across the walk and inspects up to 100 fields
per form. It inspects up to 30 frontend modules, at most 1 MiB each and 8 MiB
combined, and considers up to 100 literal document matches per module. A
bounded walk can miss custom widgets, popups, persisted GraphQL
operations and workflows that depend on service workers. A GET can still cause
server-side changes. A page visit or declaration cannot establish that a payment,
submission or approval occurred.

### Import a HAR offline

A HAR (HTTP Archive) is a browser network recording. Open the browser's
**Network** panel, reload the page, open the screens you need, then export the
log as a HAR. Save it as `session.har` in the repository root or substitute its
actual path. Use only traffic you are authorized to capture and keep the
original private.

```sh
mkdir -p captures
poetry run website-client discover --har ./session.har --output ./captures/imported
```

The import reads up to 32 MiB, preserves the original and opens no browser. It
analyzes the same kinds of evidence as manual recording, including formal
definitions already present in the responses. It cannot probe for missing
definitions. The sanitized `capture.har` is not a lossless backup of the input.

### Discovery options

| Flag | Modes | Purpose | Default | Values and constraints |
| --- | --- | --- | --- | --- |
| `--url` | Browser | Starting website | Required for browser modes | HTTPS without embedded credentials or a fragment. Mutually exclusive with `--har`. Needs interactive stdin. |
| `--har` | Offline | Input network recording | Required for offline mode | File path or `-` for stdin, up to 32 MiB. Incompatible with browser, automatic and exploration options. |
| `--output` | All | Where to write results | Required | New directory under an existing parent. |
| `--max-entries` | All | Cap retained HAR entries | 1,000 | 1–10,000. |
| `--browser` | Browser | Choose installed browser | `chrome` | `chrome` or `chromium`. |
| `--browser-path` | Browser | Point to a browser executable | Uses installed-browser lookup | Absolute path. |
| `--auto` | Browser | Scan one page and probe for definitions | Off | Requires `--url`. Exploration enables probing automatically. |
| `--max-probes` | Automatic, exploratory | Cap all schema probes combined | 12 | 1–30. |
| `--observe-seconds` | Automatic | Watch traffic after the reload | 5 seconds | 1–30 seconds. Incompatible with `--explore`. |
| `--graphql-endpoint` | Automatic, exploratory | Add an introspection target | No explicit targets | Repeat up to 30 times. HTTPS endpoint without embedded credentials, fragment, query string or authentication path. The probe cap still applies. |
| `--explore` | Browser | Walk linked pages and controls, then probe | Off | Requires `--url`. |
| `--max-pages` | Exploratory | Cap visited pages | 20 | 1–100. |
| `--max-actions` | Exploratory | Cap attempted control actions | 60 | 1–500. |
| `--max-depth` | Exploratory | Cap link depth from the starting page | 3 | 0–10. |
| `--explore-seconds` | Exploratory | Cap the walk before schema probing | 120 seconds | 1–1,800 seconds. |
| `--emit-manifest` | All | Emit one complete manifest on stdout for piping | Off | Still saves `manifest.json` to disk. |

### Discovery outputs

| File | When it appears | What it contains and how to use it |
| --- | --- | --- |
| `manifest.json` | Successful discovery | Self-contained discovery manifest with definitions, reports, API associations and content hashes. Use it for normalization and generation. |
| `discovery.json` | Successful discovery | Observed routes, methods, named GraphQL operations, files, conflicts and coverage gaps. Check it before relying on a definition. |
| `capture.har` | Successful discovery | Sanitized traffic for inspection. Credentials, headers, cookies, payload and query values are removed or redacted. |
| `openapi-inferred-*.json` | Eligible HTTP routes observed | OpenAPI 3.1 inferred from routes and sample shapes. Review paths, parameters and body/response shapes before generating. |
| `openapi-downloaded-*.json` | Valid definition received | Validated OpenAPI 3.0 or 3.1, saved as JSON even if the source sent YAML. Use for generation. |
| `operations-*.graphql` | Exportable GraphQL documents available | Individual captured or declared operations and fragments for review. |
| `operations.graphql` | Exportable GraphQL definitions can be combined without conflicts | Combined operation document. Check which API it is for before supplying it directly to a generator. |
| `graphql-schema-downloaded-*.graphql` | Valid complete GraphQL schema received | Validated SDL or converted introspection response. Pair it with operations to generate a schema-backed client. |
| `self-discovery.json` | Automatic and exploratory | Probe outcomes, limits and candidates left unprobed. |
| `exploration.json` | Exploratory | Pages, actions, forms, frontend modules, blocked requests and omissions. Treat declarations as evidence for inspection. |

The capture omits authentication-related routes. Exported GraphQL documents
exclude comments and runtime variable values, and the exporter omits operations
with inline literal values. Downloaded formal definitions are retained as
definitions. Request and response bodies in captured traffic are limited to
1 MiB, and browser buffers are bounded. Probes can validate definitions up to
8 MiB even when the body is too large to include in the HAR. Unavailable,
oversized and in-flight data can leave gaps in the results.

If discovery reports no eligible requests, reload and browse after capture
starts or check the HAR input. If sign-in or export fails, check the website
address and browser state, inspect any partial directory and retry with a fresh
output path. **Ctrl+C** cancels and closes the temporary browser. Discovery
uses private file permissions and refuses an existing destination.

## Client generation

Run generation from the generator repository root. These commands read local
data, write a standalone project to a new directory and send no service API
requests. Use [the generated client](#using-generated-clients) to verify that a
real request works.

### Generate from a discovery manifest

1. Normalize your capture to validate definitions, combine compatible documents
   and check which APIs have enough information. This example uses the manual
   capture above. If you used another discovery mode, use its output path.

   ```sh
   poetry run website-client normalize --input ./captures/manual \
     --output ./captures/manual/normalized.json
   ```

2. Read the terminal summary for the API IDs, endpoints and statuses. Open
   `captures/manual/normalized.json` for details under `services` and `issues`.

   | Status | Meaning and next step |
   | --- | --- |
   | `ready` | The inputs are structurally usable. If you have one ready API, generate with the first command below. |
   | `review_required` | Inferred OpenAPI needs your review. Compare paths, methods, parameters and body/response shapes with observed traffic. Use the second command only after accepting those limits. |
   | `blocked` | The service is missing required definitions or operations, or has invalid or conflicting inputs. Read its issues, then recapture the relevant workflow or [supply corrected or missing documents](docs/discovery-pipeline.md#connect-a-different-producer). Normalize the revised inputs to a new file. |

3. Generate the client. Use this command when one API is ready.

   ```sh
   mkdir -p generated
   poetry run website-client generate --manifest ./captures/manual/normalized.json \
     --name site-client --output ./generated/site-client
   ```

   To choose a service explicitly, copy the matching ID from the normalization
   summary. This command includes `--allow-inferred` for an inferred definition
   you reviewed. Remove that flag to select a ready service.

   ```sh
   mkdir -p generated
   printf 'API ID from normalization: '
   read -r api_id
   poetry run website-client generate --manifest ./captures/manual/normalized.json \
     --service "$api_id" --allow-inferred --name selected-client \
     --output ./generated/selected-client
   ```

4. Look for the package and `generation.json` in the destination. The report
   identifies the selected API and records input hashes and document sources.
   Generation stops if the selected service is blocked or the choice is
   ambiguous. Use `--service` when several services qualify.

`generate --manifest` accepts the raw discovery manifest or a directory
containing `manifest.json` as well as normalized JSON. It normalizes before
selecting an API. A copy of the manifest is enough to generate on another
machine with this generator installed. For other inputs, merging captures or
chaining commands through stdin and stdout, see the [manifest pipeline
guide](docs/discovery-pipeline.md).

### Prepare definitions for packaging

Remove credentials and private records before you generate a client. The generator omits OpenAPI examples, contact details and most vendor extensions. It replaces descriptions that appear to contain credentials or account data. Review the generated project before sharing it because text checks cannot identify every private value.

If generation rejects an OpenAPI pattern, default or link, remove the embedded data from the source and try again. The generator stops when deleting the value could change a request. The generation report identifies the original input by its hash.

For GraphQL, pass record values through variables, as in the [operation example](#generate-from-graphql-operations). Remove embedded strings and numeric record defaults from the schema and operations. Integer pagination settings such as `limit` and `offset` remain supported. With a schema, generation also checks the argument type.

### Generate directly from OpenAPI

Use a validated OpenAPI 3.0 or 3.1 JSON or YAML file. The example uses the local
item fixture. Replace its path with a published definition or an inferred
definition you have reviewed.

```sh
mkdir -p generated
poetry run website-client generate --openapi ./tests/fixtures/openapi.json \
  --name example-rest-client --output ./generated/example-rest-client
```

Bundle external `$ref` references into the file first. The generator accepts
local `#/` references and does not retrieve remote files. Warnings from
`openapi-python-client` fail the build. If validation or generation fails, fix
the definition or check for an unsupported upstream feature before retrying.
The explicit `--allow-inferred` option applies to manifest input.

### Generate from GraphQL operations

A GraphQL operation document names a query or mutation and declares its input
variables. The item fixture's `GetItem` query requires an ID and asks for the
matching item's ID and name.

```graphql
query GetItem($id: ID!) {
  item(id: $id) { id name }
}
```

With a complete schema, supply both the schema and operations. A schema can
be schema definition language (SDL) or complete introspection JSON. This
example uses the local item fixtures.

```sh
mkdir -p generated
poetry run website-client generate --graphql-schema ./tests/fixtures/schema.graphql \
  --operations ./tests/fixtures/operations.graphql \
  --name example-graphql-client --output ./generated/example-graphql-client
```

The generator validates named queries and mutations against the schema before
invoking Ariadne Codegen for typed inputs and responses. It rejects unsupported
subscriptions, anonymous operations and incompatible definitions. If two operation
documents define the same operation or fragment differently, review and resolve the
conflict before combining them.

With operation documents alone, import them into a manifest and generate from it.
Replace the illustrative endpoint with the exact HTTPS GraphQL endpoint for your
documents when using real inputs. This example only creates local files.

```sh
mkdir -p generated
poetry run website-client import --operations ./tests/fixtures/operations.graphql \
  --endpoint https://api.example.com/graphql --output ./generated/example-operations.json &&
poetry run website-client generate --manifest ./generated/example-operations.json \
  --name example-operation-client --output ./generated/example-operation-client
```

Here both fixture projects include `GetItem` and `CreateItem`. The operation-only
client checks supported variable types, required values and the difference
between omitted values and explicit null. It leaves custom input types and
response fields as JSON where it lacks a schema. Its report says
`generationMode: operation-documents` and `schemaValidated: false`.
A captured manifest can also generate this way when it already associates
valid operations with an endpoint. Discovery can leave conflicting or unassigned
documents for review.

### Inspect the generated package

The project includes its own `pyproject.toml`, README, Python API and installed
CLI. Schema-backed clients use upstream SDK methods and typed models. Operation-only
clients use the saved GraphQL documents and their variable declarations.
`generation.json` records the backend, input hashes or document sources,
validation scope and generated operations. Install the package using
its own instructions. A dashboard client with inferred JSON operations also includes
`openapi.json`, the sanitized `capture.har` used for inference, and `inference.json`
with converter diagnostics. It has no runtime dependency on the generator.

Generation refuses existing output directories. A publication failure can
leave a partial new directory. Inspect it and use a fresh destination after
fixing the cause. Successful generation establishes that the inputs produced a
package. Service compatibility requires an authenticated request and a check of
its result.

## Using generated clients

Start with the README in the generated directory. The package name, method names and required
arguments come from the observed traffic or supplied definitions.

| Client or operation | Python and CLI inputs | Authentication |
| --- | --- | --- |
| Supported REST read generated by `website-client login` or from browser discovery | Call `Client().get_message(message_id="m2")` or `login-client get-message --message-id m2` for the sample dashboard. The generator uses OpenAPI for supported GETs that return JSON objects. | Use the saved profile after Chrome closes. Run the installed `login` command to sign in or renew the session. |
| Dashboard `read_linked_page` | Use the CLI command in the generated README with the site's origin. | Opens a fresh browser for each read when you pass `--login`. |
| Supported GraphQL read generated from browser discovery, with or without a schema | Pass operation arguments to `Client()` methods or as named CLI flags. Follow [Use a saved session for a captured read](#use-a-saved-session-for-a-captured-read). | Run the installed client's `login` command, then read after Chrome closes. |
| API definition imported without a recorded sign-in address | Call the SDK from Python or use the generated CLI with the API URL and any operation inputs. | Supply runtime credentials in Python. The CLI can open a temporary browser or accept headers on standard input. |

### Install and inspect a generated package

1. Enter the generated directory containing `pyproject.toml`. For the direct OpenAPI example above,
   run these commands from the checkout root.

   ```sh
   cd generated/example-rest-client
   poetry install
   poetry run example-rest-client --help
   poetry run example-rest-client get_item --help
   ```

2. Read the top-level help for operation names and their **READS** or **WRITES** labels. Use the
   exact command spelling in that package. For example, the OpenAPI fixture uses `get_item`, the
   GraphQL fixture uses `GetItem` and the dashboard example uses `get-message`.
3. For a wheel-only delivery, use the generated README's wheel installation procedure if supplied. A
   source delivery also supports `python -m pip install .` in a Python environment. The one-step
   login package has the [installation instructions in Quick start](#quick-start).

### Use a saved session for a captured read

Use this procedure if the installed client's top-level help lists `login` with
“renew the private profile” and labels your operation “Reads remote data.” If
the command's help asks for an API URL, see [Sign in for one operation](#sign-in-for-one-operation).

1. From the generated package directory, run the installed `login` command.
   This example uses the `site-client` name from [Generate from a discovery
   manifest](#generate-from-a-discovery-manifest). Substitute your package's
   command name if you chose a different one.

   ```sh
   poetry run site-client login
   ```

   The client opens the recorded website. Complete sign-in and MFA, return to
   the signed-in site, then press **Enter** in the terminal. You can finish
   without opening the screen you recorded. The client saves the session in a
   private local profile outside the package and closes Chrome. It reports
   `{"authentication": "user-confirmed", "sessionClosed": true}`. The next
   step checks whether the API accepts that session.

2. Pick the read from `poetry run site-client --help`. Use the read's `--help`
   for its CLI flags and the generated README for its Python arguments. This
   example reads records and takes no arguments.

   ```sh
   poetry run site-client read-records
   ```

   For that same example, start `poetry run python` from the generated package
   directory and run:

   ```python
   from site_client import Client

   print(Client().read_records())
   ```

   Supply only the operation's arguments. For example, a published OpenAPI GET
   can take a required `collection-id` in `/collections/{collection-id}/records`
   and a `record_kind` query filter. The generated Python method uses
   `collection_id` and `record_kind` as keyword arguments. The CLI uses
   `--collection-id` and `--record-kind`.

   Both interfaces fetch current records after Chrome closes. They use the
   recorded API address, which can be on a separate host from the sign-in website.

   If the call reports `invalid_path_argument`, replace the empty value, `.` or
   `..` with the intended identifier. If it reports `authentication_required`,
   run `login` again and retry the read.

### Call an operation on the command line

For a command that takes `--input`, save the fields shown by its help as a JSON object. For the
OpenAPI fixture, `get_item` accepts the integer `item_id`.

```json
{"item_id": 7}
```

From `generated/example-rest-client`, the example below writes that input file and calls the read
against the API base URL you enter. Use it with a service that implements this example contract. The
fixture definitions describe the API locally and do not start a server.

```sh
printf '%s\n' '{"item_id": 7}' > item-input.json
printf 'OpenAPI base URL: '
read -r api_url
poetry run example-rest-client get_item --url "$api_url" --input item-input.json
```

For OpenAPI, enter the **base URL**, including any API prefix, since the client appends the
operation path. For GraphQL, enter the **exact endpoint URL**, including the path that receives
GraphQL requests. For example, from `generated/example-graphql-client`, run `poetry install` before
this call. The fixture query accepts `{"id":"7"}` and returns `{"item":{"id":"7","name":"Example"}}`
on the local test service.

```sh
printf '%s\n' '{"id":"7"}' > item-input.json
printf 'Exact GraphQL endpoint URL: '
read -r graphql_url
poetry run example-graphql-client GetItem --url "$graphql_url" --input item-input.json
```

The generated CLI expects HTTPS. It also accepts loopback HTTP for local calls without browser
login. Keep credentials out of the URL.

These examples send reads. Omit `--input` if operation help lists no fields. Models use nested JSON
objects. Use the Python interface if the CLI cannot convert a complex input or custom scalar. To
save JSON in a new private file, add `--output result.json`. Downloads that return bytes require a
new output filename, such as `--output statement.pdf`.

### Call an operation from Python

For dashboard JSON reads, use the generated package's `Client` and its generated keyword arguments,
as in the [message example](#browser-sourced-api-client-generator). Results are models. Read
attributes or call `to_dict()`.

To supply an OpenAPI base URL yourself, import `Client` from the generated package's `.client`
module and import the SDK endpoint module. Run this example from
`generated/example-rest-client` after installation. Enter the API base URL for a service that
implements the example definition. The call sends a GET and prints the item name if the response
matches the definition.

```sh
printf 'OpenAPI base URL: '
read -r api_url
poetry run python - "$api_url" <<'PY'
import sys

from example_rest_client.client import Client
from example_rest_client.api.default import get_item

base_url = sys.argv[1]
with Client(base_url=base_url, follow_redirects=False) as client:
    response = get_item.sync_detailed(item_id=7, client=client)
    if response.status_code != 200 or response.parsed is None:
        raise SystemExit(f"Read failed (HTTP {response.status_code})")
    print(response.parsed.name)
PY
```

In application code, pass temporary request headers from your credential provider to the SDK's
`headers` argument. OpenAPI modules expose `sync` for the parsed result and `sync_detailed` for
status, headers and content. Use `response.content` to save a downloaded REST PDF after checking its
status. A schema-backed GraphQL client exposes Ariadne Codegen methods with generated models. A
client built from operation documents exposes named methods that return JSON dictionaries for
ordinary responses. Use `Client()` for a [read with saved-session support](#use-a-saved-session-for-a-captured-read)
or pass `url` and `headers` when supplying the connection yourself. See `operations/` for the
documents and `help(Client)` for their Python arguments.

### Sign in for one operation

Use this procedure for a generated endpoint command that offers `--login`. From
`generated/example-rest-client`, use the `item-input.json` and `api_url` from the CLI example. Enter
the HTTPS website address where you normally sign in.

```sh
printf 'Website sign-in URL: '
read -r website_login_url
poetry run example-rest-client get_item --url "$api_url" \
  --input item-input.json --login --login-url "$website_login_url"
```

1. Complete sign-in and MFA in the fresh browser. Open the application page that normally makes the
   relevant API request.
2. Press **Enter** in the terminal. The client calls the service through that session and prints the
   result. The client closes the temporary browser and profile when the operation ends. Each
   invocation needs a fresh sign-in.
3. If sign-in fails, fix the session or URL before retrying a read. With `--login`, `--login-url`
   defaults to `--url`. Use `--browser chromium` or `--browser-path` if needed.

Cookies stay under browser session management. The client observes `Authorization` and common CSRF
headers for the selected API origin and holds their values in memory. CSRF headers carry tokens that
some sites use to check which page initiated a request. For a service that requires other session
headers, pass their **names** using repeatable options such as `--session-header
apollographql-client-name --session-header apollographql-client-version`, then load the relevant
page before pressing **Enter**. Check the service documentation for which headers to supply. Capture
does not infer required custom headers.

If your environment already supplies credentials, use `--headers-stdin` instead of `--login`. It
reads a JSON object of temporary headers, such as an authorization header supplied by your
credential provider. If your provider writes the JSON to a private file, enter its absolute path at
the prompt. Run this from the generated client directory after preparing the input above.

```sh
printf 'Absolute path to the private headers JSON: '
read -r headers_json
poetry run example-rest-client get_item --url "$api_url" \
  --input item-input.json --headers-stdin < "$headers_json"
```

Public endpoints can be called without either authentication option. See [Security, guarantees and
limitations](#security-guarantees-and-limitations) before calling a write or handling private
output.

### Reuse or refresh a dashboard session

When `website-client login` produces supported JSON operations, it saves filtered sign-in state in a
private directory outside the package. The default profile is per HTTPS origin in your operating
system's user state directory. These reads make HTTPS requests without opening a browser or
prompting for credentials. The browser's temporary working profile is separate and closes at the end
of sign-in.

These calls authenticate with cookies from the saved profile. For an operation that needs a
separate authorization header, use the general [client generation workflow](#client-generation)
and supply the header at runtime.

To use a separate account or keep a test run isolated, choose a different private directory for each
session. Run the commands below from the checkout root. Enter the sign-in address at the prompt.

```sh
mkdir -p generated
printf 'Website sign-in URL: '
read -r login_url
export WEBSITE_CLIENT_PROFILE="$PWD/captures/dashboard-account-profile"
mkdir -p captures
poetry run website-client login --url "$login_url" \
  --profile "$WEBSITE_CLIENT_PROFILE" --output generated/account-login-client
```

Keep the same environment variable set for the installed CLI and Python calls. Python also accepts
`Client(profile=...)`. If the session expires, run `login-client login --url "$login_url"` in the
generated environment, with the same `WEBSITE_CLIENT_PROFILE` set, and confirm the dashboard before
retrying the read. A rejected or missing session can report `authentication_required`. A missing
record reports `not_found (HTTP 404)`. Resolve TLS errors using a certificate that the runtime
trusts.

A package with only login or a linked-page operation can open and confirm a browser sign-in. It does
not save reusable session state. Run the generator again if you need to discover more operations.

### Read the next page

During dashboard generation, after you confirm sign-in, the generator can try one unambiguous
enabled **Next** control. It looks for one observed JSON collection with a list and a continuation
field, then lets the website send one eligible continuation GET. If the dashboard uses or has
registered a service worker, a script that can handle requests outside the open tab, this step is
skipped. For an eligible page, the generator blocks new workers before the click. If the control is
ambiguous or its request is blocked, earlier captured reads are still usable. Use [manual browser
capture](#record-requests-manually) to record navigation the automatic step cannot follow.

When a cursor argument is generated, make the first read without a cursor, keep that response and
pass its returned continuation value to the same operation for page two. Stop if the continuation is
absent. Use the exact result field and argument in the generated README. Neither Python nor the CLI
fetches all pages on its own. The generated pagination examples show how to keep both results in
order.

### Read a linked HTML page

During dashboard generation, the generator inspects links in document order without opening them. It
selects at most one eligible same-origin page with a literal path. It skips links with query
strings, fragments, numeric or unique IDs, or recognized account actions. If the generated operation
list includes `read_linked_page`, the generated README shows the exact GET path and command. A
selected path can coincide with an observed JSON read. The client keeps the JSON read for that path.

After installing the login package, follow that generated command. For the example below, enter the
recorded **origin only** at the first prompt and a fresh HTTPS sign-in URL at the second. The
package saves only the origin of the original login URL. Its path and query are discarded.

```sh
printf 'Website origin from the generated README: '
read -r website_origin
printf 'Fresh website sign-in URL: '
read -r website_login_url
login-client read_linked_page --url "$website_origin" \
  --login --login-url "$website_login_url" --output page.json
```

Using the full page URL duplicates the path because the operation appends it. After you confirm
sign-in, the command reads the page once and writes raw HTML as a JSON string. The raw source can
differ from the browser-rendered page. Use a new filename for each run.

### Confirm a write and handle failures

Check the operation's help before running it. The OpenAPI CLI labels GET, HEAD and OPTIONS as
reads. It treats all other HTTP methods, including POST, as writes. The GraphQL CLI labels
queries as reads and mutations as writes, even when both use the same HTTP method. For an installed CLI write,
pass `--confirm-write` followed by the exact operation name, for example `--confirm-write
create_item` on the `create_item` command. The CLI checks input and confirmation before opening the
browser or calling the service.

In Python, the generated OpenAPI and operation-document GraphQL clients refuse writes by default.
Set `allow_writes=True` on a client you create for the confirmed change. The permission lasts for
that client's lifetime. Schema-backed GraphQL Python methods use the upstream SDK. Plan the mutation
explicitly before calling it. If the service requires an approval token, obtain it through the
service's authorization operation and submit it in the same session.

If a command fails after it starts a write, the request may already have succeeded. Check the
service's current state before retrying. Generated CLI commands do not retry requests automatically.
Correct a setup or input error before sending a request. Browser sign-in, discovery, generation and
the API call each have their own recovery step.

## Security, guarantees and limitations

### Protect credentials and local output

- Enter passwords and verification codes only on the website. Pass runtime headers through your
  credential provider or standard input. Keep header values, raw HAR files and private profiles out
  of source control and generated packages.
- The persistent dashboard profile contains sensitive browser storage state. It keeps storage for
  the selected origin, including cookies applicable to the host. A cookie issued by a parent domain
  can apply. Access is limited to the local owner. Use separate directories for separate accounts.
- Discovery exports sanitized evidence. See [Discovery outputs](#discovery-outputs) for what is
  retained. A sanitized HAR is a derived record with missing and redacted data. Keep the original
  privately if you need a lossless record. Review downloaded definitions separately because they are
  retained as definitions.
- Discovery directories and CLI result files use private permissions. Choose new output paths. A
  failed export can leave a partial directory, so inspect it before reusing its contents. Normal
  shutdown, including handled Ctrl+C, closes the temporary browser and removes its working profile.
  Forced termination may leave temporary files. The reusable dashboard profile stays on disk until
  you remove it. The site can expire or revoke its credentials before then.

### Know which requests each workflow can send

| Workflow | Scope |
| --- | --- |
| Manual capture | The recorder observes requests associated with the owned tab. Your website actions can change data. |
| Automatic schema discovery | Checks permitted schema URLs and uses its own GraphQL introspection requests. Probe redirects stop at the first response. See the [automatic discovery rules](#find-schemas-automatically) for origin exceptions. |
| Exploration and one-step pagination | [Exploration](#explore-linked-pages-and-controls) restricts navigations, requests, service workers and WebSockets. The [one-step Next action](#read-the-next-page) permits a narrowly scoped continuation GET. A GET can still cause server-side changes. |
| Generated endpoint command | Stops on redirects. Browser login allows one request with the configured method to the API origin. A supported GraphQL PDF operation can make a second GET for the exact same-origin file after its query succeeds. Responses are read without running their scripts. |
| Dashboard JSON read | Sends a GET to the recorded origin using the private profile and normal TLS verification. It stops on a redirect. |

### Check size and time limits

Browser endpoint calls have a 30-second request timeout after login and an 8 MiB limit in each
direction. A reusable dashboard JSON read has a 30-second request timeout and an 8 MiB response
limit. The generated endpoint CLI limits `--input` to 1 MiB and `--headers-stdin` to 64 KiB. Browser
observation allows up to 32 selected session header names, including the defaults, and skips values
larger than 16 KiB. See [Discovery configuration](#discovery-options) for capture, traversal and
probe limits.

### Verify behavior against the service

Observed traffic is evidence of requests and responses the browser actually made. Inferred contracts
describe supported shapes from those samples. A form or a frontend operation declaration describes a
possible request. A validated published definition describes a service interface. None of those
alone proves that a new authenticated call will work for your account or that the discovery covers
the whole service.

Check a generated read against an expected live record. Successful generation establishes that the
generator could build a package from its inputs. Login confirmation establishes that you confirmed
the page. Verify an authorized write by checking the resulting record or state in the service.
Follow [Confirm a write and handle failures](#confirm-a-write-and-handle-failures) before retrying.

## Examples and verification

Run these commands from the checkout root with Docker running. The tests use disposable local
websites and accounts. The first image build can download dependencies. The test containers run with
external networking disabled.

| What to verify | Command | What a passing run establishes |
| --- | --- | --- |
| Message dashboard | `./scripts/test-message-site.sh` | The site uses its own JSON endpoint without a published schema. Tests install the generated wheel and check that Python and the CLI each read a backend record changed after generation. |
| Login client | `./scripts/test-login-client.sh` | The generator and the generated login program reach the protected fixture through a browser. The suite covers zero-operation output, linked HTML reads and recovery of the starter package. |
| Pagination and generated examples | `./scripts/test-message-site.sh --pagination` | Independent consumers make the expected two authenticated requests, pass the returned cursor to the second call and return the same ordered records as the backend. This run also executes the delivered pagination examples. |
| Synthetic REST and GraphQL payroll | `./scripts/test-payroll-sites.sh` | The browser workflows and installed clients can read expenses, submit confirmed test expenses and download selected paystubs. Use `--sites` for browser-only checks or `--clients` for installed clients. |

Expect exit status zero and passing tests. Inspect the first failed assertion when a test fails. If
the image build fails, check that Docker is running and can reach the required registries. A browser
or build failure can prevent operation assertions from running. These procedures verify the
fixtures. Check your own service separately.

To try payroll in your own browser, start the two Compose services, retrieve the selected service's
current disposable credentials and complete its verification form. The test guide gives the exact
commands, addresses and teardown steps. [Open both payroll
sites](tests/README.md#open-both-sites-yourself)

For a generated-client acceptance check, install the wheel in a clean environment. For a read,
change a fixture record after generation and compare each installed interface's result and request
with independent backend evidence. The test guide describes the login, capture, inference and
installed-client checks and shows how to interpret pagination output. [Acceptance
tests](tests/README.md#acceptance-tests) · [Verify pagination](tests/README.md#verify-pagination)

### Inspect the message dashboard's inferred contract

In the message example, the browser asks for `m1` and receives `{"id":"m1","subject":"First fixture
message"}`. The generated `openapi.json` names the operation `get_message` and includes this query parameter.

```json
{"name": "message_id", "in": "query", "required": false, "schema": {"type": "string"}}
```

The response model requires the `id` and `subject` strings. Observation establishes the parameter
name and type. It leaves the parameter optional in the inferred definition. The fixture still needs
a valid ID to return a message. Supply the ID in the installed call and use the backend check above
to verify it.

## Architecture and project structure

The website owns its application data and decides whether to accept a session or request. The
generator collects evidence and writes local files. The installed package uses those files to build
requests and calls the website only when you invoke an operation.

| Stage | Input and result |
| --- | --- |
| Discover | Browser traffic, an offline HAR or supplied definitions provide request evidence, schemas and operation documents. |
| Infer or collect | Inference builds an OpenAPI description from REST routes and sample shapes. Published definitions and GraphQL documents are kept separately. |
| Normalize | The saved manifest associates and validates definitions for each API, reports readiness and preserves issues for blocked inputs. |
| Generate | One chosen API and its definitions become a standalone installable Python package and CLI. OpenAPI uses OpenAPI Python Client. Schema-backed GraphQL uses Ariadne Codegen. |
| Use | The installed package builds a request from your inputs and authorization and returns the current service result. |

The one-step dashboard command combines sign-in, capture, inference and generation. The general
workflow saves a [discovery manifest](docs/discovery-manifest-format.md), a JSON file containing
evidence, definitions, API associations and hashes. It lets later stages run without the discovery
browser. See the [discovery pipeline](docs/discovery-pipeline.md) for combining manifests or
supplying definitions from another program.

| Where to look | What lives there |
| --- | --- |
| [Architecture](ARCHITECTURE.md) | Component ownership, data flow, request policy and recovery. |
| [Product specification](PLAN.md) | Public contracts, milestones and acceptance criteria. |
| [Generator source](src/website_client/) | CLI, capture, inference, validation and package generation. |
| [Generated-client templates](src/website_client/templates/) | Package entry points, runtime instructions and packaging files. |
| [Docker fixtures](docker/), [tests](tests/) and [scripts](scripts/) | Disposable sites, automated checks and contributor commands. |

## Development and contribution

Read the [contributor standards](AGENTS.md) and the [test guide](tests/README.md) before changing
the project. For a generated-behavior change, use the independent acceptance author and
installed-client consumer described in the test guide. The architecture includes a [Python
readability example](ARCHITECTURE.md#rules-for-readable-code-and-tests).

### Manage dependencies

[pyproject.toml](pyproject.toml) declares dependencies and development tools. [poetry.lock](poetry.lock) pins versions. The dashboard inference converter has a separate [npm lock file](src/website_client/har_backend/package-lock.json).

| Task | Command and result |
| --- | --- |
| Set up a development checkout | `poetry sync --with dev` installs the locked runtime and development dependencies into the project environment. |
| Add a dependency | Run `poetry add` followed by the package name. Add `--group dev` for a development tool. Review and commit the dependency declaration and lock file together. |
| Verify or update the lock | `poetry check --lock` checks the metadata and lock. After an intentional manual dependency edit, run `poetry lock` and review the result. |
| Build the generator | `poetry build` writes a wheel and source archive to `dist/`. |

### Run tests and contributor standards

Install the development dependencies, then run these checks from the checkout root.

```sh
poetry check --lock
poetry run pytest -q
poetry build
./scripts/test-docker.sh
```

The Docker command builds and installs the generator wheel and runs the full suite, including headed
Chromium and a local HTTPS login fixture. A skipped host browser test provides no browser
verification. To reproduce the **Offline installed client** check, run the
[saved REST and GraphQL read tests](tests/README.md#verify-saved-rest-and-graphql-reads-across-hosts).
See the [component and integration test guide](tests/README.md#component-and-integration-tests)
for other focused runs.

To run the PR standards check locally, use an installed Python 3.12 and Poetry 2.5.1, the versions
used by CI. These setup commands select the interpreter, install dependencies and refresh the local
remote-tracking ref.

```sh
poetry env use python3.12
poetry sync --with dev
git fetch origin main
```

Run the read-only check against the intended base. Use the actual base ref for a stacked change.

```sh
poetry run python scripts/check-standards.py origin/main
```

Exit status zero means it passed. The check runs Black, isort and Flake8 against changed Python.
Black and isort use a 160-column target, and Flake8 allows long lines such as URLs. The check also
checks for missing docstrings and compares the three contributor instruction copies. Fix the
reported files and rerun it. If you edit `AGENTS.md`, copy it to the other instruction files and
verify both copies.

```sh
cp AGENTS.md .github/copilot-instructions.md
cp AGENTS.md CLAUDE.md
cmp AGENTS.md .github/copilot-instructions.md
cmp AGENTS.md CLAUDE.md
```

### Prepare a pull request

Use the [PR template](.github/pull_request_template.md). Explain the caller's concrete problem, the
resulting behavior and any steps they need to take. In **Verification**, include the tested commit
hash, the checks you ran, what happened and what remains unverified. Keep one-off test results
and verification logs out of committed docs. Keep repeatable commands and expected results
in the docs. Link related PRs and give their merge order if it matters.

Ask an [independent reviewer](tests/README.md#review-the-change-independently) to read the full
diff and review readability, behavior and test diagnostics. Renew the review after a code push.
