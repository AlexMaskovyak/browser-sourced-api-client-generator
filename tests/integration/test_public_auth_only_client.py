"""Installed clients sign in once via login, close Chrome, and run normalized Python and CLI reads without URLs."""

from __future__ import annotations

import http.server
import json
import os
import ssl
import subprocess
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, closing, contextmanager
from http.cookies import SimpleCookie
from pathlib import Path
from string import Template
from typing import TYPE_CHECKING, Protocol, TypedDict, cast
from urllib.parse import parse_qs, quote, unquote, urlsplit
from uuid import uuid4

import pytest
from test_browser_login_and_pages import BROWSER
from test_existing_browser_attachment import DOCKER_CHROMIUM, REPOSITORY

if TYPE_CHECKING:
    from docker.fixture_site import Site, SiteRequestHandler
    from docker.terminal_command import Command

pytestmark = pytest.mark.skipif(not DOCKER_CHROMIUM.is_file(), reason="Requires the Docker Chromium test container")

FIXTURES = REPOSITORY / "tests" / "fixtures"
RECORDS_VIEW = "/records"
API_PATH = "/record-api?operationName=ReadRecords"
LANDING_PATH = "/record-api?operationName=Landing"
CLIENT_NAME = "fixture-records"
APP_HOST = "app.fixture.test"
API_HOST = "api.fixture.test"
READ_BODY = {"operationName": "ReadRecords", "variables": {}, "query": "query ReadRecords { records { id } }"}
REST_DEFINITION_PATH = "/openapi.json"
GRAPHQL_CONSUMER = "import json; from record_client import Client; print(json.dumps(Client().read_records()))"


class RecordsSite(Protocol):
    """Describe the fixture fields shared by both sign-in and read scenarios."""

    url: str
    secrets: dict[str, str]
    counts: dict[str, int]
    records: list[dict[str, str]]
    record_visits: int


class AuthOnlyReadReceipt(TypedDict):
    """Describe the receipt written for each cookie-only API query."""

    authorized: bool
    browser: bool
    body: dict[str, object]
    ids: list[str]
    out_of_scope_cookie_seen: bool


class AuthOnlyRecordsSite(RecordsSite, Protocol):
    """Expose the fixture controls and request log for cookie-only reads."""

    api_receipts: list[AuthOnlyReadReceipt]
    api_writes: int
    disable_read_view: bool
    sessions_active: bool
    rotate_api_session: bool


class SiblingRecordsSite(RecordsSite, Protocol):
    """Expose the app and API addresses and the app cookie check."""

    app_origin: str
    api_origin: str
    app_only_cookie_seen: bool


class HeaderProtectedRecordsSite(SiblingRecordsSite, Protocol):
    """Expose the role and API request logs for header-protected GraphQL reads."""

    role: str | None
    landing_receipts: list[dict[str, object]]
    read_receipts: list[dict[str, object]]
    api_requests: list[tuple[str, str]]


class RestRecordsSite(SiblingRecordsSite, Protocol):
    """Expose the selected REST records and their API request log."""

    collection_id: str
    record_kind: str
    rest_receipts: list[dict[str, object]]


@pytest.mark.parametrize("interface", ["python", "cli"])
def test_installed_python_and_cli_read_fresh_records_after_mfa_login_without_visiting_read_view(
    interface: str, installed_public_client: tuple[AuthOnlyRecordsSite, Path], tmp_path: Path, forbid_playwright_start: Callable[[], dict[str, str]]
) -> None:
    """After MFA and Chrome closure, each interface reads without Playwright and reuses its renewed cookie.

    Args:
        interface: Installed Python or CLI entry point used for the read.
        installed_public_client: Running fixture app and its installed client wheel after discovery.
        tmp_path: Directory for the new saved profile and independent consumer working directory.
        forbid_playwright_start: Guard activated after installed login finishes.
    """
    site, installed = installed_public_client
    profile = tmp_path / "private-profile"

    run_installed_login(installed / "bin/record-client", site, profile)

    assert site.counts == {"password": 1, "mfa": 1, "app": 1}
    assert site.record_visits == 0, "Login must not visit the recorded read view"
    assert site.api_receipts == [], "Login must not send the application API query"

    forbid_playwright_start()
    site.rotate_api_session = True
    initial_session = site.secrets["cookie"]
    for session_stage in ("initial", "renewed"):
        fresh_ids = [f"{interface}-{session_stage}-z", f"{interface}-{session_stage}-a"]
        site.records = [{"id": value} for value in fresh_ids]
        receipts_before = len(site.api_receipts)

        result = run_installed_read(installed, interface, profile, tmp_path)

        assert result.returncode == 0, result.stdout + result.stderr
        returned = json.loads(result.stdout)
        returned_ids = [record["id"] for record in returned["records"]]
        assert returned_ids == fresh_ids
        assert site.counts == {"password": 1, "mfa": 1, "app": 1}, "Read must not reopen browser login"
        assert site.record_visits == 0, "Read must not visit the recorded read view"
        assert site.api_writes == 0
        new_receipts = site.api_receipts[receipts_before:]
        assert len(new_receipts) == 1, "Expected exactly one backend request per installed read"
        receipt = new_receipts[0]
        assert receipt["authorized"] is True
        assert receipt["browser"] is False, "Expected the generated Python client to send the API request"
        assert receipt["out_of_scope_cookie_seen"] is False
        assert receipt["body"]["operationName"] == "ReadRecords"
        assert receipt["ids"] == fresh_ids
        assert site.secrets["cookie"] != initial_session, "The server must invalidate the original cookie"


