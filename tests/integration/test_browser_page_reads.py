"""Installed browser-backed reads use the signed-in page's normal fetch rules."""

from __future__ import annotations

import http.server
import json
import os
import secrets
import shutil
import ssl
import threading
from collections.abc import Collection, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import Page

from website_client.discovery_manifest import write_manifest
from website_client.discovery_manifest.records import Artifact, Manifest, Service
from website_client.pipeline import generate_from_manifest

if TYPE_CHECKING:
    from docker.terminal_command import Command

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
QUERY = "query ReadStatus { status }\n"
APOLLO_CLIENT_NAME = "fixture-web"
FETCH_CONTEXT_HEADERS = ("sec-fetch-site", "sec-fetch-mode", "sec-fetch-dest", "sec-fetch-user")
pytestmark = pytest.mark.skipif(not Path("/work/docker/test-chromium.sh").is_file(), reason="Requires the repository's installed-wheel Chromium test container")


@dataclass
class Receipt:
    """Keep a local POST body and session headers without exposing header values in failures."""

    method: str
    path: str
    body: bytes
    headers: dict = field(repr=False)


@dataclass
class LocalPageRead:
    """Own synthetic session state, current server data and its actual request receipts."""

    root: Path
    mode: str
    url: str = ""
    endpoint: str = ""
    status: str = "Observed before generated read"
    posts: list = field(default_factory=list)
    preflights: int = 0
    cookie: str = field(default_factory=lambda: "test_session=" + secrets.token_hex(16), repr=False)
    csrf: str = field(default_factory=lambda: secrets.token_hex(16), repr=False)


@pytest.fixture(scope="module")
def installed_page_read_client(
    tmp_path_factory: pytest.TempPathFactory, *, fixtures_directory: Path = FIXTURES, recorded_query: str = QUERY
) -> tuple[Path, Path]:
    """Build and independently install a generated read with no embedded session values.

    Args:
        tmp_path_factory: Module-scoped factory for the independent install and consumer directory.
        fixtures_directory: Directory holding the synthetic application and consumer files.
        recorded_query: Query document used by the synthetic application.
    """
    root = tmp_path_factory.mktemp("installed-page-read")
    document = Artifact.create("read.graphql", "graphql-operations", recorded_query, "external")
    manifest = root / "manifest.json"
    api = Service.create("graphql", "https://example.test/graphql", operations=(document.id,))
    write_manifest(Manifest.create((document,), (api,)), manifest)
    project = root / "generated"
    generate_from_manifest(manifest, project, "page-read-client")
    with pytest.MonkeyPatch.context() as patch:
        patch.syspath_prepend("/work/docker")
        patch.delenv("PYTHONPATH", raising=False)
        from test_login import install_generated_wheel

        environment = root / "installed"
        install_generated_wheel(project, environment)
    consumer = root / "outside-source"
    consumer.mkdir()
    shutil.copyfile(fixtures_directory / "consume_browser_page_read.py", consumer / "read.py")
    return environment / "bin/python", consumer / "read.py"


@pytest.fixture(params=["same-origin", "cors-allowed", "cors-denied"])
def local_page_read(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[LocalPageRead]:
    """Serve a signed-in local page and an API with explicit allow or deny CORS responses.

    Args:
        request: Pytest request containing the selected origin and CORS scenario.
        tmp_path: Directory for the fixture certificate and isolated browser home.
        monkeypatch: Fixture that restores the host import path and home environment after the test.
    """
    monkeypatch.syspath_prepend("/work/docker")
    monkeypatch.setenv("HOME", str(tmp_path))
    from fixture_site import prepare_tls

    certificate, key = prepare_tls(tmp_path)
    site = LocalPageRead(tmp_path, request.param)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(certificate, key)
    servers, workers = [], []
    for _ in range(1 if site.mode == "same-origin" else 2):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), page_read_handler(site))
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        servers.append(server)
    site.url = f"https://127.0.0.1:{servers[0].server_port}/app"
    site.endpoint = f"https://127.0.0.1:{servers[-1].server_port}/graphql"
    for server in servers:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        workers.append(worker)
    try:
        yield site
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
        for worker in workers:
            worker.join()


