# Turn discovery results into a Python client

Use this pipeline to discover a website once, save its requests and operation documents, then
generate a client later without logging in again. It also accepts API definitions
from another tool, so browser discovery can be one step in a larger build.

The handoff is a **discovery manifest**: one JSON file containing definitions,
supporting reports, content hashes and the API each definition belongs to.
`discover` saves it as `manifest.json`. Copying this file is enough to move the
results to another machine with this generator installed. The client it generates
is a separate Python package with typed API methods and a command-line interface.

```text
Browser discovery or another producer
                -> discovery manifest
                -> normalize: validate and combine definitions
                -> normalized manifest with API status
                -> generate: select one API and create its Python client
```

The commands are the same for both supported API models:

| Website API | Definitions needed for generation |
| --- | --- |
| REST/HTTP | A published OpenAPI definition or an inferred definition you reviewed. OpenAPI describes routes, methods and inputs. |
| GraphQL | Named operation documents for the queries or mutations to generate. A complete schema is optional and enables stronger models and validation. |

The manifest can hold both. Select the API you need at generation time. The
tool does not currently generate from SOAP/WSDL, gRPC/protobuf or arbitrary custom
RPC definitions. The browser may observe their HTTP traffic, but observation
does not supply a supported contract. See [coverage and request policy](../ARCHITECTURE.md#http-discovery-and-supported-api-definitions).

## Prepare the environment

Run from the repository root, where `pyproject.toml` is located. Use the existing Poetry installation and a supported Python version from the [installation instructions](../README.md#installation-and-prerequisites). The sync command installs the locked runtime dependencies and the development tools used by the repository tests.

```sh
poetry sync --with dev
mkdir -p captures generated
```

Browser discovery needs Chrome or Chromium and an interactive terminal. You sign
in and complete verification codes in a temporary browser. Normalization and
generation use local inputs and send no service API requests. Dependency
installation may need network access.

The commands below write manifests under `captures/` and packages under `generated/`. The repository ignores both directories. Choose a new name for each output file or package directory and create its parent first. Replace the example website address with the site you want to capture.

## Discover, inspect and generate

1. Choose how to browse. The [browser capture options](../README.md#discovery-workflows) cover manual recording, scanning one page and exploring linked pages. This example explores linked pages.

   ```sh
   poetry run website-client discover --url https://app.example.com --explore --output ./captures/walk
   ```

   Sign in, open the page where exploration should start, then press Enter in the
   terminal. The bounded walk records requests and declared forms. It saves
   `./captures/walk/manifest.json` and readable reports, then closes the browser.

2. Validate the saved definitions and write their generation status:

   ```sh
   poetry run website-client normalize --input ./captures/walk --output ./captures/walk/normalized.json
   ```

   The terminal lists API IDs and status. In `normalized.json`, `services` contains each API's `endpoint`, `status` and `issues`. Use the status to decide what to do.

   - **`ready`**. Generate the client. If multiple services are ready, select the one you need by ID.
   - **`review_required`**. Review the inferred OpenAPI and explicitly select it before generating. This can be the only service in a REST capture without a published definition.
   - **`blocked`**. Read the service's issues. Capture a missing operation or supply a corrected definition, then normalize again. GraphQL can use associated operation documents without a complete schema.

3. If there is one ready service and it is the one you need, generate its client.

   ```sh
   poetry run website-client generate --manifest ./captures/walk/normalized.json \
     --name site-client --output ./generated/site-client
   ```

   For any other selection, follow [Inspect and select an API](#inspect-and-select-an-api). Generation creates a Python project and `generation.json` with the selected API, input hashes and producer history. Then [install the client](#install-the-generated-client).

You can also pass the original saved manifest to `generate`. It normalizes before selecting a service. The manifest contains the definitions it needs. For older captures without a manifest, [import the definition files](#connect-a-different-producer).

## Inspect and select an API

After normalization, run this read-only command from the generator repository root. It prints the IDs, protocols, addresses, statuses and issues.

```sh
poetry run python - <<'PYTHON'
import json
from pathlib import Path

manifest = json.loads(Path("captures/walk/normalized.json").read_text())
for api in manifest["services"]:
    print(f"{api['id']}  {api['protocol']}  {api['endpoint']}  {api['status']}")
    for issue in api.get("issues", []):
        print(f"  {issue}")
PYTHON
```

Copy the ID of the service you want. Choose one of the following commands. Both write the same package name and directory as the single-service example.

**Ready service.** Enter the ID from the output above.

```sh
printf 'API ID from normalization: '
read -r api_id
poetry run website-client generate --manifest ./captures/walk/normalized.json \
  --service "$api_id" --name site-client --output ./generated/site-client
```

**Inferred REST service.** Open the `openapi-inferred-*.json` file in `captures/walk/` whose `servers` address matches the selected service. Compare its methods, paths, inputs and response shapes with the captured exchanges. Decide whether the observed coverage is enough for your operation. If you accept the inferred definition, enter its service ID and pass `--allow-inferred`.

```sh
printf 'API ID for the reviewed inferred service: '
read -r api_id
poetry run website-client generate --manifest ./captures/walk/normalized.json \
  --service "$api_id" --allow-inferred --name site-client --output ./generated/site-client
```

**Blocked service.** Use the reported issues to identify missing or invalid definitions. [Import or combine corrected inputs](#connect-a-different-producer), then normalize to a new output file. A form inventory alone cannot fill those gaps.

## Install the generated client

From the generator repository root, enter the client directory and install the package. Installation may download the package's dependencies.

```sh
cd generated/site-client
poetry install
poetry run site-client --help
```

Help lists the available commands. Choose an operation marked as a read and enter its exact command name to see the required inputs. Help runs locally.

```sh
printf 'Read command from help: '
read -r operation
poetry run site-client "$operation" --help
```

- **Saved-session read.** When top-level help offers `login` to renew the private profile and the read takes only operation arguments, run `poetry run site-client login`. Complete sign-in and any verification in Chrome, return to the signed-in site, and press **Enter** in the terminal. The client saves its private profile and closes Chrome. Run the read with its operation arguments. If it reports `authentication_required`, run `login` again. [Use a saved session for a captured read](../README.md#use-a-saved-session-for-a-captured-read).
- **Explicit API address.** When the operation requires `--url`, supply the API address and the operation inputs shown in help. For an authenticated operation that offers `--login`, follow [Sign in for one operation](../README.md#sign-in-for-one-operation). That option uses a temporary browser for each invocation. Public endpoints can use the CLI without authentication options.

Use the generated README for Python methods and arguments. Return to the generator repository root before running the commands below.

## Chain commands through stdin and stdout

Use this example when you expect one ready API. The pipe passes the normalized manifest directly to generation and discovery still saves the original manifest to disk.

```bash
set -o pipefail
poetry run website-client discover --url https://app.example.com --explore --output ./captures/piped-walk --emit-manifest |
  poetry run website-client normalize --input - |
  poetry run website-client generate --manifest - --name piped-client --output ./generated/piped-client
```

Sign in and press **Enter** in the terminal running the pipeline. Discovery reads your input. The other commands read one complete JSON document per pipe. Progress goes to stderr. Generation prints its report to stdout and writes the client under `generated/piped-client`.

If generation cannot choose a ready service, normalize the saved capture.

```sh
poetry run website-client normalize --input ./captures/piped-walk \
  --output ./captures/piped-walk/normalized.json
```

Follow [the selection steps](#inspect-and-select-an-api) with that manifest path. Browser discovery needs terminal input. For piped HAR input, use `--har -`. `--bundle` and `--emit-bundle` remain aliases for the manifest flags.

## Connect a different producer

If another tool emits OpenAPI, pipe its output to `import --openapi -`. For
GraphQL, supply operation documents and the API's HTTPS endpoint. An optional
`--graphql-schema` supplies stronger validation and models. A form inventory alone
is not an operation document or an executable request.

This offline example uses the repository's sample OpenAPI definition.

```bash
set -o pipefail
poetry run website-client import --openapi ./tests/fixtures/openapi.json --endpoint https://api.example.com |
  poetry run website-client normalize --input - |
  poetry run website-client generate --manifest - --name sample-client --output ./generated/sample-client
```

The next example uses the repository's GraphQL operations without a schema.

```bash
set -o pipefail
poetry run website-client import --operations ./tests/fixtures/operations.graphql --endpoint https://api.example.com/graphql |
  poetry run website-client normalize --input - |
  poetry run website-client generate --manifest - --name captured-client --output ./generated/captured-client
```

The generated client has Python methods `get_item()` and `create_item()`. Its CLI commands are `GetItem` and `CreateItem`. Operation help lists the input options. Requests retain GET/POST and the `operationName` URL parameter when those were recorded in the capture; operation-only imports default to standard GraphQL POST. Each method sends its own operation and reachable fragments. Schema-free output reports `generationMode: operation-documents` and `schemaValidated: false`. Standard scalar, nullability and list constraints are checked, including the difference between omitting a variable and explicitly passing null. Unknown custom input types and response fields remain JSON, without invented validation rules. A complete schema added through import/merge uses the existing schema backend.

Another tool can emit the manifest format directly. The independent [create_discovery_manifest.py](../examples/create_discovery_manifest.py) example uses only Python's standard library. The later commands use the generator installed by Poetry.

```bash
set -o pipefail
python3 -S examples/create_discovery_manifest.py --protocol graphql \
  --schema tests/fixtures/schema.graphql --operations tests/fixtures/operations.graphql \
  --endpoint https://api.example.com/graphql |
  poetry run website-client normalize --input - |
  poetry run website-client generate --manifest - --name independent-client --output ./generated/independent-client
```

Expect a project in `generated/independent-client/`. Its Python methods are `get_item()` and `create_item()`. Its CLI commands are `GetItem` and `CreateItem`. To implement another producer, use the [manifest format reference](discovery-manifest-format.md).

To combine separate captures or add a schema obtained elsewhere, repeat
`normalize --input` with their manifest paths. A schema-only GraphQL import can
omit `--operations`; merging fills missing schemas only when API IDs match.
Default IDs derive from protocol and endpoint. Conflicting schemas stop merging.
Unassigned operations stay unassigned until the producer identifies their API or
you explicitly assign them with `--bind-operations SERVICE_ID=DOCUMENT_ID_OR_NAME`.
Schema assignment uses `--bind-schema` with the same syntax. IDs and document
names are in the manifest's `services` and `artifacts` arrays.

## Handle failure and restart

| Result | Meaning and next step |
| --- | --- |
| `normalize` exits 0 | The transformation succeeded. Inspect API status; it may still contain blocked APIs. |
| `generate` exits 0 | The selected API produced a local client. This proves neither live compatibility nor write completion. |
| Invalid JSON, version, hash or reference | The command exits nonzero. Repair the upstream input; generation publishes no client from that invalid input. |
| Multiple ready services | Select the intended service by ID using `--service`. |
| API is blocked | Read `services[].issues`, obtain missing or corrected definitions and normalize again. |
| API needs review | Follow [the inferred REST steps](#inspect-and-select-an-api) before selecting the service with `--allow-inferred`. |
| Existing output or cancelled discovery | Inspect any new partial output and rerun with a new path. Prior output is not overwritten. |

`pipefail` reports a failed command, but a pipe is not a transaction. A producer
can emit valid JSON and then fail; downstream generation may finish before that
failure is known. Inspect outputs after a failed pipe. For builds that must wait
for producer success, save each step and use `&&` to run the next only on success:

```sh
poetry run website-client import --openapi ./tests/fixtures/openapi.json --endpoint https://api.example.com --output ./captures/build-input.json &&
  poetry run website-client normalize --input ./captures/build-input.json --output ./captures/build-contracts.json &&
  poetry run website-client generate --manifest ./captures/build-contracts.json --name build-client --output ./generated/build-client
```

Replace the first command with your actual producer, writing its stdout to a new
file if necessary. Do not reuse an old input after a failed producer command.
Discovery remains bounded. A form declaration or blocked mutation does not become
a callable API definition through normalization. Missing definitions require
another source or explicit developer work; the pipeline cannot infer them fully.