@pytest.mark.parametrize("interface", ["python", "cli"])
def test_installed_read_uses_app_headers_observed_at_recorded_api_origin(
    interface: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    forbid_playwright_start: Callable[[], dict[str, str]],
    *,
    api_path: str = API_PATH,
    expected_client_name: str = CLIENT_NAME,
    landing_path: str = LANDING_PATH,
) -> None:
    """Each installed interface reads fresh records over sibling-host HTTPS using the shared cookie and both headers.

    Args:
        interface: Installed Python or CLI entry point selected by pytest.
        tmp_path: Directory for the fixture certificates, installed package, and saved profile.
        monkeypatch: Fixture that restores the host environment and imports after the test.
        forbid_playwright_start: Guard activated after the installed login closes Chrome.
        api_path: Fixture path that serves the recorded API operation.
        expected_client_name: Application identity required by the synthetic API.
        landing_path: Fixture API path used by the sign-in landing page.
    """
    prepare_installed_client_environment(tmp_path, monkeypatch)
    with header_protected_records_site(tmp_path) as site:
        installed = capture_and_install_record_client(site, tmp_path, wait_for_landing=True)

        (capture_receipt,) = site.read_receipts
        assert capture_receipt == expected_cross_origin_read(site, browser=True)
        assert site.record_visits == 1
        assert site.app_only_cookie_seen, "The browser must accept the host-only control cookie"
        captured_role = site.role
        saved_manifest = (tmp_path / "capture/manifest.json").read_text()
        assert captured_role not in saved_manifest

        site.counts = dict.fromkeys(site.counts, 0)
        site.record_visits = 0
        site.read_receipts.clear()
        site.landing_receipts.clear()
        site.api_requests.clear()
        site.app_only_cookie_seen = False
        profile = tmp_path / "private-profile"
        run_installed_login(installed / "bin/record-client", site, profile, wait_for_landing=True)

        assert site.counts == {"password": 1, "mfa": 1, "app": 1}
        assert site.record_visits == 0
        assert site.app_only_cookie_seen, "Installed login must receive the host-only control cookie"
        assert site.read_receipts == [], "Login must not request the recorded GraphQL query"
        assert site.role != captured_role, "The installed login must supply a new session role"
        assert site.api_requests == [("OPTIONS", landing_path), ("POST", landing_path)]
        (landing_receipt,) = site.landing_receipts
        assert landing_receipt == {
            "origin": site.app_origin,
            "client_name": expected_client_name,
            "role": site.role,
            "status": 200,
        }

        fresh_ids = [f"{interface}-z-{uuid4().hex}", f"{interface}-a-{uuid4().hex}"]
        site.records = [{"id": record_id} for record_id in fresh_ids]
        expected_records = {"records": site.records.copy()}
        requests_before = len(site.api_requests)

        forbid_playwright_start()
        result = run_installed_read(installed, interface, profile, tmp_path)

        actual_requests = site.api_requests[requests_before:]
        assert actual_requests == [("POST", api_path)], "Expected one direct request at the recorded API origin"
        (receipt,) = site.read_receipts
        assert receipt["method"] == "POST"
        assert receipt["authenticated"] is True, "The parent-domain session cookie must reach the sibling API host"
        assert receipt["app_only_cookie_seen"] is False, "The API must never receive the app-only cookie"
        assert receipt["browser"] is False, "The installed call must work after Chrome closes"
        assert receipt["status"] == 200, (
            f"Recorded API returned HTTP {receipt['status']} "
            f"(client header present={receipt['client_name'] is not None}, role header present={receipt['role'] is not None})"
        )
        assert receipt == expected_cross_origin_read(site, browser=False)
        assert result.returncode == 0, result.stdout + result.stderr
        assert json.loads(result.stdout) == expected_records
        assert site.counts == {"password": 1, "mfa": 1, "app": 1}
        assert site.record_visits == 0
        assert site.landing_receipts == [landing_receipt]


