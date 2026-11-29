"""Real browser requests survive saved HAR capture and installed client calls."""

import http.server
import json
import os
import ssl
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from website_client.pipeline import generate_bundle

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
BROWSER_PATH = "/work/docker/test-chromium.sh"
pytestmark = pytest.mark.skipif(not Path(BROWSER_PATH).is_file(), reason="Requires the repository's installed-wheel Chromium test container")

STATUS_QUERY = """query  ReadStatus {
  status
}
"""
# Deliberate spacing and Z-before-A fragments distinguish source from a reprinted AST.
RECORD_QUERY = """query  FindRecord($id: ID!, $limit: Int!) {
  result(id: $id, limit: $limit) { ...ZRecord }
}

fragment ZRecord on Record { id   ...AName }
fragment AName on Record { name }
"""
OBSERVED_FIELD_ORDER = ["operationName", "variables", "query"]
PRIVATE_CAPTURE_MARKERS = ("captured-variable-marker", "captured-response-id-marker", "captured-response-name-marker")


@dataclass
class GraphqlCapture:
    """Keep independent browser receipts, saved capture files and mutable backend data."""

    url: str
    directory: Path
    requests: list = field(default_factory=list)
    browser_requests: dict = field(default_factory=dict)
    current_record: dict = field(default_factory=lambda: {"id": PRIVATE_CAPTURE_MARKERS[1], "name": PRIVATE_CAPTURE_MARKERS[2]})


@pytest.fixture(scope="module")
def captured_browser_graphql(tmp_path_factory):
    """Use the public discover command to record two ordinary button-triggered GraphQL requests."""
    root = tmp_path_factory.mktemp("browser-graphql-request-fidelity")
    with pytest.MonkeyPatch.context() as patch:
        patch.syspath_prepend("/work/docker")
        patch.setenv("HOME", str(root))
        patch.setenv("SSL_CERT_FILE", str(root / "ca.crt"))
        from fixture_site import prepare_tls
        from terminal_command import Command, eventually

        certificate, key = prepare_tls(root)
        site = GraphqlCapture("", root / "capture")
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), graphql_handler(site))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate, key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        site.url = f"https://127.0.0.1:{server.server_port}/app"
        command = Command(site, discover_output=site.directory)
        try:
            eventually(command.ready)
            command.connect()
            os.write(command.terminal, b"\n")

            def capture_started():
                """Wait for the public prompt before asking the website to read data."""
                command.pump()
                return "Capture started." in command.output

            eventually(capture_started)
            page = command.connection.page
            for button, operation_name in (("Read status", "ReadStatus"), ("Read record", "FindRecord")):
                with page.expect_request("**/graphql") as outgoing, page.expect_response("**/graphql") as incoming:
                    page.get_by_role("button", name=button, exact=True).click()
                assert incoming.value.status == 200
                expected_data = {"status": "ready"} if operation_name == "ReadStatus" else {"result": site.current_record}
                assert incoming.value.json() == {"data": expected_data}
                request = outgoing.value
                browser_receipt = (request.method, urlsplit(request.url).path, request.post_data_buffer, request.headers["content-type"])
                assert browser_receipt == site.requests[-1]
                site.browser_requests[operation_name] = browser_receipt
            os.write(command.terminal, b"\n")
            assert command.wait() == 0, command.output
            command.cleanup_verified()
            assert len(site.requests) == 2
            (root / "discover-command.txt").write_text(command.output)
            (root / "browser-receipts.json").write_text(json.dumps({name: receipt_dict(receipt) for name, receipt in site.browser_requests.items()}, indent=2))
            yield site
        finally:
            (root / "backend-receipts.json").write_text(json.dumps([receipt_dict(receipt) for receipt in site.requests], indent=2))
            command.stop()
            server.shutdown()
            server.server_close()
            worker.join()


