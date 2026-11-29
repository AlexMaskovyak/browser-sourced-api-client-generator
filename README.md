# Browser-Sourced API Client Generator

Use a website from your own code when the work you want to automate normally takes a series of clicks. The generator builds a standalone Python package and command-line tool that call the same server operations as the website, even when the site publishes no API specification.

Sign in and show it a workflow, or let it explore. It observes what the browser sends and what the server returns, then turns supported REST requests and GraphQL operations into methods you can call with your own inputs. Running a supported write requires explicit authorization.

For example, the sample dashboard opens message `m1`. Once the generated client is installed and signed in, your script can read the current subject of message `m2` with the browser closed:

```python
from login_client import Client

message = Client().get_message(message_id="m2")
print(message.subject)
```

[Try it in Docker](#try-the-message-example-with-docker) · [Capture your own site](#capture-your-own-site) · [See a generated contract](#what-contract-do-i-get)

## Start here: website to client

Choose who should drive the browser. In all three modes, **you sign in**, complete any verification code, open the starting page, and press **Enter in the terminal**.

| What you want | Mode | What happens after that first Enter? | How does it stop? |
| --- | --- | --- | --- |
| <a id="capture-endpoints-manually-after-login"></a>**Record my clicks** | `discover` | Reload the page yourself. In the same tab, click through the screens you want. | Press **Enter again** to save and close. |
| <a id="find-service-definitions-on-the-current-page"></a>**Scan this one page** | `discover --auto` | Leave the browser alone. It reloads the page, watches requests for five seconds by default, then looks for API definitions. | It saves and closes when those checks finish. |
| <a id="explore-pages-and-discover-read-and-write-contracts"></a>**Explore linked pages** | `discover --explore` | Leave the browser alone. It follows eligible links and opens menus and dialogs, without submitting forms. | It finishes the walk when it runs out of actions or reaches its limits, checks for definitions, then saves and closes. |

For example, to capture an expense list and one detail screen yourself, choose **Record my clicks**. Open **Expenses**, select a record, then press **Enter** in the terminal. Your clicks are live. Clicking **Submit** on a real expense form can create an expense.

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

**What you can call.** The Docker example uses `website-client login` to generate the `Client().get_message(message_id="m2")` method shown above. The installed CLI exposes the same read:

```sh
login-client get-message --message-id m2
```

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

**4. Generate and install.** With one API marked `ready`, run:

```sh
poetry run website-client generate --manifest ./captures/walk/normalized.json --name site-client --output ./clients/site-client
cd clients/site-client
poetry install
poetry run site-client --help
```

Help lists the operations your own client exposes. If the API is marked `review_required`, inspect its inferred OpenAPI file before adding `--allow-inferred` to the generate command. For `blocked` or multiple APIs, [inspect the issues or select an API by ID](docs/discovery-pipeline.md#inspect-and-select-an-api).

## Other starting points

- [Generate a login client from the dashboard](docs/browser-commands.md#sign-in-and-generate-a-client)
- [Import a saved browser network recording](docs/browser-commands.md#use-an-existing-har-instead) or [supply your own API definition](docs/discovery-pipeline.md#connect-a-different-producer)
- [Use a generated client](docs/browser-commands.md#run-a-generated-client) or [sign it in](docs/browser-commands.md#log-into-a-generated-client)
- [Browser commands and limits](docs/browser-commands.md) · [Capture file format](docs/discovery-manifest-format.md) · [Contributing](CONTRIBUTING.md)