@pytest.mark.parametrize("interface", ["python", "cli"])
def test_installed_openapi_read_uses_saved_cookie_at_sibling_host(
    interface: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    forbid_playwright_start: Callable[[], dict[str, str]],
    *,
    definition_path: str = REST_DEFINITION_PATH,
) -> None:
    """Each installed interface reads fresh ordered REST records from the sibling API after Chrome closes.

    Args:
        interface: Installed Python or CLI entry point selected by pytest.
        tmp_path: Directory for capture, certificates, installation and saved profile.
        monkeypatch: Fixture that restores the test process's environment and imports.
        forbid_playwright_start: Guard activated after the installed login closes Chrome.
        definition_path: App route visited during discovery to capture the published OpenAPI document.
    """
    prepare_installed_client_environment(tmp_path, monkeypatch)
    with rest_records_site(tmp_path) as site:
        installed = capture_and_install_record_client(site, tmp_path, definition_path=definition_path)

        generation = json.loads((tmp_path / "generated/generation.json").read_text())
        service = generation["lineage"]["service"]
        assert service["protocol"] == "openapi"
        assert service["confidence"] == "published"
        assert service["endpoint"] == site.api_origin + "/api/v1"
        assert generation["operations"] == ["list_records"]
        assert site.rest_receipts == [
            {
                "method": "GET",
                "url": f"{site.api_origin}/api/v1/collections/{site.collection_id}/records",
                "query": {"record_kind": [site.record_kind]},
                "authenticated": True,
                "app_only_cookie_seen": False,
                "browser": True,
                "status": 200,
            }
        ]
        assert site.record_visits == 1

        site.counts = dict.fromkeys(site.counts, 0)
        site.record_visits = 0
        site.rest_receipts.clear()
        site.app_only_cookie_seen = False
        profile = tmp_path / "private-profile"
        run_installed_login(installed / "bin/record-client", site, profile)

        assert site.counts == {"password": 1, "mfa": 1, "app": 1}
        assert site.app_only_cookie_seen, "The app must receive the host-only control cookie"
        assert site.rest_receipts == [], "Installed login must not call the REST API"
        assert site.record_visits == 0, "Installed login must not open the recorded read view"

        site.collection_id = "collection 42"
        site.record_kind = "ready & pending"
        site.records = [{"id": f"{prefix}-{uuid4().hex}"} for prefix in ("z", "a")]
        expected_records = {"records": site.records.copy()}
        encoded_collection = quote(site.collection_id, safe="")
        expected_url = f"{site.api_origin}/api/v1/collections/{encoded_collection}/records"

        forbid_playwright_start()
        result = run_installed_rest_read(installed, interface, profile, tmp_path, site.collection_id, site.record_kind)

        assert len(site.rest_receipts) == 1, f"Expected one REST request, received {site.rest_receipts}. {result.stderr}"
        (receipt,) = site.rest_receipts
        assert receipt == {
            "method": "GET",
            "url": expected_url,
            "query": {"record_kind": [site.record_kind]},
            "authenticated": True,
            "app_only_cookie_seen": False,
            "browser": False,
            "status": 200,
        }
        assert result.returncode == 0, result.stdout + result.stderr
        assert json.loads(result.stdout) == expected_records
        assert site.counts == {"password": 1, "mfa": 1, "app": 1}
        assert site.record_visits == 0

        for invalid_collection in ("", ".", ".."):
            rejected = run_installed_rest_read(installed, interface, profile, tmp_path, invalid_collection, site.record_kind)
            assert rejected.returncode != 0, f"Invalid collection argument {invalid_collection!r} was accepted"
            assert "invalid_path_argument" in rejected.stderr
            assert site.rest_receipts == [receipt], "Invalid path arguments must fail before sending a request"


def run_installed_rest_read(
    installed: Path,
    interface: str,
    profile: Path,
    tmp_path: Path,
    collection_id: str,
    record_kind: str,
    *,
    python_consumer: Path = FIXTURES / "read_sibling_rest_records.py",
) -> subprocess.CompletedProcess[str]:
    """Invoke the generated read using only its documented collection and filter arguments.

    Args:
        installed: Wheel installation directory.
        interface: Installed Python or CLI entry point.
        profile: Private profile created by installed login.
        tmp_path: Directory holding the HTTPS certificate and the clean working directory.
        collection_id: Collection identifier inserted into the URL path.
        record_kind: Filter passed as the query value.
        python_consumer: Script that imports the installed client and prints its result.
    """
    return run_installed_read(
        installed,
        interface,
        profile,
        tmp_path,
        python_arguments=(str(python_consumer), collection_id, record_kind),
        cli_arguments=("list-records", "--collection-id", collection_id, "--record-kind", record_kind),
    )