def graphql_handler(site):
    """Build a local HTTPS handler that records raw POST bytes without requiring sign-in."""

    class Handler(http.server.BaseHTTPRequestHandler):
        """Serve the fixture's own HTML and script, and answer its GraphQL reads."""

        def log_message(self, *_arguments):
            """Suppress routine local server output."""

        def do_GET(self):
            """Serve the ordinary page and button handlers without publishing an API schema."""
            files = {"/app": ("html", "text/html"), "/app.js": ("js", "text/javascript")}
            if self.path not in files:
                self.send_response(404)
                self.end_headers()
                return
            extension, content_type = files[self.path]
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.end_headers()
            self.wfile.write((FIXTURES / ("graphql-request-fidelity." + extension)).read_bytes())

        def do_POST(self):
            """Keep the received bytes and return the backend's current record or public status."""
            raw_body = self.rfile.read(int(self.headers["Content-Length"]))
            site.requests.append((self.command, self.path, raw_body, self.headers["Content-Type"]))
            payload = json.loads(raw_body)
            data = {"status": "ready"} if payload["operationName"] == "ReadStatus" else {"result": dict(site.current_record)}
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"data": data}).encode())

    return Handler


def test_saved_har_preserves_browser_graphql_requests_and_redacts_values(captured_browser_graphql):
    """On-disk HAR preserves safe browser bytes, query text and field order while removing observed private values."""
    site = captured_browser_graphql
    har_text = (site.directory / "capture.har").read_text()
    saved_entries = json.loads(har_text)["log"]["entries"]
    saved_requests = {json.loads(entry["request"]["postData"]["text"])["operationName"]: entry["request"] for entry in saved_entries}

    for operation_name, expected_query in (("ReadStatus", STATUS_QUERY), ("FindRecord", RECORD_QUERY)):
        browser_method, browser_path, browser_bytes, browser_media_type = site.browser_requests[operation_name]
        browser_payload = json.loads(browser_bytes)
        saved_request = saved_requests[operation_name]
        saved_payload = json.loads(saved_request["postData"]["text"])
        assert (browser_method, browser_path) == ("POST", "/graphql")
        assert (saved_request["method"], urlsplit(saved_request["url"]).path) == (browser_method, browser_path)
        assert saved_request["postData"]["mimeType"] == browser_media_type == "application/json"
        assert saved_request["headers"] == []
        assert browser_payload["query"] == expected_query
        assert saved_payload["query"] == browser_payload["query"]
        assert list(saved_payload) == list(browser_payload) == OBSERVED_FIELD_ORDER
        assert saved_payload["variables"] == {}
        if operation_name == "FindRecord":
            assert browser_payload["variables"] == {"id": PRIVATE_CAPTURE_MARKERS[0], "limit": 2}

    for private_marker in PRIVATE_CAPTURE_MARKERS:
        assert private_marker not in har_text
        assert private_marker not in (site.directory / "manifest.json").read_text()
    safe_saved_bytes = saved_requests["ReadStatus"]["postData"]["text"].encode("utf-8")
    assert safe_saved_bytes == site.browser_requests["ReadStatus"][2]


@pytest.fixture(scope="module")
def installed_captured_graphql(captured_browser_graphql):
    """Generate from the saved public capture and install the wheel into a clean environment."""
    root = captured_browser_graphql.directory.parent
    project = root / "generated"
    generate_bundle(captured_browser_graphql.directory / "manifest.json", project, "fidelity-client")
    run_checked([sys.executable, "-m", "pip", "wheel", "--no-deps", "--wheel-dir", str(project / "dist"), str(project)], root)
    environment = root / "installed"
    run_checked([sys.executable, "-m", "venv", str(environment)], root)
    python = environment / "bin/python"
    wheel = next((project / "dist").glob("*.whl"))
    run_checked([str(python), "-m", "pip", "install", str(wheel)], root)
    consumer = root / "consumer"
    consumer.mkdir()
    return python, environment, consumer


