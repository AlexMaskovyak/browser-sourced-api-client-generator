"""Real browser requests survive saved HAR capture and installed client calls."""

import http.server
import json
import os
import shutil
import ssl
import subprocess
import sys
import threading
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from website_client.pipeline import generate_from_manifest

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
COMMAND_TIMEOUT_SECONDS = 90
OFFLINE_PACKAGE_DIRECTORY = Path("/opt/client-wheels")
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


GraphqlReceipt = tuple[str, str, bytes, str]


@dataclass
class GraphqlCapture:
    """Keep independent browser receipts, saved capture files and mutable backend data."""

    url: str
    directory: Path
    current_record: dict[str, str]
    requests: list[GraphqlReceipt] = field(default_factory=list)
    browser_requests: dict[str, GraphqlReceipt] = field(default_factory=dict)


@pytest.fixture(scope="module")
def captured_browser_graphql(
    tmp_path_factory: pytest.TempPathFactory, *, private_capture_markers: tuple[str, ...] = PRIVATE_CAPTURE_MARKERS
) -> Iterator[GraphqlCapture]:
    """Use the public discover command to record two ordinary button-triggered GraphQL requests.

    Args:
        tmp_path_factory: Creates the fixture's capture, certificate and evidence directories.
        private_capture_markers: Synthetic captured values that must stay out of exported files.
    """
    root = tmp_path_factory.mktemp("browser-graphql-request-fidelity")
    with pytest.MonkeyPatch.context() as patch:
        patch.syspath_prepend("/work/docker")
        patch.setenv("HOME", str(root))
        patch.setenv("SSL_CERT_FILE", str(root / "ca.crt"))
        from fixture_site import prepare_tls
        from terminal_command import Command, eventually

        certificate, key = prepare_tls(root)
        original_record = {"id": private_capture_markers[1], "name": private_capture_markers[2]}
        site = GraphqlCapture("", root / "capture", original_record)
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

            def capture_started() -> bool:
                """Wait for the public prompt before asking the website to read data."""
                command.pump()
                return "Capture started." in command.output

            eventually(capture_started)
            page = command.connection.page
            for button, operation_name in (("Read status", "ReadStatus"), ("Read record", "FindRecord")):
                with page.expect_request("**/graphql") as outgoing, page.expect_response("**/graphql") as incoming:
                    page.get_by_role("button", name=button, exact=True).click()
                browser_response = incoming.value
                expected_data = {"status": "ready"} if operation_name == "ReadStatus" else {"result": site.current_record}
                assert browser_response.status == 200, f"The website must complete {operation_name} successfully."
                assert browser_response.json() == {"data": expected_data}, f"The website must receive the current fixture data for {operation_name}."

                request = outgoing.value
                request_body = request.post_data_buffer
                assert request_body is not None, f"The browser must send a POST body for {operation_name}."
                browser_receipt = (request.method, urlsplit(request.url).path, request_body, request.headers["content-type"])
                assert browser_receipt == site.requests[-1], f"The backend must receive the exact browser request for {operation_name}."
                site.browser_requests[operation_name] = browser_receipt
            os.write(command.terminal, b"\n")
            assert command.wait() == 0, f"Discovery must finish after confirmation. Output: {command.output}"
            command.cleanup_verified()
            assert len(site.requests) == 2, "Discovery must record the two website reads without replaying either request."
            (root / "discover-command.txt").write_text(command.output)
            (root / "browser-receipts.json").write_text(json.dumps({name: receipt_dict(receipt) for name, receipt in site.browser_requests.items()}, indent=2))
            yield site
        finally:
            (root / "backend-receipts.json").write_text(json.dumps([receipt_dict(receipt) for receipt in site.requests], indent=2))
            command.stop()
            server.shutdown()
            server.server_close()
            worker.join()


def graphql_handler(site: GraphqlCapture, *, fixtures_directory: Path = FIXTURES) -> type[http.server.BaseHTTPRequestHandler]:
    """Build a local HTTPS handler that records raw POST bytes without requiring sign-in.

    Args:
        site: Synthetic service that owns backend records and request receipts.
        fixtures_directory: Directory containing the app's HTML and JavaScript files.
    """

    class Handler(http.server.BaseHTTPRequestHandler):
        """Serve the fixture's own HTML and script, and answer its GraphQL reads."""

        def log_message(self, _format: str, *_arguments: object) -> None:
            """Suppress routine local server output.

            Args:
                _format: Server log format, unused by the fixture.
                *_arguments: Values for the log format, unused by the fixture.
            """

        def do_GET(self) -> None:
            """Serve the ordinary page and button handlers without publishing an API schema."""
            browser_assets = {"/app": ("html", "text/html"), "/app.js": ("js", "text/javascript")}
            if self.path not in browser_assets:
                self.send_response(404)
                self.end_headers()
                return
            extension, content_type = browser_assets[self.path]
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.end_headers()
            self.wfile.write((fixtures_directory / ("graphql-request-fidelity." + extension)).read_bytes())

        def do_POST(self) -> None:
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