def test_installed_client_succeeds_when_read_view_is_removed_after_generation(
    installed_public_client: tuple[AuthOnlyRecordsSite, Path], tmp_path: Path
) -> None:
    """Removing the captured read view after generation still allows login and CLI reads to succeed.

    Args:
        installed_public_client: Fixture app and installed wheel after discovery, with controls to remove the read
            view.
        tmp_path: Directory for a fresh saved session and independent consumer working directory.
    """
    site, installed = installed_public_client
    site.disable_read_view = True
    profile = tmp_path / "private-profile"

    run_installed_login(installed / "bin/record-client", site, profile)

    fresh_ids = ["after-removal-z", "after-removal-a"]
    site.records = [{"id": value} for value in fresh_ids]
    result = run_installed_read(installed, "cli", profile, tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert [record["id"] for record in json.loads(result.stdout)["records"]] == fresh_ids
    assert site.record_visits == 0
    assert len(site.api_receipts) == 1
    assert site.api_receipts[0]["authorized"] is True
    assert site.api_receipts[0]["browser"] is False


def test_installed_python_and_cli_report_expired_auth_without_reopening_chrome(
    installed_public_client: tuple[AuthOnlyRecordsSite, Path], tmp_path: Path
) -> None:
    """After the backend invalidates the session, Python and CLI report authentication_required after one request without login.

    Args:
        installed_public_client: Fixture app and installed wheel, with control over session validity and request
            receipts.
        tmp_path: Directory for the saved profile used by both installed interfaces.
    """
    site, installed = installed_public_client
    profile = tmp_path / "private-profile"
    run_installed_login(installed / "bin/record-client", site, profile)
    site.sessions_active = False

    for interface in ("python", "cli"):
        receipts_before = len(site.api_receipts)
        result = run_installed_read(installed, interface, profile, tmp_path)

        assert result.returncode != 0, result.stdout + result.stderr
        assert "authentication_required" in result.stdout + result.stderr
        assert site.counts == {"password": 1, "mfa": 1, "app": 1}
        assert len(site.api_receipts) == receipts_before + 1
        assert site.api_receipts[-1]["authorized"] is False
        assert site.api_receipts[-1]["browser"] is False


@pytest.fixture
def installed_public_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[AuthOnlyRecordsSite, Path]]:
    """Capture a read from a separate view during discovery and install its generated wheel in isolation.

    Args:
        tmp_path: Directory for the isolated app, discovery, generated wheel, and installation.
        monkeypatch: Fixture that restores the host browser environment and Python import path.
    """
    prepare_installed_client_environment(tmp_path, monkeypatch)
    with auth_only_records_site(tmp_path) as site:
        installed = capture_and_install_record_client(site, tmp_path)

        site.records = [{"id": "fresh-z"}, {"id": "fresh-a"}]
        site.api_receipts.clear()
        site.record_visits = 0
        site.api_writes = 0
        site.counts = dict.fromkeys(site.counts, 0)
        yield site, installed