@pytest.mark.parametrize("interface", ["python", "cli"])
def test_installed_graphql_post_preserves_browser_bytes_and_fresh_variables(installed_captured_graphql, captured_browser_graphql, interface):
    """Each installed interface preserves the public browser body bytes and sends fresh caller variables for a private read."""
    python, environment, consumer = installed_captured_graphql
    site = captured_browser_graphql
    url = site.url.rsplit("/", 1)[0] + "/graphql"
    site.current_record = {"id": "caller-record", "name": "Changed after generation for " + interface}
    caller_variables = {"id": site.current_record["id"], "limit": 9}
    saved_entries = json.loads((site.directory / "capture.har").read_text())["log"]["entries"]
    saved_requests = {json.loads(entry["request"]["postData"]["text"])["operationName"]: entry["request"] for entry in saved_entries}
    for operation_name, variables, expected_data in (
        ("ReadStatus", {}, {"status": "ready"}),
        ("FindRecord", caller_variables, {"result": site.current_record}),
    ):
        input_path = consumer / "variables.json"
        input_path.write_text(json.dumps(variables))
        if interface == "python":
            script = consumer / "read_record.py"
            script.write_text(
                "import json, pathlib, sys\n"
                "import fidelity_client\n"
                "assert pathlib.Path(fidelity_client.__file__).is_relative_to(pathlib.Path(sys.prefix))\n"
                "with fidelity_client.Client(sys.argv[1]) as client:\n"
                "    method = client.read_status if sys.argv[2] == 'ReadStatus' else client.find_record\n"
                "    print(json.dumps(method(**json.loads(pathlib.Path(sys.argv[3]).read_text()))))\n"
            )
            arguments = [str(python), str(script), url, operation_name, str(input_path)]
        else:
            arguments = [str(environment / "bin/fidelity-client"), operation_name, "--url", url, "--input", str(input_path)]
        requests_before = len(site.requests)

        result = run_checked(arguments, consumer)

        assert json.loads(result.stdout) == expected_data
        assert len(site.requests) == requests_before + 1
        observed_method, observed_path, observed_bytes, observed_media_type = site.requests[-1]
        browser_method, browser_path, browser_bytes, browser_media_type = site.browser_requests[operation_name]
        saved_request = saved_requests[operation_name]
        saved_payload = json.loads(saved_request["postData"]["text"])
        observed_payload, browser_payload = json.loads(observed_bytes), json.loads(browser_bytes)
        assert (observed_method, observed_path) == (browser_method, browser_path) == (saved_request["method"], urlsplit(saved_request["url"]).path)
        assert observed_media_type == browser_media_type == saved_request["postData"]["mimeType"] == "application/json"
        assert observed_payload["variables"] == variables
        assert observed_payload["operationName"] == operation_name
        assert observed_payload["query"] == browser_payload["query"] == saved_payload["query"]
        assert list(observed_payload) == list(browser_payload) == list(saved_payload) == OBSERVED_FIELD_ORDER
        if operation_name == "ReadStatus":
            assert observed_bytes == browser_bytes == saved_request["postData"]["text"].encode("utf-8")
        else:
            assert observed_payload["variables"] != browser_payload["variables"]


def receipt_dict(receipt):
    """Store a synthetic raw request body as UTF-8 text that can be compared after the test exits."""
    method, path, raw_body, media_type = receipt
    return {"method": method, "path": path, "rawBodyUtf8": raw_body.decode("utf-8"), "mediaType": media_type}


def run_checked(arguments, directory):
    """Run setup or installed calls without importing from the generator checkout."""
    environment = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    if Path("/opt/client-wheels").is_dir():
        environment.update(PIP_NO_INDEX="1", PIP_FIND_LINKS="/opt/client-wheels")
    result = subprocess.run(arguments, cwd=directory, env=environment, capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stdout + result.stderr
    return result