def test_installed_browser_read_matches_page_fetch_and_enforces_cors(installed_page_read_client: tuple[Path, Path], local_page_read: LocalPageRead) -> None:
    """An installed read keeps the original tab and session, matches normal fetch context, and honors the API's CORS permission.

    Args:
        installed_page_read_client: Independent Python interpreter and installed consumer script.
        local_page_read: Disposable app with current values, origin policy, and API request log.
    """
    from terminal_command import Command, eventually

    python, consumer = installed_page_read_client
    site = local_page_read
    command = Command(
        site,
        executable=str(python),
        args=[str(consumer), site.endpoint, site.url],
        env={"PYTHONPATH": "", "SSL_CERT_FILE": str(site.root / "ca.crt")},
    )
    try:
        page = read_from_website(command, site)
        os.write(command.terminal, b"\n")

        def client_finished() -> bool:
            """Report whether the installed consumer printed a result while its browser remains open."""
            command.pump()
            return "CLIENT_RESULT " in command.output

        eventually(client_finished)
        result_line = next(line for line in command.output.splitlines() if line.startswith("CLIENT_RESULT "))
        result = json.loads(result_line.removeprefix("CLIENT_RESULT "))

        assert page.url == site.url
        assert page.context.pages == [page]
        assert page.get_by_role("button", name="Read status", exact=True).is_visible()
        if site.mode == "cors-denied":
            assert result["ok"] is False, "The installed read must honor the browser's CORS rejection"
            assert site.preflights >= 1
            assert site.posts == [], "A denied browser read must not fall back to another request path"
        else:
            assert result == {"ok": True, "data": {"status": site.status}}
            assert_client_matches_website(site)
        os.write(command.terminal, b"\n")
        assert command.wait() == 0, command.output
        command.cleanup_verified()
    finally:
        if command.status is None and "CLIENT_RESULT " in command.output:
            os.write(command.terminal, b"\n")
            command.wait()
        command.stop()


def test_installed_cli_read_uses_browser_permissions(installed_page_read_client: tuple[Path, Path], local_page_read: LocalPageRead) -> None:
    """The CLI returns current data with browser permission and sends no protected POST after a denied preflight.

    Args:
        installed_page_read_client: Independent install used to locate the generated CLI beside its interpreter.
        local_page_read: Disposable app with the API endpoint, origin policy, and received requests.
    """
    from terminal_command import Command

    python, _consumer = installed_page_read_client
    site = local_page_read
    output = site.root / "status.json"
    arguments = [
        "ReadStatus",
        "--url",
        site.endpoint,
        "--login",
        "--login-url",
        site.url,
        "--browser",
        "chromium",
        "--browser-path",
        "/work/docker/test-chromium.sh",
        "--output",
        str(output),
    ]
    command = Command(site, executable=str(python.with_name("page-read-client")), args=arguments, env={"PYTHONPATH": ""})
    try:
        read_from_website(command, site)
        os.write(command.terminal, b"\n")
        exit_code = command.wait()
        command.cleanup_verified()
        if site.mode == "cors-denied":
            assert exit_code != 0
            assert not output.exists()
            assert not site.posts
            return
        assert exit_code == 0, command.output
        assert json.loads(output.read_text()) == {"status": site.status}
        assert_client_matches_website(site)
    finally:
        command.stop()


def read_from_website(command: Command, site: LocalPageRead) -> Page:
    """Read through the page before changing the response for the installed client.

    Args:
        command: Terminal command that owns the browser session.
        site: App that supplies the expected page result and lets the test change the server data.
    """
    from terminal_command import eventually

    eventually(command.ready)
    command.connect()
    page = command.connection.page
    page.get_by_role("button", name="Read status", exact=True).click()
    expected_page_result = "Blocked by browser" if site.mode == "cors-denied" else "Read complete"
    page.get_by_text(expected_page_result, exact=True).wait_for()
    expected_page_requests = 0 if site.mode == "cors-denied" else 1
    assert len(site.posts) == expected_page_requests
    site.status = "Changed after the page read"
    return page