def prepare_installed_client_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, repository_directory: Path = REPOSITORY) -> None:
    """Use the Docker browser and isolate browser state and imports from the host.

    Args:
        tmp_path: Directory assigned as the test browser's home.
        monkeypatch: Fixture that restores host imports and environment values after the test.
        repository_directory: Repository root used for local test helpers.
    """
    monkeypatch.syspath_prepend(str(repository_directory / "docker"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("PYTHONPATH", raising=False)


def capture_and_install_record_client(site: RecordsSite, tmp_path: Path, *, wait_for_landing: bool = False, definition_path: str | None = None) -> Path:
    """Generate from the site's captured read and install its wheel in an independent environment.

    Args:
        site: Running fixture app that supplies the capture URL and sign-in fields.
        tmp_path: Directory for the capture, generated project, and installed wheel.
        wait_for_landing: Whether to wait for the landing query when it supplies session headers.
        definition_path: App route serving a published API definition to capture, if any.
    """
    from test_login import install_generated_wheel

    capture = tmp_path / "capture"
    project = tmp_path / "generated"
    capture_record_read(site, capture, wait_for_landing=wait_for_landing, definition_path=definition_path)
    generation = subprocess.run(
        ["website-client", "generate", "--manifest", str(capture / "manifest.json"), "--name", "record-client", "--output", str(project)],
        capture_output=True,
        text=True,
    )
    assert generation.returncode == 0, generation.stdout + generation.stderr
    installed = tmp_path / "installed"
    install_generated_wheel(project, installed)
    return installed


def capture_record_read(
    site: RecordsSite,
    output: Path,
    *,
    wait_for_landing: bool = False,
    definition_path: str | None = None,
    browser_arguments: Sequence[str] = BROWSER,
    records_view: str = RECORDS_VIEW,
) -> None:
    """Run normal discovery, sign in through MFA, and open the read view once so discovery captures the query.

    Args:
        site: Fixture app exposing a normal sign-in page and the record view.
        output: Directory that receives the browser observations.
        wait_for_landing: Whether the landing query must finish before opening the read view.
        definition_path: App route to visit while discovery is recording, if supplied.
        browser_arguments: Arguments for launching the test browser.
        records_view: Path of the synthetic application's records view.
    """
    from terminal_command import Command, eventually
    from test_login import complete_login

    args = ["discover", "--url", site.url, "--output", str(output), *browser_arguments]
    command = Command(site, args=args)
    try:
        eventually(command.ready)
        command.connect()
        complete_login(command, site)
        if wait_for_landing:
            command.connection.page.locator("#landing").filter(has_text="ready").wait_for()
        os.write(command.terminal, b"\n")
        eventually(lambda: capture_started(command))
        page = command.connection.page
        app_origin = site.url.removesuffix("/app")
        page.goto(app_origin + records_view)
        page.locator("#records").filter(has_text="before-generation").wait_for()
        if definition_path is not None:
            response = page.goto(app_origin + definition_path)
            assert response is not None and response.ok, "Discovery must see the published OpenAPI document"
            page.wait_for_load_state("networkidle")
        os.write(command.terminal, b"\n")
        assert command.wait() == 0, command.output
        command.cleanup_verified()
    finally:
        command.stop()


def capture_started(command: Command) -> bool:
    """Wait for passive discovery recording to start before navigating to the read view.

    Args:
        command: Discovery terminal command whose output signals capture readiness.
    """
    command.pump()
    return "Capture started" in command.output


def run_installed_login(
    executable: Path, site: RecordsSite, profile: Path, *, wait_for_landing: bool = False, browser_arguments: Sequence[str] = BROWSER
) -> None:
    """Sign in once through record-client login without URL flags and verify Chrome closes cleanly.

    Args:
        executable: Path to the installed record-client executable.
        site: Fixture app supplying sign-in inputs and the expected landing URL.
        profile: Destination for the newly saved browser session.
        wait_for_landing: Whether to wait for the landing query that supplies API session context.
        browser_arguments: Arguments for launching the test browser.
    """
    from terminal_command import Command, eventually
    from test_login import complete_login

    environment = {**os.environ, "WEBSITE_CLIENT_PROFILE": str(profile)}
    command = Command(site, executable=str(executable), args=["login", *browser_arguments], env=environment)
    try:
        eventually(command.ready)
        command.connect()
        complete_login(command, site)
        if wait_for_landing:
            command.connection.page.locator("#landing").filter(has_text="ready").wait_for()
        os.write(command.terminal, b"\n")
        assert command.wait() == 0, command.output
        command.cleanup_verified()
    finally:
        command.stop()


def run_installed_read(
    installed: Path,
    interface: str,
    profile: Path,
    tmp_path: Path,
    *,
    python_arguments: Sequence[str] = ("-c", GRAPHQL_CONSUMER),
    cli_arguments: Sequence[str] = ("read-records",),
) -> subprocess.CompletedProcess[str]:
    """Run an installed read with its saved profile and no browser or stdin.

    Args:
        installed: Client installation directory containing Python and CLI entry points.
        interface: Installed interface to invoke, either python or cli.
        profile: Previously saved browser session used to authorize the read.
        tmp_path: Directory for the fixture certificate and isolated working directory.
        python_arguments: Consumer script and arguments for isolated Python.
        cli_arguments: Installed subcommand and arguments.
    """
    environment = {key: value for key, value in os.environ.items() if key not in {"PYTHONPATH", "PYTHONHOME"} and not key.startswith("WEBSITE_CLIENT_")}
    environment.update(
        {
            "PATH": str(installed / "bin") + ":/usr/bin:/bin",
            "WEBSITE_CLIENT_PROFILE": str(profile),
            "WEBSITE_CLIENT_BROWSER_PATH": str(tmp_path / "no-browser-executable"),
            "NODE_EXTRA_CA_CERTS": str(tmp_path / "ca.crt"),
            "SSL_CERT_FILE": str(tmp_path / "ca.crt"),
        }
    )
    if interface == "python":
        python = installed / "bin/python"
        arguments = [str(python), "-I", *python_arguments]
    else:
        arguments = [str(installed / "bin/record-client"), *cli_arguments]
    return subprocess.run(
        arguments,
        cwd=tmp_path,
        env=environment,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )


def auth_only_records_site(tmp_path: Path) -> AbstractContextManager[AuthOnlyRecordsSite]:
    """Serve a synthetic HTTPS site whose API authenticates on the MFA session cookie alone without requiring a read-view visit.

    Args:
        tmp_path: Directory for the loopback HTTPS certificate and disposable app state.
    """
    from fixture_site import Site, SiteRequestHandler

    class AuthOnlyRecordHandler(SiteRequestHandler):
        """Authenticate the API with the active MFA session cookie and log every request."""

        def do_GET(self, *, fixtures_directory: Path = FIXTURES, records_view: str = RECORDS_VIEW) -> None:
            """Serve the read view during discovery and track any unexpected read-view visit during installed use.

            Args:
                fixtures_directory: Directory holding the synthetic application and consumer files.
                records_view: Path of the synthetic application's records view.
            """
            if self.path not in {records_view, "/records.js"}:
                return super().do_GET()
            if not self.authenticated:
                return self.redirect("/login")
            if self.path == records_view:
                self.site.record_visits += 1
                if self.site.disable_read_view:
                    self.send_error(404)
                    return
                self.send_html((fixtures_directory / "auth-only-records.html").read_text())
                return
            script = (fixtures_directory / "auth-only-records.js").read_text()
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript")
            self.end_headers()
            self.wfile.write(script.encode())

        def do_POST(self, *, api_path: str = API_PATH) -> None:
            """Log each API call and enforce active MFA session authorization.

            Args:
                api_path: Fixture path that serves the recorded API operation.
            """
            if self.path != api_path:
                return super().do_POST()
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            authorized = self.authenticated and self.site.sessions_active
            browser = self.headers.get("Sec-Fetch-Mode") == "cors"
            self.site.api_receipts.append(
                {
                    "authorized": authorized,
                    "browser": browser,
                    "body": body,
                    "ids": [record["id"] for record in self.site.records],
                    "out_of_scope_cookie_seen": "off_path=" in self.headers.get("Cookie", ""),
                }
            )
            if body.get("query", "").lstrip().startswith("mutation"):
                self.site.api_writes += 1
                return self.send_json({"errors": [{"message": "Writes disabled"}]}, 405)
            if not authorized:
                return self.send_json({"errors": [{"message": "Sign-in required"}]}, 401)
            if self.site.rotate_api_session:
                self.site.rotate_api_session = False
                self.site.secrets["cookie"] = uuid4().hex
                new_cookie = f"session={self.site.secrets['cookie']}; Path=/; Secure; HttpOnly"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Set-Cookie", new_cookie)
                self.send_header("Set-Cookie", "off_path=synthetic; Path=/other; Secure")
                self.end_headers()
                self.wfile.write(json.dumps({"data": {"records": self.site.records}}).encode())
                return

            self.send_json({"data": {"records": self.site.records}})

    site = Site(tmp_path, handler=AuthOnlyRecordHandler)
    site.rotate_api_session = False
    site.records = [{"id": "before-generation"}]
    site.sessions_active = True
    site.api_receipts = []
    site.record_visits = 0
    site.disable_read_view = False
    return cast(AbstractContextManager[AuthOnlyRecordsSite], closing(site))


@contextmanager
def rest_records_site(tmp_path: Path) -> Iterator[RestRecordsSite]:
    """Serve the published OpenAPI definition and protected REST operation on sibling HTTPS hosts.

    Args:
        tmp_path: Directory for the temporary HTTPS certificate and key.
    """
    with sibling_records_site(tmp_path, rest_app_handler(), rest_api_handler()) as site:
        site.collection_id = "7"
        site.record_kind = "initial"
        site.rest_receipts = []
        yield cast(RestRecordsSite, site)


def rest_app_handler() -> type[SiteRequestHandler]:
    """Serve the sign-in flow, REST records view and the published OpenAPI definition."""

    class RestAppHandler(sibling_app_handler()):
        """Let the browser discover an ordinary fetch from the signed-in records view."""

        def do_GET(
            self,
            *,
            fixtures_directory: Path = FIXTURES,
            records_view: str = RECORDS_VIEW,
            definition_path: str = REST_DEFINITION_PATH,
        ) -> None:
            """Serve the signed-in fixture pages, script and definition.

            Args:
                fixtures_directory: Directory holding the view, browser script and OpenAPI document.
                records_view: Path of the view that issues the REST read.
                definition_path: App path serving the published definition.
            """
            if not self.authenticated:
                return super().do_GET()
            if self.path == definition_path:
                definition = json.loads((fixtures_directory / "sibling-rest-openapi.json").read_text())
                definition["servers"] = [{"url": self.site.api_origin + "/api/v1"}]
                return self.send_json(definition)
            if self.path == "/sibling-rest-records.js":
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript")
                self.end_headers()
                self.wfile.write((fixtures_directory / "sibling-rest-records.js").read_bytes())
                return
            if self.path == records_view:
                self.site.record_visits += 1
                template = Template((fixtures_directory / "sibling-rest-records.html").read_text())
                return self.send_html(template.substitute(api_origin=self.site.api_origin))
            return super().do_GET()

    return RestAppHandler


def rest_api_handler() -> type[SiteRequestHandler]:
    """Serve one cookie-protected GET and record every request at the REST API."""
    from fixture_site import SiteRequestHandler

    class RestApiHandler(SiteRequestHandler):
        """Return ordered records only for the current collection and filter."""

        def do_GET(self) -> None:
            """Validate the session and operation arguments before returning records."""
            if not self.authenticated:
                return self.send_error(401)

            target = urlsplit(self.path)
            expected_path = f"/api/v1/collections/{self.site.collection_id}/records"
            if unquote(target.path) != expected_path or parse_qs(target.query) != {"record_kind": [self.site.record_kind]}:
                return self.send_error(404)

            self.send_response(200)
            self.send_header("Access-Control-Allow-Origin", self.site.app_origin)
            self.send_header("Access-Control-Allow-Credentials", "true")
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"records": self.site.records}).encode())

        def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
            """Record the request and response status without storing cookie values.

            Args:
                code: HTTP status returned to the caller.
                size: Response size reported by the HTTP handler, if available.
            """
            target = urlsplit(self.path)
            cookies = SimpleCookie(self.headers.get("Cookie", ""))
            session = cookies.get("session")
            self.site.rest_receipts.append(
                {
                    "method": self.command,
                    "url": f"https://{self.headers['Host']}{target.path}",
                    "query": parse_qs(target.query),
                    "authenticated": session is not None and session.value == self.site.secrets["cookie"],
                    "app_only_cookie_seen": "app_only" in cookies,
                    "browser": self.headers.get("Sec-Fetch-Mode") == "cors",
                    "status": code,
                }
            )

    return RestApiHandler


