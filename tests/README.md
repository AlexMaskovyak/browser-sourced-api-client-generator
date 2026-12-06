# Choose a test for your change

Start Docker and run these commands from the repository root. The image build
can download dependencies. The Docker test containers use local fixture sites
with disposable accounts and records.

| What you changed | Command or procedure |
| --- | --- |
| A message dashboard, login or its generated read | `./scripts/test-message-site.sh` |
| The two-page collection example or cursor behavior | [Verify pagination](#verify-pagination) |
| A synthetic payroll site or the client generated from it | `./scripts/test-payroll-sites.sh` |
| Saved-session reads served from a separate API host | [Verify saved REST and GraphQL reads across hosts](#verify-saved-rest-and-graphql-reads-across-hosts) |
| The contributor tooling or a shared component | [Run the standards check](../README.md#run-tests-and-contributor-standards) and run the affected tests below. |
| Any change you are preparing to push | `./scripts/test-docker.sh` runs all fixture tests and a separate installed login and generation smoke check. |

## Verify pagination

1. Start Docker. From the repository root, run:

   ```sh
   ./scripts/test-message-site.sh --pagination
   ```

   This builds a local image and runs `acceptance/message_site/test_pagination.py`
   for installed behavior and `acceptance/message_site/test_pagination_readme.py`
   for the executable examples delivered with the wheel.
   The first build needs network access; tests use a disposable website on container
   loopback with external networking disabled. No real website or account is changed.
2. Require exit status zero and all cases to pass. For Python and CLI, the output
   shows expected ordered IDs from the backend snapshot beside the installed client's
   returned IDs. It also shows authenticated request results, a hashed cursor shared
   by the first response and second request, and the terminal `next_cursor: None`.
   The assertions compare records, order and exact requests, not just HTTP success.
3. On failure, inspect the first failing test and assertion. If the image build fails,
   check Docker and its network access, then rerun the same command. Missing proof or
   a setup failure does not establish that installed pagination works. Test failures
   return a nonzero status; do not treat a printed proof alone as a pass.

## Verify the payroll websites and generated clients

Start Docker and run the payroll checks from the repository root:

```sh
./scripts/test-payroll-sites.sh
```

The first build downloads dependencies. The checks run against disposable employee accounts with external networking disabled. Choose a smaller run when you need to locate a failure.

| Run | Behavior under test |
| --- | --- |
| `./scripts/test-payroll-sites.sh --sites` | Chromium can complete the employee workflows through each website. |
| `./scripts/test-payroll-sites.sh --clients` | The generator can capture those workflows and its installed Python package and CLI can perform them. |
| `./scripts/test-payroll-sites.sh` | Runs both sets of checks. |

The client tests compare each result with the running backend. They check both expense pages, details for a different expense, confirmation before creating a record, the paystub list and the selected PDF's bytes. The full capture includes a confirmed expense and a PDF download. The smaller `rest-reads` capture covers only expense and paystub reads. A failure to generate the full package blocks its installed checks even if the smaller package works. Check the reported generation error first. A successful website check alone covers only the browser workflow.

The website suite also checks these actions. [Read its fixture contract](acceptance/payroll_site/README.md).

| Action in the browser | What the test checks |
| --- | --- |
| Open **Submitted expenses** and go to the next page | The rows match the backend's ordered list across both pages. |
| Select an expense from that list | The detail request uses its ID and displays fields omitted from the list. |
| Review and confirm a new expense | Browsing and canceling leave the ledger unchanged. Unauthorized requests fail. One confirmation creates one expense with the entered values, which can be read back. |
| Open **Paystubs** | The rows match the employee's backend paystub records. |
| Download a paystub | The downloaded bytes match that selected paystub's original PDF. Other paystubs have different files. |

### Open both sites yourself

From the repository root, use Docker Compose to start both sites:

```sh
docker compose -f docker/payroll.compose.yaml up --build --wait
```

Open [REST payroll](http://localhost:18080/app) or [GraphQL payroll](http://localhost:18081/app) in Chrome. These localhost HTTP addresses need no certificate installation. Each protocol has its own disposable account and records. Use `localhost`, because Chrome accepts these sites' Secure session cookies on localhost.

Run the command for the site you selected to read its current credentials. These commands read data only:

REST credentials:

```sh
docker compose -f docker/payroll.compose.yaml exec rest cat /tmp/payroll/credentials.json
```

GraphQL credentials:

```sh
docker compose -f docker/payroll.compose.yaml exec graphql cat /tmp/payroll/credentials.json
```

Enter `username` and `password` in the first form, then enter `code` in the verification form. Credentials change when the service restarts. If sign-in fails, read them again from the same service whose URL you opened. If you started Compose with `-p <project-name>`, include that same option in every credentials, copy and stop command to address that project's containers.

Confirming an expense creates a record in memory on that site only. The GraphQL site returns a file URL for the selected paystub and the browser downloads the PDF with its signed-in session.

HTTPS remains available at [REST HTTPS](https://localhost:18443/app) and [GraphQL HTTPS](https://localhost:18444/app). Each HTTP and HTTPS pair shares the same credentials, sessions and records. To use HTTPS, copy the selected site's public test certificate authority (CA) and trust it in your test browser environment. This command reads the REST CA from the container and writes `payroll-rest-ca.crt` to the current directory.

```sh
docker compose -f docker/payroll.compose.yaml cp rest:/tmp/payroll/ca.crt ./payroll-rest-ca.crt
```

If a port is occupied, set `PAYROLL_REST_HTTP_PORT` or `PAYROLL_GRAPHQL_HTTP_PORT` for HTTP, or `PAYROLL_REST_PORT` or `PAYROLL_GRAPHQL_PORT` for HTTPS before starting Compose. Use the chosen port in the URL. The published ports accept connections only from this computer. The standalone server enables HTTP only when given `--http-port`; Compose supplies that option for manual browser use.

### Check the sign-in from your own Chrome installation

Leave both Docker sites running. Install Chrome and the project's development dependencies (`poetry sync --with dev`). From the repository root, run:

```sh
poetry run pytest -q host_tests/payroll/test_compose_sign_in.py
```

If you started Compose with `-p <project-name>`, set `PAYROLL_COMPOSE_PROJECT` to that name for the test. Expect two passing cases. Playwright opens each published sign-in page in a fresh Chrome session, enters a wrong password, retries with the site's current credentials, and compares the displayed expenses with the server response. This signs in and reads records. If Compose cannot find the services, check the project name and that both sites are running.

### Stop the sites

Stop both services and discard their records with this state-changing command:

```sh
docker compose -f docker/payroll.compose.yaml down
```

## Writing a test

Group test files by the capability they cover. Name the file and test for the
behavior they check. Give each test function a docstring that describes the
scenario and expected result. For example, a missing-record test should explain
that the installed client reports HTTP 404 after exactly one backend request.
Separate setup, the call under test, and assertions. Name the expected and
observed values so a failure tells the reader what differed.

Pytest checks for a nonempty docstring during collection and lists any test that needs one. A reviewer checks that the explanation matches the assertions. See the [contributor rules](../AGENTS.md).

## Review the change independently

Give a reviewer who did not implement the change the proposed commit, its base,
the expected behavior, and the test evidence. Use the actual PR base for stacked
changes. Ask the reviewer to do the following before approving:

1. Read the full diff against that base, including tests, fixtures, templates and
   documentation. Read the surrounding function when a diff only shows part of
   it. Check caller compatibility and the complete behavior change.
2. Read each changed function's main path in order. Ask for a focused, named
   helper if low-level detail interrupts the flow, even if the helper has one
   caller. Check that the name explains the step and that the helper has one
   job. Reuse an existing function when it already owns that behavior. Check
   that module constants used by a function or method enter through
   keyword-only defaults and that the body uses those parameters. Check that
   docstrings say what callers actually receive, including the meaning of
   an empty result or `None`.
3. Check that failing assertions identify the behavior that broke. Check other
   instances of recurring findings in the changed scope. For generated behavior,
   also verify that the tests still use the acceptance expectations established
   before implementation.
4. Record the reviewed commit and findings. Check that the test evidence
   identifies the tested commit and observed results. Renew the review after a
   code push.

## Assign independent agents

For a change to generated behavior, start each role in a new session without prior chat history.
Assign a different agent to each of the five roles below. The coordinator supplies the inputs and compares the results.

1. **Acceptance-test author.** Before implementation, send the [author's brief](../.agents/skills/acceptance-author/SKILL.md),
   the stage contract, a checkout of the base revision, the synthetic fixture and the test conventions.
   Keep proposed fixes out of the brief. Save the test revision and baseline result.
2. **Implementer.** Give the implementer the agreed contract, test and baseline result.
   The implementer can add unit tests to diagnose or prevent a component failure.
3. **Code reviewer.** Give the reviewer the agreed contract and the original acceptance
   expectations. Follow [Review the change independently](#review-the-change-independently).
4. **Generator runner.** Give the runner the tested revision and the fixture's public dashboard URL.
   Have them run the normal generator entry point and record a SHA-256 digest of the wheel or delivered package archive.
   Give each fixture run its own output directory, profile and request log so a retry cannot overwrite another run's evidence.
5. **Client user.** Send the [user's brief](../.agents/skills/client-consumer/SKILL.md), the generated distribution
   with its README, a clean working directory, the task and ordinary caller inputs. Include all files needed for the
   documented installation. Supply the runtime, dependency source, test certificate and private profile location as needed.
   Keep the generator checkout, tests, example solution and expected response out of the handoff.

For a generated read, change the fixture record after generation. Compare each installed interface's return value
and authenticated request with the backend's own records. Save the role assignments, tested revision, package digest,
commands and sanitized results. Record the first failed step and any checks that could not run.
Keep evidence for a particular run with the review or handoff. Commit the
repeatable test procedure and the fixtures needed to run it.

If the README requires coaching, fix the generated instructions, regenerate and give a new agent the revised distribution.
A scripted regression and a fresh user exercise answer different questions. Only the latter checks whether a reader can
work out the calls from the delivered instructions.

Use the linked assignments as repository skills or send them directly as briefs. Copy the client's brief into the
clean workspace so the user can follow it without opening the generator repository. The coordinator starts the
separate sessions. Loading both briefs in one session cannot establish independence.

## Acceptance tests

Read the result for the stage you are changing. A failed setup means later assertions in that test did not run. A skipped browser test outside Docker provides no sign-in evidence.

| Stage | Source | What must happen |
| --- | --- | --- |
| Test website and backend | `acceptance/message_site/test_fixture_controls.py` | Password and MFA control access. A changed record, unknown ID and expired session produce distinguishable results. The site supplies no API definition. |
| Sign-in | `acceptance/message_site/test_browser_sign_in.py` | The generator and installed client each open a fresh browser, complete both forms and receive the record fetched by the dashboard. |
| Capture | `acceptance/message_site/test_capture_contract.py` | The saved HTTP archive pairs the dashboard’s GET with its response. It retains argument names and field types while removing credentials and message values. |
| Inference | `acceptance/message_site/test_inference_contract.py` | The generator’s OpenAPI describes the GET, its string query argument and the JSON fields the backend returned. |
| Installed application | `acceptance/message_site/test_installed_client.py` | Python and CLI each request a different record from the one observed. The server log identifies the argument and each caller receives the subject set immediately before its call. Missing records and expired authorization fail with the expected errors. |

The installed-read regressions collect Python and CLI separately for two independent website variants: gzip-compressed JSON with the ordinary `message_id` argument, and uncompressed JSON with a query argument named `operation`. Each variant completes real dashboard capture, builds and installs a wheel, changes the backend subject after generation, and checks one authenticated request using the exact query name. The gzip fixture also checks raw response bytes, and browser capture checks the actual `Content-Encoding` header. These assertions prevent a test labeled gzip from silently exercising plain JSON. The ordinary baseline, missing-message and expired-session tests remain separate.

The dashboard is normal HTML and JavaScript. Its own fetch supplies the only message endpoint evidence to the generator. The acceptance driver supplies the dashboard URL, output directory and session directory, but no API path, argument name, schema, response sample or generated method name. Expected interface names are used only by the independently installed consumers after generation.

The [product plan](../PLAN.md) defines the public interface before implementation. For a new capability, an independent author writes the acceptance test and records the failure against the preceding revision. Implementers may add unit tests to narrow the cause. During review, name the first failing stage and the evidence used to identify it.

The parent-domain session case serves `app.fixture.test` over HTTPS on container loopback. Chromium must accept the login cookie issued for `fixture.test`. After it closes, the installed Python and CLI calls must each authenticate using the saved profile.

## Component and integration tests

Use these directories to locate regressions or run a smaller set while developing. From the repository root with its Poetry development dependencies installed, for example, `poetry run pytest tests/capture` exercises the recorder. Run `./scripts/test-docker.sh` for the complete suite, including tests that need a real browser or installed wheel.

| Directory | Input and output checked |
| --- | --- |
| `authentication/` | Browser startup, URL validation, confirmation and cleanup. |
| `capture/` | Network events become bounded request and response observations. |
| `discovery/` | Page links, navigation decisions and API definition candidates. |
| `inference/` | Recorded traffic and GraphQL documents become sanitized operation descriptions. |
| `contracts/` | Saved manifests preserve evidence and reject malformed or conflicting records. |
| `generation/` | The generator writes package files and keeps a login-capable client on interruption. |
| `runtime/` | Generated operation arguments, transports, redirects and error handling. |
| `integration/` | Multiple components together, including manifest-to-package commands, generated interfaces, zero-link login and one protected HTML read. |

Older component and integration tests retain their original coverage. Their presence does not establish that an independent author wrote them in advance. Use the independent installed-application test to judge the message-client milestone.

## Verify saved REST and GraphQL reads across hosts

Start Docker, then run this command from the repository root. It builds a local
test image and runs the installed Python and CLI cases for each protocol.

```sh
./scripts/test-docker.sh \
  tests/integration/test_public_auth_only_client.py::test_installed_read_uses_app_headers_observed_at_recorded_api_origin \
  tests/integration/test_public_auth_only_client.py::test_installed_openapi_read_uses_saved_cookie_at_sibling_host
```

The image build needs network access for dependencies. The test container uses
loopback with external networking disabled. It creates disposable credentials
and records. The app and API run on different HTTPS hostnames. After Chrome
closes, each installed caller must make one direct request with the shared
session cookie and no app-only cookie. The REST API checks the path and query
values on a GET. The REST case also verifies that empty and dot path values
fail before any request. The GraphQL API checks the body and both application
headers on a POST. Each test compares the output with current records in
server order.

Expect four passes. If the build fails, check that Docker is running and can
reach its dependency sources. If a test fails, read its first failing assertion
and the reported request or sign-in result, then rerun the same command.

GitHub runs this command as **Offline installed client** on pull requests to
`main`, merge queue candidates and pushes to `main`. To run the full Docker
suite locally, omit the test selector.