def test_saved_har_preserves_browser_graphql_requests_and_redacts_values(
    captured_browser_graphql: GraphqlCapture,
    *,
    expected_field_order: Sequence[str] = OBSERVED_FIELD_ORDER,
    private_capture_markers: tuple[str, ...] = PRIVATE_CAPTURE_MARKERS,
    record_query: str = RECORD_QUERY,
    status_query: str = STATUS_QUERY,
) -> None:
    """On-disk HAR preserves safe browser bytes, query text and field order while removing private values.

    Args:
        captured_browser_graphql: Browser capture and the independent request receipts.
        expected_field_order: Order of the standard fields observed in browser JSON.
        private_capture_markers: Synthetic variables and response values that must be removed.
        record_query: Original source text for the record read.
        status_query: Original source text for the public status read.
    """
    site = captured_browser_graphql
    har_text = (site.directory / "capture.har").read_text()
    saved_requests = saved_graphql_requests(har_text)

    for operation_name, expected_query in (("ReadStatus", status_query), ("FindRecord", record_query)):
        browser_method, browser_path, browser_bytes, browser_media_type = site.browser_requests[operation_name]
        browser_payload = json.loads(browser_bytes)
        saved_request = saved_requests[operation_name]
        saved_payload = json.loads(saved_request["postData"]["text"])
        assert (browser_method, browser_path) == ("POST", "/graphql"), "The website must send the observed GraphQL operation as POST to /graphql."
        assert (saved_request["method"], urlsplit(saved_request["url"]).path) == (
            browser_method,
            browser_path,
        ), "The exported request must keep the browser's method and API path."
        assert (
            saved_request["postData"]["mimeType"] == browser_media_type == "application/json"
        ), "The exported request must retain the browser's JSON media type."
        assert saved_request["headers"] == [], "Saved capture requests must omit browser headers."
        assert browser_payload["query"] == expected_query, "The website must send the expected fixture query text."
        assert saved_payload["query"] == browser_payload["query"], "The exported query must retain the browser's exact source text."
        assert list(saved_payload) == list(browser_payload) == list(expected_field_order), "The exported body must keep the browser's standard field order."
        assert saved_payload["variables"] == {}, "The exported body must remove observed variable values."
        if operation_name == "FindRecord":
            assert browser_payload["variables"] == {
                "id": private_capture_markers[0],
                "limit": 2,
            }, "The website must actually send the synthetic variables that redaction should remove."

    manifest_text = (site.directory / "manifest.json").read_text()
    for private_marker in private_capture_markers:
        assert private_marker not in har_text, "The exported HAR must exclude the marked synthetic values."
        assert private_marker not in manifest_text, "The exported manifest must exclude the marked synthetic values."
    safe_saved_bytes = saved_requests["ReadStatus"]["postData"]["text"].encode("utf-8")
    assert safe_saved_bytes == site.browser_requests["ReadStatus"][2], "The public read should survive capture byte for byte."


@pytest.fixture(scope="module")
def installed_captured_graphql(captured_browser_graphql: GraphqlCapture, *, fixtures_directory: Path = FIXTURES) -> tuple[Path, Path, Path]:
    """Generate from the saved public capture and install the wheel into a clean environment.

    Args:
        captured_browser_graphql: Fixture providing the saved discovery manifest.
        fixtures_directory: Directory containing the consumer script used after installation.
    """
    root = captured_browser_graphql.directory.parent
    project = root / "generated"
    generate_from_manifest(captured_browser_graphql.directory / "manifest.json", project, "fidelity-client")
    run_checked([sys.executable, "-m", "pip", "wheel", "--no-deps", "--wheel-dir", str(project / "dist"), str(project)], root)
    environment = root / "installed"
    run_checked([sys.executable, "-m", "venv", str(environment)], root)
    python = environment / "bin/python"
    wheel = next((project / "dist").glob("*.whl"))
    run_checked([str(python), "-m", "pip", "install", str(wheel)], root)
    consumer = root / "consumer"
    consumer.mkdir()
    shutil.copyfile(fixtures_directory / "consume_graphql_request_fidelity.py", consumer / "read_record.py")
    return python, environment, consumer