@contextmanager
def header_protected_records_site(tmp_path: Path) -> Iterator[HeaderProtectedRecordsSite]:
    """Serve the GraphQL app and API with separate logs for the landing and recorded operations.

    Args:
        tmp_path: Directory for the temporary HTTPS certificate and key.
    """
    with sibling_records_site(tmp_path, header_protected_app_handler(), header_protected_api_handler()) as site:
        site.role = None
        site.landing_receipts = []
        site.read_receipts = []
        site.api_requests = []
        yield cast(HeaderProtectedRecordsSite, site)


@contextmanager
def sibling_records_site(
    tmp_path: Path,
    app_handler: type[SiteRequestHandler],
    api_handler: type[SiteRequestHandler],
    *,
    app_host: str = APP_HOST,
    api_host: str = API_HOST,
) -> Iterator[Site]:
    """Run both fixture servers on Docker loopback using a certificate valid for both hosts.

    Args:
        tmp_path: Directory for the temporary HTTPS certificate and key.
        app_handler: Handler for the sign-in website.
        api_handler: Handler for the separate API.
        app_host: Loopback hostname on the fixture certificate for sign-in.
        api_host: Loopback hostname on the fixture certificate for API requests.
    """
    from fixture_site import Site

    with closing(Site(tmp_path, handler=app_handler)) as site:
        site.app_origin = f"https://{app_host}:{site.server.server_port}"
        site.url = site.app_origin + "/app"
        site.app_only_cookie_seen = False
        site.records = [{"id": "before-generation"}]
        site.record_visits = 0
        api = http.server.ThreadingHTTPServer(("127.0.0.1", 0), api_handler)
        api.site = site
        site.api_origin = f"https://{api_host}:{api.server_port}"
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(tmp_path / "server.crt", tmp_path / "server.key")
        api.socket = context.wrap_socket(api.socket, server_side=True)
        worker = threading.Thread(target=api.serve_forever, daemon=True)
        worker.start()
        try:
            yield site
        finally:
            api.shutdown()
            api.server_close()
            worker.join()


