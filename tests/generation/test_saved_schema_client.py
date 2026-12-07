"""Check the saved-session interface from a browser capture with a GraphQL schema."""

import ast
import http.server
import importlib
import json
import ssl
import subprocess
import sys
import threading
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import get_type_hints
from unittest.mock import MagicMock, Mock

import pytest
from graphql import GraphQLResolveInfo, build_schema, graphql_sync

from website_client.definitions import graphql_schema
from website_client.discovery import Discovery
from website_client.discovery_manifest import write_manifest
from website_client.manifest_capture import capture_manifest
from website_client.pipeline import generate_from_manifest

WEBSITE = "https://portal.example.test/dashboard"
API_PATH = "/api/graphql"
ENDPOINT = "https://records.example.test" + API_PATH
SESSION_COOKIE = "fixture_session=confirmed"
SCHEMA = "type Query { record(recordId: ID!): Record! } type Record { id: ID! title: String! }"
QUERY = "query GetRecord($recordId: ID!) { record(recordId: $recordId) { id title } }"
PACKAGE = "saved_schema_client"
DISTRIBUTION = "saved-schema-client"


@pytest.fixture
def schema_application(tmp_path: Path, *, api_endpoint: str = ENDPOINT) -> Path:
    """Generate the application for the published command checks.

    Args:
        tmp_path: Temporary directory for the generated package or HTTPS fixture files.
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
    """
    return generate_record_client(tmp_path, api_endpoint)


def generate_record_client(
    tmp_path: Path,
    endpoint: str,
    *,
    website: str = WEBSITE,
    schema: str = SCHEMA,
    query: str = QUERY,
    operation_name: str = "GetRecord",
    distribution_name: str = DISTRIBUTION,
) -> Path:
    """Generate the standalone Ariadne package from recorded website and API evidence.

    Args:
        tmp_path: Temporary directory for the generated package or HTTPS fixture files.
        endpoint: GraphQL endpoint to record in the generated client.
        website: Sign-in URL to record in the capture.
        schema: GraphQL schema document supplied to the generator.
        query: Captured GraphQL operation document.
        operation_name: Declared operation name sent in the captured request.
        distribution_name: Distribution name used to install or invoke the generated client.
    """
    discovery = Discovery()
    discovery.add(
        {
            "request": {
                "url": endpoint,
                "method": "POST",
                "postData": {"text": json.dumps({"operationName": operation_name, "query": query, "variables": {}})},
            },
            "response": {
                "status": 200,
                "content": {
                    "mimeType": "application/json",
                    "text": json.dumps({"data": {"record": {"id": "captured", "title": "Earlier value"}}}),
                },
            },
        }
    )
    discovery.record_definition("graphql-schema", graphql_schema(schema), endpoint)
    manifest = tmp_path / "capture.json"
    write_manifest(capture_manifest(discovery, discovery.files("browser", sign_in_url=website)), manifest)
    output = tmp_path / "generated"

    report = generate_from_manifest(manifest, output, distribution_name)

    assert report["generator"] == "ariadne-codegen", "Generation must use Ariadne when the capture includes a GraphQL schema."
    assert report["lineage"]["service"]["endpoint"] == endpoint, "Generation must keep the captured API endpoint."
    return output


def test_browser_schema_client_documents_the_saved_session_commands(
    schema_application: Path, *, distribution_name: str = DISTRIBUTION, package_name: str = PACKAGE
) -> None:
    """The recorded schema package documents login and argument-only CLI and Python reads.

    Args:
        schema_application: Generated package with a schema-backed API and a recorded sign-in URL.
        distribution_name: Distribution name used to install or invoke the generated client.
        package_name: Import name of the generated fixture client.
    """
    script = console_script(schema_application)
    readme = (schema_application / "README.md").read_text()

    assert script == f"{package_name}.public_cli:entrypoint", "The generated CLI must dispatch through the saved-session commands."
    assert f"{distribution_name} login\n" in readme, "The generated README must show the argument-free login command."
    assert f"{distribution_name} get-record --record-id" in readme, "The generated README must show how to select a record from the CLI."
    assert "from saved_schema_client import Client" in readme, "The generated README must show how to import the Python client."
    assert "Client().get_record(record_id=" in readme, "The generated README must show how to select a record from Python."


