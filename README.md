# Browser-Sourced API Client Generator

Browser-Sourced API Client Generator records API requests and responses from a signed-in browser session or reads them from an HTTP Archive (HAR) file. It generates a standalone Python client that lets you call the REST and GraphQL operations it recognizes from Python or the command line.

For example, when you open a message on the sample site, your browser sends the message ID to the server. The generator records the request and response and creates a method called `get_message`. Once the client is installed and signed in, fetch message `m2` from Python or the command line.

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

The command prints the message as JSON. With the sample site's initial data, it returns:

```json
{"id": "m2", "subject": "Second fixture message"}
```

[Try it in Docker](#try-the-message-example-with-docker) · [Capture your own site](#capture-your-own-site) · [See a generated contract](#what-contract-do-i-get)

[Pipeline stages](#pipeline-stages) · [Project structure](#project-structure) · [Dependency management](#dependency-management) · [Contribute a change](#contribute-a-change)

## Start here: website to client

Choose who should drive the browser. In all three modes, **you sign in**, complete any verification code, open the starting page, and press **Enter in the terminal**.

| What you want | Mode | What happens after that first Enter? | How does it stop? |
| --- | --- | --- | --- |
| <a id="capture-endpoints-manually-after-login"></a>**Record my clicks** | `discover` | Reload the page yourself. In the same tab, click through the screens you want. | Press **Enter again** to save and close. |
| <a id="find-service-definitions-on-the-current-page"></a>**Scan this one page** | `discover --auto` | Leave the browser alone. It reloads the page, watches requests for five seconds by default, then looks for API definitions. | It saves and closes when those checks finish. |
| <a id="explore-pages-and-discover-read-and-write-contracts"></a>**Explore linked pages** | `discover --explore` | Leave the browser alone. It follows eligible links and opens menus and dialogs, without submitting forms. | It finishes the walk when it runs out of actions or reaches its limits, checks for definitions, then saves and closes. |

For example, to capture an expense list and one detail screen yourself, choose **Record my clicks**. Open **Expenses**, select a record, then press **Enter** in the terminal. If each screen makes a supported API request, you get separate operations for listing expenses and reading a detail. Your script can call them in sequence. Your clicks are live. Clicking **Submit** on a real expense form can create an expense.

## What contract do I get?

An **API contract** describes a request a program can send and the response it can read. Here is the REST example from the Docker message dashboard. The website publishes no API description.

**What the browser saw**

```http
GET /message?message_id=m1
```

```json
{"id": "m1", "subject": "First fixture message"}
```

**What the generator saved.** In `openapi.json`, the operation is `GET /message`, named `get_message`. Here is its actual query parameter:

```json
{"name": "message_id", "in": "query", "required": false, "schema": {"type": "string"}}
```

The response model requires two strings, `id` and `subject`. The inferred contract marks the query parameter optional. The test site returns a message only for a valid ID.

**What you can call.** The Docker example uses `website-client login` to generate the `Client().get_message(message_id="m2")` method shown above. It uses the private sign-in profile saved on your machine. If that session expires, run `login-client login` and sign in again.

For **GraphQL**, the contract can be the named query the browser sent. This example from the local site requires an ID and requests two fields from the matching item:

```graphql
query GetItem($id: ID!) {
  item(id: $id) { id name }
}
```

With input `{"id":"7"}`, the generated CLI returns `{"item":{"id":"7","name":"Example"}}` in the [GraphQL test](tests/integration/test_generation.py).

API names and fields depend on the site. Opening a form can reveal its fields. Proving a generated client can submit it requires a separately authorized write.

## Pipeline stages

On the message dashboard, the browser reads message `m1`. Here is how that becomes a reusable operation for reading `m2` or another message. In the general workflow, `discover` gathers evidence, `normalize` checks which APIs have enough information, and `generate` builds a client for one selected API.

| Stage | What goes in | What comes out |
| --- | --- | --- |
| Sign in | The website URL and your sign-in through the browser | A browser session that can open the protected dashboard. |
| Discover and capture | Your navigation or an automatic scan, and the traffic it produces | A record of supported requests and responses, such as `GET /message?message_id=m1` and the fields in its JSON response. A saved HAR can supply this traffic offline. |
| Infer or collect the API contract | Recorded traffic, published definitions or captured GraphQL documents | REST paths, parameters and response shapes, or named GraphQL operations and their inputs. Discovery saves its findings in `manifest.json`. |
| Validate and select | The saved manifest | `normalize` reports which APIs are ready, need review or are blocked. Choose one eligible API for generation. |
| Generate the client | The selected API and its definition | A standalone Python project with the supported operations, an installable package and a CLI. |
| Use the installed client | A caller's arguments and authorization | The client calls the server and returns its current result. In the message test, both Python and the CLI read a record changed after generation. |

The message example's `website-client login` command combines browser sign-in, capture, inference and generation in one run. It writes a login-capable package before opening the browser, even if discovery later finds zero usable operations. [Stage acceptance tests](tests/README.md#acceptance-tests)

## Project structure

Playwright runs the browser. For REST, the generator gives the OpenAPI definition to `openapi-python-client`. For GraphQL, it uses captured operation documents and can use `ariadne-codegen` when a complete schema is available.

| Where to look | What lives there |
| --- | --- |
| [Generator source](src/website_client/) | The `website-client` command, Playwright browser capture, API inference, validation and package generation. |
| [Generated-client templates](src/website_client/templates/) | Python and CLI entry points, packaging files and instructions used when building a client. Each generated project has its own dependencies and runs independently of the generator. |
| [Docker test sites](docker/) and [tests](tests/) | Disposable websites and backends, tests for individual stages, and end-to-end checks that install the generated package and compare its results with the backend. |
| [Scripts](scripts/) | Commands for running the local Docker tests and checking contributor standards. |
| [Product specification](PLAN.md) and [architecture](ARCHITECTURE.md#components) | The behavior each stage promises and the source modules that implement it. |

## Try the message example with Docker

Start Docker. From the repository root, run:

```sh
./scripts/test-message-site.sh
```

The script signs in to a disposable site, installs its generated client, changes a message on the server, and checks that Python and the CLI both read the changed message. Success ends with passing tests. If the image build fails, check Docker and its network access, then rerun.

## Try the synthetic payroll sites in Docker

To sign in as a demo employee, start the Docker sites and get the disposable account for the site you want to open. In Chrome, enter that account's username, password and verification code. You can then view expenses, submit one after confirmation and download paystubs. [Start the sites and get the sign-in details](tests/README.md#open-both-sites-yourself)

With Docker running, use `./scripts/test-payroll-sites.sh` from the repository root to check the websites and the clients generated from them. Use `--sites` for the browser workflows or `--clients` for the installed Python and CLI workflows. [See what the payroll tests check](tests/README.md#verify-the-payroll-websites-and-generated-clients)

## Capture your own site

**1. Prepare.** From the repository root, use Python 3.11 or newer, [Poetry](https://python-poetry.org/docs/#installation) 2.2 or newer, and Chrome. For Chromium, add `--browser chromium` to the discovery command. Enter the HTTPS address you use to sign in:

```sh
poetry sync --with dev
mkdir -p captures clients
printf 'Website sign-in URL: '
read -r website_url
```

**2. Capture.** To record your own clicks, run:

```sh
poetry run website-client discover --url "$website_url" --output ./captures/walk
```

Capture starts after your first **Enter**, so reload the page after confirming sign-in and click through the workflows you want. Manual capture observes traffic from that owned tab passively and never replays business requests.

- **Scan the current page (`--auto`):** Reloads the page, observes traffic for `5` seconds (`--observe-seconds`, 1–30), inspects up to 200 same-origin schema links, probes up to `12` common OpenAPI paths (`--max-probes`, 1–30, 30s timeout, no redirects: `/openapi.json`, `/openapi.yaml`, `/api/openapi.json`, `/v3/api-docs`, `/.well-known/openapi.json`, `/swagger.json`), and attempts GraphQL introspection on observed GraphQL endpoints (or `--graphql-endpoint URL` if the page did not call one). Only valid OpenAPI 3.0/3.1 definitions and complete GraphQL schemas pass validation; GraphQL generation still requires operation documents.
- **Explore linked pages (`--explore`):** Runs a deterministic, read-only breadth-first walk across same-origin links, navigation menus, tabs, pagination, and form dialogs without an LLM or API key (implies `--auto`). Defaults: `--max-pages 20`, `--max-actions 60`, `--max-depth 3`, `--explore-seconds 120` (cannot be combined with `--observe-seconds`).
  - **What it collects:** Permitted read traffic (`GET`, `HEAD`, parsed GraphQL queries), plus unexecuted **declarations** for forms (actions, methods, upload types, named fields, constraints) and literal GraphQL queries/mutations extracted from loaded same-origin frontend modules.
  - **Guardrails & caps:** Blocks GraphQL mutations, unknown `POST`s, and write methods before sending; never submits forms or collects input values/hidden tokens; blocks off-site navigation, disables service workers after login, and does not connect routed WebSockets. Fixed inspection caps: 200 links/controls per state, 100 forms (100 fields each), and 30 frontend modules (1 MiB each, 8 MiB total). Truncation is reported in `exploration.json`. Bounded traversal is not proof of whole-site coverage (`GET` endpoints can still have server-side effects; custom widgets, persisted queries, and read-via-`POST` REST endpoints may be skipped).
- **Offline HAR import (`--har`):** Run `poetry run website-client discover --har ./session.har --output ./captures/imported` to analyze an exported browser HAR offline (no browser opens, input file is untouched, `--auto` is not available).
- **Capture limits:** Default 1,000 entries (`--max-entries` up to 10,000), 32 MiB HAR input, 1 MiB per captured body, and 8 MiB for downloaded schema probes. Authentication-related routes and GraphQL operations with inline literal values are omitted. Existing output directories are never overwritten, outputs use private file permissions, and `Ctrl+C` cancels and closes the browser.

When discovery finishes, look in `captures/walk/`:

| File | What to look for |
| --- | --- |
| `manifest.json` | Saved discovery bundle with API associations and hashes used in step 3. |
| `discovery.json` | Observed routes, methods, named GraphQL operations, conflicts, and coverage gaps. |
| `capture.har` | Sanitized HAR with headers, cookies, payload values, and query values removed or redacted. |
| `openapi-inferred-*.json` / `openapi-downloaded-*.json` | Inferred OpenAPI 3.1 (requires review) or validated OpenAPI 3.0/3.1 definitions found in responses. |
| `operations.graphql` / `operations-*.graphql` | Exported GraphQL operation documents (combined when non-conflicting, plus individual files). |
| `graphql-schema-downloaded-*.graphql` | Validated GraphQL SDL converted from introspection or SDL responses. |
| `self-discovery.json` / `exploration.json` | Schema probe outcomes (`--auto`/`--explore`) and visited pages, actions, blocked requests, and limits (`--explore`). |

**3. Check what can be generated.** This reads the saved capture offline and reports the status of each API:

```sh
poetry run website-client normalize --input ./captures/walk --output ./captures/walk/normalized.json
```

Use the status for the API you want:

| What you see | What to do |
| --- | --- |
| One `ready` API | Run step 4 as written. |
| Several `ready` APIs | Match the endpoint to your workflow. Copy its ID from the normalization output and add `--service <api-id>` to the generate command. |
| `review_required` | Compare the inferred OpenAPI paths, inputs and response fields with the requests you observed. If you accept the definition, add `--allow-inferred` to the generate command. |
| `blocked` | Open `captures/walk/normalized.json`, find the API under `services`, and read its `issues`. For missing operations, capture the screen that makes the request in a fresh directory, then normalize that capture. If the issue calls for a definition, [supply the missing file](docs/discovery-pipeline.md#connect-a-different-producer). |

**4. Generate and install.** With one API marked `ready`, run:

```sh
poetry run website-client generate --manifest ./captures/walk/normalized.json --name site-client --output ./clients/site-client
cd clients/site-client
poetry install
poetry run site-client --help
```

To generate directly from standalone definition files instead of a manifest, pass `--openapi ./openapi.json` (bundle external `$ref`s first; `openapi-python-client` warnings fail the build) or `--graphql-schema ./schema.graphql --operations ./operations.graphql` (accepts SDL or complete introspection JSON via `ariadne-codegen`). Each generated project is a standalone Python package with no runtime dependency on this generator; existing output directories are refused.

**5. Make a signed-in read.** The generated project has its own README and Python package. Pick a read from `site-client --help` and check its JSON input fields with `poetry run site-client <operation> --help`.

```sh
poetry run site-client <operation> --url <api-url> --input input.json --login --login-url <website-sign-in-url>
```

Omit `--input input.json` for a read with no inputs, and omit `--login-url` if sign-in and the API share the same URL. Inputs and write confirmations are validated before opening Chrome. Sign in, open the application page you normally use, and press **Enter** in the terminal; the client sends one request to the configured API origin and method, prints the result, and closes the temporary browser and profile (no saved auth state between runs, no automatic retries or redirects, 8 MiB request/response cap).

- **Writes:** Pass `--confirm-write <operation>` with the exact operation name (REST `POST` operations are conservatively treated as writes).
- **Session headers & pre-supplied auth:** Cookies stay in the temporary browser, and `Authorization` plus common CSRF headers for the API origin are observed automatically in memory. For other required headers (for example, `--session-header apollographql-client-name --session-header apollographql-client-version`), pass repeatable `--session-header HEADER_NAME` flags (names only, not values) and load the relevant page before pressing Enter. Alternatively, pass a JSON object of temporary headers via `--headers-stdin` instead of `--login` (never put credentials in CLI arguments or source files).
- **Browser & output options:** Use `--browser chromium`, `--browser-path /absolute/path/to/browser`, or `--output NEW_FILE` to write JSON to a private file.

## One-step dashboard login (`website-client login`)

For same-origin dashboard JSON reads, `website-client login` combines sign-in, capture, OpenAPI inference (requires Node 20+ and npm), and client generation in one command. It writes a working login-capable package before opening Chrome (defaulting to a new directory under `~/website-clients/` if `--output` is omitted), so retry works even if sign-in is interrupted or zero operations are discovered.

```sh
poetry run website-client login --url https://app.example.com --output my-login-client
cd my-login-client && python3 -m venv .venv && . .venv/bin/activate
python3 -m pip install -r requirements.txt
login-client login
```

- **What it discovers:** Observes same-origin dashboard JSON reads after you press Enter, clicks at most one unambiguous enabled **Next** control when a single observed collection returns a list and continuation cursor (generating a cursor argument), and inspects dashboard links without visiting them for at most one eligible same-origin literal path (`read_linked_page`, skipping query strings, fragments, numeric/unique IDs, and account actions). Automatic pagination is skipped if the dashboard uses a service worker (use manual `discover` instead).
- **Using & refreshing auth:** Sign-in state is saved in a private profile outside the generated package. Call `Client().<method>()` or `login-client <command>` directly, and rerun `login-client login` (or standalone `python3 client.py login`; pass `--url` for a specific login path) when the session expires. Pass `--profile DIR` at generation time and set `WEBSITE_CLIENT_PROFILE=DIR` to isolate accounts or test runs.

More references: [Manifest pipeline](docs/discovery-pipeline.md) · [Capture file format](docs/discovery-manifest-format.md)

## Dependency management

[pyproject.toml](pyproject.toml) declares the generator's Python dependencies and development tools. [poetry.lock](poetry.lock) pins the versions. Run these commands from the repository root. Poetry uses a local `.venv/` and `poetry run` selects it for you.

| Task | Command and result |
| --- | --- |
| Set up a checkout | `poetry sync --with dev` installs the locked dependencies and removes packages outside the selected groups. |
| Add a dependency | Use `poetry add <package>` for a runtime library or `poetry add --group dev <package>` for a development tool. Review and commit both dependency files. |
| Verify the lock | `poetry check --lock` checks the metadata and lock file. After an intentional manual dependency edit, run `poetry lock` and review the result. |
| Build the generator | `poetry build` writes the wheel and source archive to `dist/`. |

The dashboard-login path uses Node 20 or newer and npm to infer OpenAPI from HTTP traffic. Its converter has a [separate npm lock file](src/website_client/har_backend/package-lock.json). To install a client you generated, run `poetry install` in that client's directory.

## Contribute a change

Read the [contributor standards](AGENTS.md) before writing or reviewing a change. The [Python example](ARCHITECTURE.md#rules-for-readable-code-and-tests) shows how to split filtering into named steps. The [test guide](tests/README.md) identifies which stage each suite proves.

For changes to generated behavior, an independent author writes the acceptance test before implementation. A separate reader installs the finished client and uses its README to try the task. Follow the [role assignments](tests/README.md#assign-independent-agents).

When you change the standards, edit `AGENTS.md` first. From the repository root, copy it to the two assistant instruction files. These commands replace the copies with your edits.

```sh
cp AGENTS.md .github/copilot-instructions.md
cp AGENTS.md CLAUDE.md
```

Verify the copies before committing. These checks read the files and produce no output on success. If either reports a difference, review the edits and repeat the copy step.

```sh
cmp AGENTS.md .github/copilot-instructions.md
cmp AGENTS.md CLAUDE.md
```

### Run the contributor standards check

From the repository root, use Python 3.12, Poetry 2.5.1 and a Git checkout with an `origin` remote.
These commands install the locked development tools in your project environment and fetch the latest base branch.

```sh
poetry env use python3.12
poetry sync --with dev
git fetch origin main
```

Run the same read-only check that GitHub runs on a PR to `main`:

```sh
poetry run python scripts/check-standards.py origin/main
```

Exit status zero means the check passed. Darker runs Black, isort and Flake8 against edited Python code.
Black and isort wrap at a target of 160 columns. Flake8 allows long lines such as URLs.
The script also checks new and changed Python functions for a nonempty docstring, including methods,
private functions and async functions. It checks the three contributor instruction files on every run.
Fix the reported file and line, then rerun the command. Use another base ref as the argument when reviewing a stacked change.

An independent reviewer reads the diff for names, early exits, justified nesting, helper placement,
comments and scope. Review generated methods in the rendered package when templates change.
Approval belongs to a reviewer other than the PR author. A new code push requires fresh review.

### Write a pull request description

Use the [PR template](.github/pull_request_template.md) in GitHub or when drafting a description locally. Give the PR a title that says what changes. Write for a reviewer who knows the project and has never seen the issue or chat.

Fill in **Summary** and **Verification**. Keep **Usage**, **Tests**, **Impact** and **New names** when they apply. Delete any unused sections before requesting review.

1. **Describe the result.** Name the caller, their problem and the behavior they can expect. For example, [PR #18](https://github.com/AlexMaskovyak/browser-sourced-api-client-generator/pull/18) explains that a client generated from a dashboard with zero links can still run `login-client login`.
2. **Explain how to use or review it.** Include a public call and its result when the interface changes. Link a dependent PR and give the merge order when another change must land first. For a bug fix, describe the case that reproduces it and what the regression test checks.
3. **Report what you verified.** Give the tested commit, command or manual procedure, and observed result. For the login example, the evidence is that the installed command completed sign-in and the fixture saw a protected dashboard visit. Include outstanding checks or limitations. Update the description when the diff or verification changes.

## Tests

```sh
poetry check
poetry run pytest -q
poetry build
sh scripts/test-docker.sh
```

Docker is needed only for the last command. It builds and installs the Python
wheel using Poetry and tests a real terminal and headed Chromium against a local HTTPS login
and verification-code fixture. The container has no host mounts or external
network during execution. Playwright's bundled Node driver runs inside the
container. No production credentials are used.
These tests do not establish production service compatibility.