def sibling_app_handler() -> type[SiteRequestHandler]:
    """Provide the cookie scopes shared by the REST and GraphQL sign-in fixtures."""
    from fixture_site import SiteRequestHandler

    class SiblingAppHandler(SiteRequestHandler):
        """Set a parent-domain session cookie and a host-only control cookie on sign-in."""

        def redirect(self, path: str, cookie: str | None = None) -> None:
            """Set both cookies after MFA and delegate other redirects to the sign-in fixture.

            Args:
                path: URL path to return in the redirect response.
                cookie: Optional session or challenge cookie from the sign-in handler.
            """
            if path != "/app" or not cookie:
                return super().redirect(path, cookie)

            self.site.secrets["cookie"] = uuid4().hex
            self.send_response(303)
            self.send_header("Location", path)
            session = self.site.secrets["cookie"]
            self.send_header("Set-Cookie", f"session={session}; Domain=fixture.test; Path=/; Secure; HttpOnly; SameSite=Lax")
            self.send_header("Set-Cookie", "app_only=synthetic; Path=/; Secure; HttpOnly; SameSite=Lax")
            self.end_headers()

        def do_GET(self) -> None:
            """Record the host-only cookie at the app before serving the normal landing page."""
            self.observe_app_cookie()
            return super().do_GET()

        def observe_app_cookie(self) -> None:
            """Record whether the host-only cookie reached the signed-in landing page."""
            if self.path == "/app" and self.authenticated:
                cookies = SimpleCookie(self.headers.get("Cookie", ""))
                self.site.app_only_cookie_seen = "app_only" in cookies

    return SiblingAppHandler


def header_protected_app_handler() -> type[SiteRequestHandler]:
    """Serve the normal sign-in forms and app-origin pages that use the separate API."""

    class HeaderProtectedAppHandler(sibling_app_handler()):
        """Issue a fresh cookie and associated app-selected role on each successful MFA."""

        def redirect(self, path: str, cookie: str | None = None) -> None:
            """Rotate the role when the sign-in fixture issues a new session cookie.

            Args:
                path: URL path to return in the redirect response.
                cookie: Optional session or challenge cookie from the sign-in handler.
            """
            if path == "/app" and cookie:
                self.site.role = f"reader-{uuid4().hex}"
            return super().redirect(path, cookie)

        def do_GET(self, *, fixtures_directory: Path = FIXTURES, records_view: str = RECORDS_VIEW) -> None:
            """Serve the ordinary signed-in landing and the separate recorded read view.

            Args:
                fixtures_directory: Directory holding the synthetic application and consumer files.
                records_view: Path of the synthetic application's records view.
            """
            if not self.authenticated or self.path not in {"/app", records_view, "/header-protected-records.js"}:
                return super().do_GET()
            if self.path == "/header-protected-records.js":
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript")
                self.end_headers()
                self.wfile.write((fixtures_directory / "header-protected-records.js").read_bytes())
                return

            if self.path == "/app":
                self.site.counts["app"] += 1
                self.observe_app_cookie()
                view = "landing"
            else:
                self.site.record_visits += 1
                view = "records"
            template = Template((fixtures_directory / "header-protected-records.html").read_text())
            self.send_html(template.substitute(view=view, api_origin=self.site.api_origin, role=self.site.role))

    return HeaderProtectedAppHandler


