"""Check the saved-session interface from a browser capture with a GraphQL schema."""

import http.server
import importlib
import json
import ssl
import subprocess
import sys
import threading
import tomllib
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from graphql import build_schema, graphql_sync

from website_client.bundle_capture import capture_manifest
from website_client.definitions import graphql_schema
from website_client.discovery import Discovery
from website_client.discovery_manifest import write_manifest
from website_client.pipeline import generate_bundle

WEBSITE = "https://portal.example.test/dashboard"
API_PATH = "/api/graphql"
ENDPOINT = "https://records.example.test" + API_PATH
SESSION_COOKIE = "fixture_session=confirmed"
SCHEMA = "type Query { record(recordId: ID!): Record! } type Record { id: ID! title: String! }"
QUERY = "query GetRecord($recordId: ID!) { record(recordId: $recordId) { id title } }"
PACKAGE = "saved_schema_client"
DISTRIBUTION = "saved-schema-client"


@pytest.fixture
def schema_application(tmp_path):
    """Generate the application for the published command checks."""
    return generate_record_client(tmp_path, ENDPOINT)


def generate_record_client(tmp_path, endpoint, *, website=WEBSITE, schema=SCHEMA, query=QUERY, operation_name="GetRecord"):
    """Generate the standalone Ariadne package from recorded website and API evidence."""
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

    report = generate_bundle(manifest, output, DISTRIBUTION)

    assert report["generator"] == "ariadne-codegen"
    assert report["lineage"]["service"]["endpoint"] == endpoint
    return output


def test_browser_schema_client_documents_the_saved_session_commands(schema_application):
    """The recorded schema package documents login and argument-only CLI and Python reads."""
    script = console_script(schema_application)
    readme = (schema_application / "README.md").read_text()

    assert script == f"{PACKAGE}.public_cli:entrypoint"
    assert f"{DISTRIBUTION} login\n" in readme
    assert f"{DISTRIBUTION} get-record --record-id" in readme
    assert "from saved_schema_client import Client" in readme
    assert "Client().get_record(record_id=" in readme


def test_schema_client_signs_in_and_reads_current_records(tmp_path, monkeypatch, capsys):
    """The CLI and typed Python facade use a saved session to read their caller's current record."""
    server, records, requests, certificate = start_record_service(tmp_path)
    try:
        website = WEBSITE
        endpoint = f"https://127.0.0.1:{server.server_port}{API_PATH}"
        output = generate_record_client(tmp_path, endpoint, website=website)
        script = console_script(output)
        monkeypatch.syspath_prepend(str(output))
        monkeypatch.setenv("WEBSITE_CLIENT_PROFILE", str(tmp_path / "private-profile"))
        monkeypatch.setenv("NODE_EXTRA_CA_CERTS", str(certificate))
        browser_module = importlib.import_module(f"{PACKAGE}.browser")
        browser = confirmed_browser()
        monkeypatch.setattr(browser_module, "BrowserSession", browser)

        run_console_script(script, ["login"], monkeypatch)
        assert json.loads(capsys.readouterr().out) == {"authentication": "user-confirmed", "sessionClosed": True}
        assert browser.call_args.args[0] == website
        assert requests == []
        browser.side_effect = AssertionError("A saved-session read opened a browser")

        records["cli-choice"] = "Current CLI title"
        run_console_script(script, ["get-record", "--record-id", "cli-choice"], monkeypatch)
        cli_result = json.loads(capsys.readouterr().out)
        assert cli_result == {"record": {"id": "cli-choice", "title": records["cli-choice"]}}

        records["python-choice"] = "Current Python title"
        package = importlib.import_module(PACKAGE)
        upstream_model = importlib.import_module(f"{PACKAGE}.get_record").GetRecord
        result = package.Client().get_record(record_id="python-choice")
        assert isinstance(result, upstream_model)
        assert (result.record.id, result.record.title) == ("python-choice", records["python-choice"])

        assert requests == [
            (API_PATH, SESSION_COOKIE, "GetRecord", {"recordId": "cli-choice"}),
            (API_PATH, SESSION_COOKIE, "GetRecord", {"recordId": "python-choice"}),
        ]
        browser.assert_called_once()
    finally:
        server.shutdown()
        server.server_close()
        for module in tuple(sys.modules):
            if module == PACKAGE or module.startswith(f"{PACKAGE}."):
                del sys.modules[module]


def test_schema_saved_read_preserves_required_response_type_discriminator(tmp_path):
    """A required type selection from Ariadne reaches the recorded request contract."""
    schema = "type Query { result: Result! } union Result = Record | Folder type Record { id: ID! } type Folder { name: String! }"
    query = "query Search { result { ... on Record { id } ... on Folder { name } } }"
    output = generate_record_client(tmp_path, ENDPOINT, schema=schema, query=query, operation_name="Search")
    operation = json.loads((output / PACKAGE / "_operations.json").read_text())["Search"]
    assert "__typename" in operation["document"]


def console_script(output):
    """Read the command the wheel exposes without assuming which metadata table holds it."""
    metadata = tomllib.loads((output / "pyproject.toml").read_text())
    scripts = metadata["project"].get("scripts") or metadata.get("tool", {}).get("poetry", {}).get("scripts", {})
    return scripts[DISTRIBUTION]


def run_console_script(script, arguments, monkeypatch):
    """Invoke the generated console entry point with the same arguments as the installed command."""
    module, separator, entrypoint = script.partition(":")
    assert separator
    monkeypatch.setattr(sys, "argv", [DISTRIBUTION, *arguments])
    with pytest.raises(SystemExit) as exit_status:
        getattr(importlib.import_module(module), entrypoint)()
    assert exit_status.value.code == 0


def confirmed_browser():
    """Provide only the storage state a completed sign-in leaves on the device."""
    cookie = {
        "name": "fixture_session",
        "value": "confirmed",
        "domain": "127.0.0.1",
        "path": API_PATH,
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


def start_record_service(tmp_path):
    """Serve an authenticated GraphQL endpoint over HTTPS and record its incoming requests."""
    records = {}
    requests = []
    schema = build_schema(SCHEMA)

    def record(_info, recordId):
        """Resolve the selected ID against records set independently by the test."""
        return {"id": recordId, "title": records[recordId]}

    class RecordHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            """Accept only signed-in queries to the recorded HTTPS API path."""
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            cookie = self.headers.get("Cookie")
            requests.append((self.path, cookie, body.get("operationName"), body.get("variables")))
            if self.path != API_PATH or cookie != SESSION_COOKIE:
                self.send_error(403)
                return
            if body["query"] != QUERY:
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

        def log_message(self, *_args):
            """Keep routine HTTP logs out of the test console output."""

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
