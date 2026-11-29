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

## Try the message example with Docker

Start Docker. From the repository root, run:

```sh
./scripts/test-message-site.sh
```

The script signs in to a disposable site, installs its generated client, changes a message on the server, and checks that Python and the CLI both read the changed message. Success ends with passing tests. If the image build fails, check Docker and its network access, then rerun.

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

For an automatic mode, add `--auto` or `--explore` to that command. Follow the matching row above. Choose a new output directory on each run.

When the browser closes, look in `captures/walk/`:

| File | What to look for |
| --- | --- |
| `openapi-inferred-*.json` | REST paths, parameters and response shapes inferred from the requests you captured, when available. |
| `operations.graphql` | Captured GraphQL queries and mutations that could be exported, when available. |
| `manifest.json` | The saved discovery results used in step 3. |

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

**5. Make a signed-in read.** The generated project has its own README and Python package. For the CLI, pick a read from `site-client --help`. Run `poetry run site-client <operation> --help` using its name. If it takes arguments, put the fields shown in help into `input.json`.

From the generated directory, use this command pattern with your operation name and the API address shown during normalization. Omit `--input input.json` for a read with no inputs.

```text
poetry run site-client <operation> --url <api-url> --input input.json --login --login-url <website-sign-in-url>
```

Sign in to the browser window and press **Enter** in the terminal. The client sends the read, prints the result, and closes the browser. This browser-login option starts a fresh session for each invocation.

## Other starting points

- [Generate a login client from the dashboard](docs/browser-commands.md#sign-in-and-generate-a-client)
- [Import a saved browser network recording](docs/browser-commands.md#use-an-existing-har-instead) or [supply your own API definition](docs/discovery-pipeline.md#connect-a-different-producer)
- [Use a generated client](docs/browser-commands.md#run-a-generated-client) or [sign it in](docs/browser-commands.md#log-into-a-generated-client)
- [Browser commands and limits](docs/browser-commands.md) · [Capture file format](docs/discovery-manifest-format.md) · [Contributing](CONTRIBUTING.md)