def header_protected_api_handler() -> type[SiteRequestHandler]:
    """Authorize fixture queries only when the request has the cookie and current app headers."""
    from fixture_site import SiteRequestHandler

    class HeaderProtectedApiHandler(SiteRequestHandler):
        """Allow ordinary credentialed browser CORS and record the requests received by the API."""

        def do_GET(self) -> None:
            """Reject and record unexpected HTTP GETs at the API origin."""
            self.site.api_requests.append((self.command, self.path))
            self.send_error(405)

        def do_OPTIONS(self, *, api_path: str = API_PATH, landing_path: str = LANDING_PATH) -> None:
            """Permit the app's normal CORS preflight for the two known GraphQL operations.

            Args:
                api_path: Fixture path that serves the recorded API operation.
                landing_path: Fixture API path used by the sign-in landing page.
            """
            self.site.api_requests.append((self.command, self.path))
            if self.path not in {landing_path, api_path} or self.headers.get("Origin") != self.site.app_origin:
                return self.send_error(403)
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", self.site.app_origin)
            self.send_header("Access-Control-Allow-Credentials", "true")
            self.send_header("Access-Control-Allow-Methods", "POST")
            self.send_header("Access-Control-Allow-Headers", "content-type, apollographql-client-name, x-role-id, x-fixture-trace")
            self.end_headers()

        def do_POST(
            self,
            *,
            api_path: str = API_PATH,
            expected_client_name: str = CLIENT_NAME,
            landing_path: str = LANDING_PATH,
            expected_read_body: dict[str, object] = READ_BODY,
        ) -> None:
            """Return the current records and log the exact operation, auth context and outcome.

            Args:
                api_path: Fixture path that serves the recorded API operation.
                expected_client_name: Application identity required by the synthetic API.
                landing_path: Fixture API path used by the sign-in landing page.
                expected_read_body: JSON request body expected for the synthetic read.
            """
            self.site.api_requests.append((self.command, self.path))
            if self.path not in {landing_path, api_path}:
                return self.send_error(404)

            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            origin = self.headers.get("Origin")
            client_name = self.headers.get("apollographql-client-name")
            role = self.headers.get("x-role-id")
            cookies = SimpleCookie(self.headers.get("Cookie", ""))
            session = cookies.get("session")
            authenticated = session is not None and session.value == self.site.secrets["cookie"]
            if not authenticated:
                status = 401
            elif client_name != expected_client_name or role != self.site.role:
                status = 403
            else:
                status = 200

            if self.path == landing_path:
                self.site.landing_receipts.append({"origin": origin, "client_name": client_name, "role": role, "status": status})
                data = {"landing": "ready"}
            else:
                if status == 200 and body != expected_read_body:
                    status = 400
                data = {"records": self.site.records}
                self.site.read_receipts.append(
                    {
                        "method": self.command,
                        "url": f"https://{self.headers['Host']}{self.path}",
                        "authenticated": authenticated,
                        "app_only_cookie_seen": "app_only" in cookies,
                        "browser": self.headers.get("Sec-Fetch-Mode") == "cors",
                        "origin": origin,
                        "body": body,
                        "content_type": self.headers.get("Content-Type"),
                        "client_name": client_name,
                        "role": role,
                        "trace": self.headers.get("x-fixture-trace"),
                        "status": status,
                        "data": data if status == 200 else None,
                    }
                )

            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            if origin == self.site.app_origin:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Access-Control-Allow-Credentials", "true")
            self.end_headers()
            response = {"data": data} if status == 200 else {"errors": [{"message": "Fixture API rejected the request"}]}
            self.wfile.write(json.dumps(response).encode())

    return HeaderProtectedApiHandler


def expected_cross_origin_read(
    site: HeaderProtectedRecordsSite,
    *,
    browser: bool,
    api_path: str = API_PATH,
    expected_client_name: str = CLIENT_NAME,
    expected_read_body: dict[str, object] = READ_BODY,
) -> dict[str, object]:
    """Describe the exact browser or installed request and the current independent backend data.

    Args:
        site: Fixture that supplies the current role and expected backend records.
        browser: Whether to expect browser-only request headers.
        api_path: Fixture path that serves the recorded API operation.
        expected_client_name: Application identity required by the synthetic API.
        expected_read_body: JSON request body expected for the synthetic read.
    """
    return {
        "method": "POST",
        "url": site.api_origin + api_path,
        "authenticated": True,
        "app_only_cookie_seen": False,
        "browser": browser,
        "origin": site.app_origin if browser else None,
        "body": expected_read_body,
        "content_type": "application/json",
        "client_name": expected_client_name,
        "role": site.role,
        "trace": "browser-only" if browser else None,
        "status": 200,
        "data": {"records": site.records},
    }