def test_schema_client_signs_in_and_reads_current_records(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    api_path: str = API_PATH,
    package_name: str = PACKAGE,
    session_cookie: str = SESSION_COOKIE,
    website_url: str = WEBSITE,
) -> None:
    """The CLI and typed Python facade use a saved session to read their caller's current record.

    Args:
        tmp_path: Temporary directory for the generated package or HTTPS fixture files.
        monkeypatch: Restores the generated package's import path, profile settings and browser substitute.
        capsys: Captures the generated login and read commands' JSON output.
        api_path: Fixture path that serves the recorded API operation.
        package_name: Import name of the generated fixture client.
        session_cookie: Synthetic cookie that authorizes the fixture request.
        website_url: Recorded sign-in URL of the synthetic website.
    """
    server, records, api_requests, certificate = start_record_service(tmp_path)
    try:
        api_endpoint = f"https://127.0.0.1:{server.server_port}{api_path}"
        generated_project = generate_record_client(tmp_path, api_endpoint)
        installed_command = console_script(generated_project)
        monkeypatch.syspath_prepend(str(generated_project))
        monkeypatch.setenv("WEBSITE_CLIENT_PROFILE", str(tmp_path / "private-profile"))
        monkeypatch.setenv("NODE_EXTRA_CA_CERTS", str(certificate))
        monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
        browser_module = importlib.import_module(f"{package_name}.browser")
        sign_in_browser = confirmed_browser()
        monkeypatch.setattr(browser_module, "BrowserSession", sign_in_browser)

        run_console_script(installed_command, ["login"], monkeypatch)
        login_report = json.loads(capsys.readouterr().out)
        expected_login_report = {"authentication": "user-confirmed", "sessionClosed": True}

        assert login_report == expected_login_report, "Installed login must confirm sign-in and report that Chrome closed."
        assert sign_in_browser.call_args.args[0] == website_url, "Installed login must open the recorded sign-in website."
        assert not api_requests, "Installed login must finish without calling the recorded GraphQL operation."
        sign_in_browser.side_effect = AssertionError("A saved-session read opened a browser.")

        records["cli-choice"] = "Current CLI title"
        expected_cli_result = {"record": {"id": "cli-choice", "title": records["cli-choice"]}}

        run_console_script(installed_command, ["get-record", "--record-id", "cli-choice"], monkeypatch)
        cli_result = json.loads(capsys.readouterr().out)

        assert cli_result == expected_cli_result, "The CLI must return the current record for the supplied --record-id."

        records["python-choice"] = "Current Python title"
        package = importlib.import_module(package_name)
        upstream_model = importlib.import_module(f"{package_name}.get_record").GetRecord
        client = package.Client()
        read_record = client.get_record
        method_annotations = get_type_hints(read_record)
        expected_record = ("python-choice", records["python-choice"])

        result = read_record(record_id="python-choice")

        assert method_annotations.get("record_id") is str, "The public Python method must annotate record_id as str."
        assert method_annotations.get("return") is upstream_model, "The public Python method must declare the generated GetRecord response type."
        assert "record_id: Value for $recordId (ID!)." in (read_record.__doc__ or ""), "The Python method must document its GraphQL record ID argument."
        assert isinstance(result, upstream_model), "The Python method must return a validated GetRecord model."
        assert (result.record.id, result.record.title) == expected_record, "The Python method must return the current record for the supplied record_id."

        expected_api_requests = [
            (api_path, session_cookie, "GetRecord", {"recordId": "cli-choice"}),
            (api_path, session_cookie, "GetRecord", {"recordId": "python-choice"}),
        ]
        assert api_requests == expected_api_requests, "Each interface must send one authenticated GetRecord request with its own ID, in call order."
        assert sign_in_browser.call_count == 1, "Only the installed login command may open a browser."
    finally:
        server.shutdown()
        server.server_close()
        for module in tuple(sys.modules):
            if module == package_name or module.startswith(f"{package_name}."):
                del sys.modules[module]


def test_schema_saved_read_preserves_required_response_type_discriminator(tmp_path: Path, *, api_endpoint: str = ENDPOINT, package_name: str = PACKAGE) -> None:
    """A required type selection from Ariadne reaches the recorded request contract.

    Args:
        tmp_path: Temporary output for the schema-backed union response client.
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
        package_name: Import name of the generated fixture client.
    """
    schema = "type Query { result: Result! } union Result = Record | Folder type Record { id: ID! } type Folder { name: String! }"
    query = "query Search { result { ... on Record { id } ... on Folder { name } } }"
    output = generate_record_client(tmp_path, api_endpoint, schema=schema, query=query, operation_name="Search")
    operation = json.loads((output / package_name / "_operations.json").read_text())["Search"]
    assert "__typename" in operation["document"], "The saved query must include the type field Ariadne needs to parse union results."


def test_schema_documents_names_that_collide_with_sdk_locals(tmp_path: Path, *, api_endpoint: str = ENDPOINT, package_name: str = PACKAGE) -> None:
    """Publish names that Ariadne adjusts when building the Python method.

    Args:
        tmp_path: Temporary directory for the generated schema client.
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
        package_name: Import name of the generated fixture client.
    """
    schema = "type Query { label(query: String, variables: String): String }"
    query = "query List($query: String, $variables: String) { label(query: $query, variables: $variables) }"

    output = generate_record_client(tmp_path, api_endpoint, schema=schema, query=query, operation_name="List")

    client_source = (output / package_name / "client.py").read_text()
    method = next(node for node in ast.walk(ast.parse(client_source)) if isinstance(node, ast.FunctionDef) and node.name == "list_")
    method_docstring = ast.get_docstring(method)
    assert method_docstring is not None, "The generated Python method must document the captured arguments."
    assert "query: Value for $query" in method_docstring, "The captured $query variable must keep its own Python argument description."
    assert "variables: Value for $variables" in method_docstring, "The captured $variables variable must keep its own Python argument description."