def assert_client_matches_website(
    site: LocalPageRead,
    *,
    apollo_client_name: str = APOLLO_CLIENT_NAME,
    fetch_context_headers: Collection[str] = FETCH_CONTEXT_HEADERS,
    recorded_query: str = QUERY,
) -> None:
    """Compare session, request bytes and fetch context at the receiving API.

    Args:
        site: App that records the native POST first and the installed client's POST second.
        apollo_client_name: Client identity required by the synthetic GraphQL API.
        fetch_context_headers: Browser request headers compared with the native page request.
        recorded_query: Query document used by the synthetic application.
    """
    assert len(site.posts) == 2, "The generated read must send exactly one request without retry"
    page_request, client_request = site.posts
    expected_operation = {"operationName": "ReadStatus", "query": recorded_query, "variables": {}}
    expected_body = json.dumps(expected_operation, separators=(",", ":")).encode()
    assert page_request.method == client_request.method == "POST"
    assert page_request.path == client_request.path == "/graphql"
    assert page_request.body == client_request.body == expected_body
    same_cookie = page_request.headers.get("cookie") == client_request.headers.get("cookie") == site.cookie
    same_csrf = page_request.headers.get("x-csrf-token") == client_request.headers.get("x-csrf-token") == site.csrf
    assert same_cookie, "The browser must supply the same synthetic session cookie"
    assert same_csrf, "The generated read must retain the selected session's CSRF value"
    assert page_request.headers.get("apollographql-client-name") == apollo_client_name
    assert client_request.headers.get("apollographql-client-name") == apollo_client_name
    expected_context = {name: page_request.headers.get(name) for name in fetch_context_headers}
    observed_context = {name: client_request.headers.get(name) for name in fetch_context_headers}
    assert observed_context == expected_context


def page_read_handler(site: LocalPageRead) -> type[http.server.BaseHTTPRequestHandler]:
    """Build a local handler with real cookies, CSRF checking and browser-enforced CORS.

    Args:
        site: Shared fixture state with the endpoint, session values, and received POSTs.
    """

    class Handler(http.server.BaseHTTPRequestHandler):
        """Serve a normal application fetch and record its authenticated API requests."""

        def log_message(self, *_arguments: object) -> None:
            """Keep synthetic session values out of test output.

            Args:
                *_arguments: HTTP server log format and values, left unused to suppress fixture logs.
            """

        def do_GET(self, *, apollo_client_name: str = APOLLO_CLIENT_NAME, fixtures_directory: Path = FIXTURES) -> None:
            """Issue a fixture session on the app page and serve its own fetch code.

            Args:
                apollo_client_name: Client identity required by the synthetic GraphQL API.
                fixtures_directory: Directory holding the synthetic application and consumer files.
            """
            if self.path == "/app":
                content = (fixtures_directory / "browser-page-read.html").read_bytes()
                content_type = "text/html"
            elif self.path == "/app.js":
                script = (fixtures_directory / "browser-page-read.js").read_text()
                content = (
                    script.replace("__API_URL__", json.dumps(site.endpoint))
                    .replace("__CSRF_TOKEN__", json.dumps(site.csrf))
                    .replace("__APOLLO_CLIENT_NAME__", json.dumps(apollo_client_name))
                    .encode()
                )
                content_type = "text/javascript"
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            if self.path == "/app":
                self.send_header("Set-Cookie", site.cookie + "; Secure; HttpOnly; SameSite=Lax; Path=/")
            self.end_headers()
            self.wfile.write(content)

        def do_OPTIONS(self) -> None:
            """Grant preflight permission only when this fixture explicitly enables CORS."""
            site.preflights += 1
            self.send_response(204)
            self.cors_headers()
            self.end_headers()

        def do_POST(self, *, apollo_client_name: str = APOLLO_CLIENT_NAME) -> None:
            """Require the real browser's session and return the fixture's current status.

            Args:
                apollo_client_name: Client identity required by the synthetic GraphQL API.
            """
            body = self.rfile.read(int(self.headers["Content-Length"]))
            headers = {name.lower(): value for name, value in self.headers.items()}
            site.posts.append(Receipt(self.command, self.path, body, headers))
            authenticated = headers.get("cookie") == site.cookie and headers.get("x-csrf-token") == site.csrf
            has_client_name = headers.get("apollographql-client-name") == apollo_client_name
            if not authenticated:
                status = 401
            elif not has_client_name:
                status = 403
            else:
                status = 200
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.cors_headers()
            self.end_headers()
            response = {"data": {"status": site.status}} if status == 200 else {"errors": [{"message": "Read rejected"}]}
            self.wfile.write(json.dumps(response).encode())

        def cors_headers(self) -> None:
            """Permit the selected application origin and credentials only in the allowed case."""
            if site.mode != "cors-allowed":
                return
            application = urlsplit(site.url)
            self.send_header("Access-Control-Allow-Origin", f"{application.scheme}://{application.netloc}")
            self.send_header("Access-Control-Allow-Credentials", "true")
            self.send_header("Access-Control-Allow-Methods", "POST")
            self.send_header("Access-Control-Allow-Headers", "content-type,x-csrf-token,apollographql-client-name")

    return Handler
