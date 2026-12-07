"""Installed methods refresh a native profile view and return its fresh matching response."""

import http.server
import json
import os
import queue
import secrets
import shutil
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import BrowserContext, Page, sync_playwright
from test_existing_browser_attachment import CHROME, DOCKER_CHROMIUM, REPOSITORY, next_output_line, read_lines

from website_client.discovery import Discovery
from website_client.discovery_manifest import write_manifest
from website_client.manifest_capture import capture_manifest
from website_client.pipeline import generate_from_manifest

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
QUERY = "query ListRecords { records { id } }\n"
BODY = {"operationName": "ListRecords", "query": QUERY, "variables": {}}
pytestmark = pytest.mark.skipif(CHROME is None, reason="Requires disposable headless Chrome or the Docker Chromium wrapper")


@dataclass
class ProfileSite:
    """Keep authoritative profile records and actual requests independently of client output."""

    url: str = ""
    endpoint: str = ""
    app_loads: int = 0
    contexts: dict = field(default_factory=dict, repr=False)
    receipts: list = field(default_factory=list)
    records: dict = field(default_factory=lambda: {"admin": [{"id": "admin-only"}], "employee": [{"id": "captured-employee"}]})


NativeProfileBrowser = tuple[ProfileSite, Path, subprocess.Popen[bytes], BrowserContext, Page]