def console_script(output: Path, *, distribution_name: str = DISTRIBUTION) -> str:
    """Read the command the wheel exposes without assuming which metadata table holds it.

    Args:
        output: Generated package directory containing pyproject.toml.
        distribution_name: Distribution name used to install or invoke the generated client.
    """
    metadata = tomllib.loads((output / "pyproject.toml").read_text())
    scripts = metadata["project"].get("scripts") or metadata.get("tool", {}).get("poetry", {}).get("scripts", {})
    return scripts[distribution_name]


def run_console_script(script: str, arguments: list[str], monkeypatch: pytest.MonkeyPatch, *, distribution_name: str = DISTRIBUTION) -> None:
    """Invoke the generated console entry point with the same arguments as the installed command.

    Args:
        script: Console entry point in module:function form.
        arguments: Arguments to pass to the generated command.
        monkeypatch: Temporarily installs the command name and arguments in sys.argv.
        distribution_name: Distribution name used to install or invoke the generated client.
    """
    module, separator, entrypoint = script.partition(":")
    assert separator, "The console script must identify its module and callable using module:callable syntax."
    monkeypatch.setattr(sys, "argv", [distribution_name, *arguments])
    with pytest.raises(SystemExit) as exit_status:
        getattr(importlib.import_module(module), entrypoint)()
    assert exit_status.value.code == 0, f"The generated CLI must succeed for {arguments!r}."


def confirmed_browser(*, api_path: str = API_PATH) -> Mock:
    """Provide only the storage state a completed sign-in leaves on the device.

    Args:
        api_path: Fixture path that serves the recorded API operation.
    """
    cookie = {
        "name": "fixture_session",
        "value": "confirmed",
        "domain": "127.0.0.1",
        "path": api_path,
        "expires": -1,
        "httpOnly": True,
        "secure": True,
        "sameSite": "Lax",
    }
    state = {"cookies": [cookie], "origins": []}
    session = SimpleNamespace(
        confirm_login=Mock(),
        _page=SimpleNamespace(remove_listener=Mock()),
        _context=SimpleNamespace(storage_state=Mock(return_value=state)),
    )
    return Mock(return_value=MagicMock(__enter__=Mock(return_value=session), __exit__=Mock(return_value=False)))


def start_record_service(
    tmp_path: Path, *, schema_source: str = SCHEMA
) -> tuple[http.server.ThreadingHTTPServer, dict[str, str], list[tuple[str, str | None, str | None, dict[str, str]]], Path]:
    """Serve an authenticated GraphQL endpoint over HTTPS and record its incoming requests.

    Args:
        tmp_path: Temporary directory to write the fixture HTTPS certificate and key.
        schema_source: Source text of the synthetic GraphQL schema.
    """
    records = {}
    requests = []
    schema = build_schema(schema_source)

    def record(_info: GraphQLResolveInfo, recordId: str) -> dict[str, str]:
        """Resolve the selected ID against records set independently by the test.

        Args:
            _info: GraphQL resolver context, unused because the fixture owns the records.
            recordId: ID selected by the request.
        """
        return {"id": recordId, "title": records[recordId]}

    class RecordHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self, *, api_path: str = API_PATH, recorded_query: str = QUERY, session_cookie: str = SESSION_COOKIE) -> None:
            """Accept only signed-in queries to the recorded HTTPS API path.

            Args:
                api_path: Fixture path that serves the recorded API operation.
                recorded_query: Query document used by the synthetic application.
                session_cookie: Synthetic cookie that authorizes the fixture request.
            """
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            cookie = self.headers.get("Cookie")
            requests.append((self.path, cookie, body.get("operationName"), body.get("variables")))
            if self.path != api_path or cookie != session_cookie:
                self.send_error(403)
                return
            if body["query"] != recorded_query:
                self.send_error(400)
                return
            response = graphql_sync(
                schema,
                body["query"],
                operation_name=body.get("operationName"),
                variable_values=body.get("variables"),
                root_value={"record": record},
            )
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(response.formatted).encode())

        def log_message(self, *_args: object) -> None:
            """Keep routine HTTP logs out of the test console output.

            Args:
                _args: HTTP server log format and values, ignored by the fixture.
            """

    key = tmp_path / "server.key"
    certificate = tmp_path / "ca.crt"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-keyout",
            str(key),
            "-out",
            str(certificate),
        ],
        check=True,
        capture_output=True,
        timeout=20,
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RecordHandler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, records, requests, certificate
