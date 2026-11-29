"""Captured GraphQL source and JSON field order survive wheel installation."""

import http.server
import json
import os
import subprocess
import sys
import sysconfig
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from website_client.bundle_capture import capture_bundle
from website_client.capture import NetworkCapture
from website_client.discovery_manifest import write_bundle
from website_client.pipeline import generate_bundle

# Deliberate spacing and Z-before-A fragments distinguish source from a reprinted AST.
CAPTURED_QUERY = """query  FindRecord($id: ID!, $limit: Int!) {
  result(id: $id, limit: $limit) { ...ZRecord }
}

fragment ZRecord on Record { id   ...AName }
fragment AName on Record { name }
"""
OBSERVED_FIELD_ORDER = ["variables", "operationName", "query"]


@pytest.fixture(scope="module")
def installed_captured_graphql(tmp_path_factory):
    """Capture a synthetic browser exchange and install its generated wheel outside the source tree."""
    root = tmp_path_factory.mktemp("graphql-request-fidelity")
    observed_payload = {
        "variables": {"id": "observed-record", "limit": 2},
        "operationName": "FindRecord",
        "query": CAPTURED_QUERY,
    }
    connection = Mock()
    connection.call.return_value = {"body": json.dumps({"data": {"result": {"id": "observed-record", "name": "Observed"}}})}
    session = SimpleNamespace(_connection=connection, _origin=("example.test", 443))
    capture = NetworkCapture(session)
    capture.event(
        "Network.requestWillBeSent",
        {
            "requestId": "record-read",
            "documentURL": "https://example.test/app",
            "type": "Fetch",
            "request": {"url": "https://example.test/graphql", "method": "POST", "postData": json.dumps(observed_payload)},
        },
    )
    capture.event(
        "Network.responseReceived",
        {"requestId": "record-read", "response": {"status": 200, "mimeType": "application/json"}},
    )
    capture.event("Network.loadingFinished", {"requestId": "record-read"})
    discovery = capture.discovery
    manifest = root / "captured.json"
    write_bundle(capture_bundle(discovery, discovery.files("browser")), manifest)
    project = root / "generated"
    generate_bundle(manifest, project, "fidelity-client")

    run_checked([sys.executable, "-c", "from poetry.core.masonry.api import build_wheel; build_wheel('dist')"], project)
    environment = root / "installed"
    # Reuse the test runtime's dependencies while installing the generated wheel itself.
    run_checked([sys.executable, "-m", "venv", "--system-site-packages", str(environment)], root)
    # A nested venv inherits the base interpreter's packages, so add this test venv's dependencies too.
    site_packages = next((environment / "lib").glob("python*/site-packages"))
    (site_packages / "test-runtime-dependencies.pth").write_text(sysconfig.get_path("purelib") + "\n")
    python = environment / "bin/python"
    wheel = next((project / "dist").glob("*.whl"))
    run_checked([str(python), "-m", "pip", "install", "--no-index", "--no-deps", str(wheel)], root)
    consumer = root / "consumer"
    consumer.mkdir()
    return python, environment, consumer


@pytest.fixture
def recorded_graphql_server():
    """Record ordinary POST requests and return the backend's current synthetic record."""
    requests = []
    record = {"id": "caller-record", "name": "Changed after generation"}

    class Handler(http.server.BaseHTTPRequestHandler):
        """Accept a GraphQL read without adding header or authorization requirements."""

        def log_message(self, *_arguments):
            """Suppress routine local server output."""

        def do_POST(self):
            """Record the transmitted body and send the current backend record."""
            requests.append((self.command, self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"data": {"result": record}}).encode())

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/graphql", requests, record
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


@pytest.mark.parametrize("interface", ["python", "cli"])
@pytest.mark.parametrize("preserved_part", ["query-source", "json-field-order"])
def test_installed_graphql_post_preserves_captured_source_and_envelope_order(installed_captured_graphql, recorded_graphql_server, interface, preserved_part):
    """Each installed interface sends exact safe query text and observed field order with fresh caller variables."""
    python, environment, consumer = installed_captured_graphql
    url, requests, current_record = recorded_graphql_server
    caller_variables = {"id": current_record["id"], "limit": 9}
    if interface == "python":
        script = consumer / "read_record.py"
        script.write_text(
            "import json, pathlib, sys\n"
            "import fidelity_client\n"
            "assert pathlib.Path(fidelity_client.__file__).is_relative_to(pathlib.Path(sys.prefix))\n"
            "with fidelity_client.Client(sys.argv[1]) as client:\n"
            "    print(json.dumps(client.find_record(id=sys.argv[2], limit=9)))\n"
        )
        arguments = [str(python), str(script), url, current_record["id"]]
    else:
        input_path = consumer / "variables.json"
        input_path.write_text(json.dumps(caller_variables))
        arguments = [str(environment / "bin/fidelity-client"), "FindRecord", "--url", url, "--input", str(input_path)]

    result = run_checked(arguments, consumer)

    assert json.loads(result.stdout) == {"result": current_record}
    assert len(requests) == 1
    observed_method, observed_path, observed_payload = requests[0]
    assert (observed_method, observed_path) == ("POST", "/graphql")
    assert observed_payload["variables"] == caller_variables
    assert observed_payload["operationName"] == "FindRecord"
    if preserved_part == "query-source":
        assert observed_payload["query"] == CAPTURED_QUERY
    else:
        assert list(observed_payload) == OBSERVED_FIELD_ORDER


def run_checked(arguments, directory):
    """Run a setup or consumer command without importing from the generator checkout."""
    environment = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    result = subprocess.run(arguments, cwd=directory, env=environment, capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stdout + result.stderr
    return result