@pytest.mark.parametrize("interface", ["python", "cli"])
def test_installed_graphql_post_preserves_browser_bytes_and_fresh_variables(
    installed_captured_graphql: tuple[Path, Path, Path],
    captured_browser_graphql: GraphqlCapture,
    interface: str,
    *,
    expected_field_order: Sequence[str] = OBSERVED_FIELD_ORDER,
) -> None:
    """Each installed interface preserves safe browser bytes and sends fresh caller variables.

    Args:
        installed_captured_graphql: Python executable, environment and independent consumer directory.
        captured_browser_graphql: Original request receipts and the current synthetic backend.
        interface: Installed Python SDK or command line selected for this case.
        expected_field_order: Order of the standard fields observed in browser JSON.
    """
    python_executable, environment_directory, consumer_directory = installed_captured_graphql
    site = captured_browser_graphql
    url = site.url.rsplit("/", 1)[0] + "/graphql"
    site.current_record = {"id": "caller-record", "name": "Changed after generation for " + interface}
    caller_variables = {"id": site.current_record["id"], "limit": 9}
    har_text = (site.directory / "capture.har").read_text()
    saved_requests = saved_graphql_requests(har_text)

    for operation_name, variables, expected_data in (
        ("ReadStatus", {}, {"status": "ready"}),
        ("FindRecord", caller_variables, {"result": site.current_record}),
    ):
        input_path = consumer_directory / "variables.json"
        input_path.write_text(json.dumps(variables))
        if interface == "python":
            consumer_script = consumer_directory / "read_record.py"
            arguments = [str(python_executable), str(consumer_script), url, operation_name, str(input_path)]
        else:
            cli_executable = environment_directory / "bin/fidelity-client"
            arguments = [str(cli_executable), operation_name, "--url", url, "--input", str(input_path)]
        requests_before = len(site.requests)

        result = run_checked(arguments, consumer_directory)

        assert json.loads(result.stdout) == expected_data, "The installed client must return the current backend data."
        assert len(site.requests) == requests_before + 1, "The installed operation must send exactly one request."
        observed_method, observed_path, observed_bytes, observed_media_type = site.requests[-1]
        browser_method, browser_path, browser_bytes, browser_media_type = site.browser_requests[operation_name]
        saved_request = saved_requests[operation_name]
        saved_payload = json.loads(saved_request["postData"]["text"])
        observed_payload, browser_payload = json.loads(observed_bytes), json.loads(browser_bytes)
        assert (
            (observed_method, observed_path) == (browser_method, browser_path) == (saved_request["method"], urlsplit(saved_request["url"]).path)
        ), "The installed client must use the method and path observed during capture."
        assert (
            observed_media_type == browser_media_type == saved_request["postData"]["mimeType"] == "application/json"
        ), "The installed read must use the JSON media type recorded during capture."
        assert observed_payload["variables"] == variables, "The installed client must send the current caller variables."
        assert observed_payload["operationName"] == operation_name, "The installed request must select the requested operation."
        assert (
            observed_payload["query"] == browser_payload["query"] == saved_payload["query"]
        ), "The installed client must send the exact browser-observed query text."
        assert (
            list(observed_payload) == list(browser_payload) == list(saved_payload) == list(expected_field_order)
        ), "The installed client must keep the captured field order."
        if operation_name == "ReadStatus":
            assert (
                observed_bytes == browser_bytes == saved_request["postData"]["text"].encode("utf-8")
            ), "The public installed request must match the original browser bytes."
        else:
            assert observed_payload["variables"] != browser_payload["variables"], "The installed request must exclude the original browser variable values."


def saved_graphql_requests(har_text: str) -> dict[str, dict[str, Any]]:
    """Read the exported requests by their GraphQL operation name.

    Args:
        har_text: Sanitized HTTP archive produced by the public discovery command.
    """
    entries = json.loads(har_text)["log"]["entries"]
    requests = (entry["request"] for entry in entries)
    return {json.loads(request["postData"]["text"])["operationName"]: request for request in requests}


def receipt_dict(receipt: GraphqlReceipt) -> dict[str, str]:
    """Store a synthetic raw request body as UTF-8 text for test evidence.

    Args:
        receipt: Independently recorded request method, path, body bytes and media type.
    """
    method, path, raw_body, media_type = receipt
    return {"method": method, "path": path, "rawBodyUtf8": raw_body.decode("utf-8"), "mediaType": media_type}


def run_checked(
    arguments: Sequence[str],
    directory: Path,
    *,
    timeout_seconds: float = COMMAND_TIMEOUT_SECONDS,
    offline_package_directory: Path = OFFLINE_PACKAGE_DIRECTORY,
) -> subprocess.CompletedProcess[str]:
    """Run setup or installed calls outside the generator import path.

    Args:
        arguments: Executable followed by the arguments passed to the subprocess.
        directory: Working directory for the setup command or installed client.
        timeout_seconds: Time in seconds allowed for the subprocess to finish.
        offline_package_directory: Dependency wheels supplied by the Docker fixture.
    """
    environment = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    if offline_package_directory.is_dir():
        environment.update(PIP_NO_INDEX="1", PIP_FIND_LINKS=str(offline_package_directory))
    result = subprocess.run(arguments, cwd=directory, env=environment, capture_output=True, text=True, timeout=timeout_seconds)
    assert result.returncode == 0, f"{arguments[0]} failed in {directory}: {result.stderr or result.stdout}"
    return result