@pytest.fixture
def native_profile_browser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, chrome_executable: Path | None = CHROME, repository_directory: Path = REPOSITORY
) -> Iterator[NativeProfileBrowser]:
    """Open a synthetic admin view in disposable Chrome, then select employee through the website.

    Args:
        tmp_path: Directory for the disposable browser profile and fixture certificate.
        monkeypatch: Fixture that restores the import path after loading local certificate helpers.
        chrome_executable: Path to the installed test Chrome, if available.
        repository_directory: Repository root used for local test helpers.
    """
    monkeypatch.syspath_prepend(str(repository_directory / "docker"))
    from fixture_site import prepare_tls

    certificate, key = prepare_tls(tmp_path, trust_browser_ca=False)
    site = ProfileSite()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), profile_handler(site))
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(certificate, key)
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    site.url = f"https://127.0.0.1:{server.server_port}/app"
    site.endpoint = f"https://127.0.0.1:{server.server_port}/graphql"
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    profile = tmp_path / "chrome-profile"
    chrome = subprocess.Popen(
        [
            str(chrome_executable),
            "--headless=new",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--ignore-certificate-errors",
            "--remote-debugging-address=127.0.0.1",
            "--remote-debugging-port=0",
            f"--user-data-dir={profile}",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        port_file = profile / "DevToolsActivePort"
        deadline = time.monotonic() + 20
        while not port_file.is_file():
            assert chrome.poll() is None, "Disposable Chrome exited before publishing DevToolsActivePort"
            assert time.monotonic() < deadline, "Disposable Chrome did not publish DevToolsActivePort"
            time.sleep(0.05)
        with sync_playwright() as playwright:
            port = int(port_file.read_text().splitlines()[0])
            browser = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            context = browser.contexts[0]
            page = context.pages[0]
            page.goto(site.url)
            page.locator("#result").filter(has_text="admin-only").wait_for()
            page.get_by_role("button", name="Select employee profile", exact=True).click()
            page.locator("#result").filter(has_text="captured-employee").wait_for()
            context.new_page()
            yield site, profile, chrome, context, page
    finally:
        chrome.terminate()
        chrome.wait(timeout=15)
        server.shutdown()
        server.server_close()
        worker.join()


def test_installed_read_refreshes_selected_profile_and_matches_fresh_native_response(
    native_profile_browser: NativeProfileBrowser, tmp_path: Path, *, recorded_body: dict[str, object] = BODY
) -> None:
    """A parameterless captured read refreshes the employee view twice, ignores decoys and returns current ordered IDs without replaying profile selection.

    Args:
        native_profile_browser: Disposable browser with the selected employee tab and its backend request log.
        tmp_path: Directory for the generated project, installed wheel, and consumer script.
        recorded_body: GraphQL request body recorded by the synthetic application.
    """
    site, profile, chrome, context, page = native_profile_browser
    installed, consumer = install_captured_client(site, tmp_path)
    original_pages = list(context.pages)
    bare_result = page.evaluate(
        "async body => (await (await fetch('/graphql', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json())",
        recorded_body,
    )
    assert bare_result == {"data": {"records": None}}, "A bare fetch must reproduce the reported profile-context failure"
    receipt_count = len(site.receipts)
    load_count = site.app_loads
    process = subprocess.Popen(
        [sys.executable, str(consumer), site.endpoint, site.url, str(profile), str(installed)],
        cwd=consumer.parent,
        env=dict(os.environ, PYTHONPATH=str(installed)),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    output = queue.Queue()
    reader = threading.Thread(target=read_lines, args=(process.stdout, output), daemon=True)
    reader.start()
    try:
        for expected_ids in (["employee-z", "employee-a"], ["employee-new", "employee-z", "employee-a"]):
            assert next_output_line(process, output) == "ATTACHED"
            assert len(site.receipts) == receipt_count, "Attachment must not refresh or issue an API request"
            assert site.app_loads == load_count
            site.records["employee"] = [{"id": identifier} for identifier in expected_ids]
            prior_count = len(site.receipts)
            prior_loads = site.app_loads
            prior_tokens = set(site.contexts)

            process.stdin.write("\n")
            process.stdin.flush()
            result_line = next_output_line(process, output)

            assert result_line.startswith("CLIENT_RESULT "), result_line
            observed = json.loads(result_line.removeprefix("CLIENT_RESULT "))
            assert [record["id"] for record in observed["records"]] == expected_ids
            assert site.app_loads == prior_loads + 1, "Each installed method must trigger one fresh native page read"
            native_requests = site.receipts[prior_count:]
            assert len(native_requests) == 5, "Only the application's native request sequence may run"
            matching_requests = [
                request for request in native_requests if request["method"] == "POST" and request["path"] == "/graphql" and request["body"] == recorded_body
            ]
            assert len(matching_requests) == 1
            (actual_read,) = matching_requests
            assert actual_read["profile"] == "employee"
            assert actual_read["token"] not in prior_tokens, "The application must supply new request context after refresh"
            assert next_output_line(process, output) == "DETACHED"
            receipt_count = len(site.receipts)
            load_count = site.app_loads
            assert chrome.poll() is None
            assert context.pages == original_pages
            assert page.url == site.url
            assert page.evaluate("localStorage.getItem('selected-profile')") == "employee"
        process.wait(timeout=10)
        assert process.returncode == 0, process.stderr.read()
        assert chrome.poll() is None
        assert context.pages == original_pages
        assert page.get_by_text("Selected profile: employee", exact=True).is_visible()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)


def install_captured_client(
    site: ProfileSite,
    root: Path,
    *,
    additional_observations: Iterable[dict[str, object]] = (),
    recorded_body: dict[str, object] = BODY,
    docker_chromium: Path = DOCKER_CHROMIUM,
    fixtures_directory: Path = FIXTURES,
) -> tuple[Path, Path]:
    """Generate from the actual employee request, sanitize its evidence and install its wheel outside source.

    Args:
        site: Backend log containing the native request and corresponding response.
        root: Directory for the discovery manifest, generated project, and installed wheel.
        additional_observations: Optional capture entries appended after the native request.
        recorded_body: GraphQL request body recorded by the synthetic application.
        docker_chromium: Path to the test Chromium launcher in Docker.
        fixtures_directory: Directory holding the synthetic application and consumer files.
    """
    native_reads = (
        request for request in reversed(site.receipts) if request["method"] == "POST" and request["path"] == "/graphql" and request["body"] == recorded_body
    )
    receipt = next(native_reads)
    request_body = {"text": json.dumps(receipt["body"])}
    response_body = {"mimeType": "application/json", "text": json.dumps(receipt["response"])}
    discovery = Discovery()
    discovery.add(
        {
            "request": {"url": site.endpoint, "method": receipt["method"], "postData": request_body},
            "response": {"status": 200, "content": response_body},
        }
    )
    for observation in additional_observations:
        discovery.add(observation)
    manifest = root / "manifest.json"
    write_manifest(capture_manifest(discovery, discovery.files("browser")), manifest)
    project = root / "generated"
    generate_from_manifest(manifest, project, "native-profile-client")
    if docker_chromium.is_file():
        command = ["poetry", "--directory", str(project), "build", "--format", "wheel"]
    else:
        command = [sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-build-isolation", "--wheel-dir", str(project / "dist"), str(project)]
    subprocess.run(command, check=True, capture_output=True, text=True)
    wheel = next((project / "dist").glob("*.whl"))
    installed = root / "installed"
    subprocess.run([sys.executable, "-m", "pip", "install", "--no-deps", "--target", str(installed), str(wheel)], check=True, capture_output=True, text=True)
    consumer = root / "outside-source"
    consumer.mkdir()
    script = consumer / "read.py"
    shutil.copyfile(fixtures_directory / "consume_native_profile_read.py", script)
    return installed, script


def profile_handler(site: ProfileSite) -> type[http.server.BaseHTTPRequestHandler]:
    """Serve profile-owned request context and distinguish exact reads from plausible decoys.

    Args:
        site: Fixture state with issued profile tokens, current records, and the received request log.
    """

    class Handler(http.server.BaseHTTPRequestHandler):
        """Keep all state local and require the native application's per-load profile token."""

        def log_message(self, *_arguments: object) -> None:
            """Suppress local request details and synthetic context values.

            Args:
                *_arguments: HTTP server log format and values, left unused to suppress fixture logs.
            """

        def do_GET(self, *, fixtures_directory: Path = FIXTURES) -> None:
            """Serve the app or issue the selected profile's next native request context.

            Args:
                fixtures_directory: Directory holding the synthetic application and consumer files.
            """
            path = urlsplit(self.path).path
            if path == "/graphql":
                site.receipts.append({"method": "GET", "path": path, "body": None})
                self.respond({"data": {"records": [{"id": "wrong-method"}]}})
                return
            if path == "/context":
                profile = parse_qs(urlsplit(self.path).query)["profile"][0]
                token = secrets.token_hex(16)
                site.contexts[token] = profile
                self.respond({"token": token})
                return
            files = {"/app": ("native-profile-read.html", "text/html"), "/app.js": ("native-profile-read.js", "text/javascript")}
            if path not in files:
                self.send_response(404)
                self.end_headers()
                return
            if path == "/app":
                site.app_loads += 1
            filename, media_type = files[path]
            self.send_response(200)
            self.send_header("Content-Type", media_type)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write((fixtures_directory / filename).read_bytes())

        def do_POST(self, *, recorded_query: str = QUERY) -> None:
            """Return fresh records only for the native employee context and exact captured payload.

            Args:
                recorded_query: Query document used by the synthetic application.
            """
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            token = self.headers.get("X-Profile-Context")
            profile = site.contexts.get(token)
            site.receipts.append({"method": "POST", "path": self.path, "body": body, "profile": profile, "token": token})
            if profile is None:
                records = None
            elif self.path != "/graphql":
                records = [{"id": "wrong-endpoint"}]
            elif body["query"] != recorded_query:
                records = [{"id": "wrong-query"}]
            elif body["variables"] != {}:
                records = [{"id": "wrong-variables"}]
            else:
                records = site.records[profile]
            response = {"data": {"records": records}}
            site.receipts[-1]["response"] = response
            self.respond(response)

        def respond(self, payload: dict[str, object]) -> None:
            """Return a fresh synthetic JSON response without a browser cache path.

            Args:
                payload: JSON object to send from the fixture endpoint.
            """
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

    return Handler
