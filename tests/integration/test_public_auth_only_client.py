"""Installed clients sign in once via login, close Chrome, and run normalized Python and CLI reads without URLs."""

import json
import os
import subprocess
from contextlib import closing
from uuid import uuid4

import pytest
from test_browser_login_and_pages import BROWSER
from test_existing_browser_attachment import DOCKER_CHROMIUM, REPOSITORY

pytestmark = pytest.mark.skipif(not DOCKER_CHROMIUM.is_file(), reason="Requires the Docker Chromium test container")

FIXTURES = REPOSITORY / "tests" / "fixtures"
RECORDS_VIEW = "/records"
API_PATH = "/record-api?operationName=ReadRecords"


def test_installed_python_and_cli_read_fresh_records_after_mfa_login_without_visiting_read_view(installed_public_client, tmp_path):
    """After record-client login completes MFA and closes Chrome, Python and CLI each send one authorized request without URL flags."""
    site, installed = installed_public_client
    profile = tmp_path / "private-profile"

    run_installed_login(installed / "bin/record-client", site, profile)

    assert site.counts == {"password": 1, "mfa": 1, "app": 1}
    assert site.record_visits == 0, "Login must not visit the recorded read view"
    assert site.api_receipts == [], "Login must not send the application API query"

    for interface in ("python", "cli"):
        fresh_ids = [f"{interface}-z-{uuid4().hex[:6]}", f"{interface}-a-{uuid4().hex[:6]}"]
        site.records = [{"id": value} for value in fresh_ids]
        receipts_before = len(site.api_receipts)

        result = run_installed_read(installed, interface, profile, tmp_path)

        assert result.returncode == 0, result.stdout + result.stderr
        returned = json.loads(result.stdout)
        assert [record["id"] for record in returned["records"]] == fresh_ids
        assert site.counts == {"password": 1, "mfa": 1, "app": 1}, "Read must not reopen browser login"
        assert site.record_visits == 0, "Read must not visit the recorded read view"
        assert site.api_writes == 0
        new_receipts = site.api_receipts[receipts_before:]
        assert len(new_receipts) == 1, "Expected exactly one backend request per installed read"
        receipt = new_receipts[0]
        assert receipt["authorized"] is True
        assert receipt["browser"] is False, "Expected the generated Python client, not Chrome, to send the API request"
        assert receipt["body"]["operationName"] == "ReadRecords"
        assert receipt["ids"] == fresh_ids


def test_installed_client_succeeds_when_read_view_is_removed_after_generation(installed_public_client, tmp_path):
    """Removing the captured read view after generation still allows login and CLI reads to succeed."""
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


def test_installed_python_and_cli_report_expired_auth_without_reopening_chrome(installed_public_client, tmp_path):
    """After the backend invalidates the session, Python and CLI report authentication_required after one request without login."""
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
def installed_public_client(tmp_path, monkeypatch):
    """Capture a read from a separate view during discovery and install its generated wheel in isolation."""
    monkeypatch.syspath_prepend(str(REPOSITORY / "docker"))
    monkeypatch.setenv("HOME", str(tmp_path))
    from test_login import install_generated_wheel

    with auth_only_records_site(tmp_path) as site:
        capture = tmp_path / "capture"
        project = tmp_path / "generated"
        capture_record_read(site, capture)
        subprocess.run(
            ["website-client", "generate", "--manifest", str(capture / "manifest.json"), "--name", "record-client", "--output", str(project)],
            check=True,
            capture_output=True,
            text=True,
        )
        monkeypatch.delenv("PYTHONPATH", raising=False)
        installed = tmp_path / "installed"
        install_generated_wheel(project, installed)

        site.records = [{"id": "fresh-z"}, {"id": "fresh-a"}]
        site.api_receipts.clear()
        site.record_visits = 0
        site.api_writes = 0
        site.counts = dict.fromkeys(site.counts, 0)
        yield site, installed


def capture_record_read(site, output):
    """Run normal discovery, sign in through MFA, and open the read view once so discovery captures the query."""
    from terminal_command import Command, eventually
    from test_login import complete_login

    args = ["discover", "--url", site.url, "--output", str(output), *BROWSER]
    command = Command(site, args=args)
    try:
        eventually(command.ready)
        command.connect()
        complete_login(command, site)
        os.write(command.terminal, b"\n")
        eventually(lambda: capture_started(command))
        page = command.connection.page
        page.goto(site.url.removesuffix("/app") + RECORDS_VIEW)
        page.locator("#records").filter(has_text="before-generation").wait_for()
        os.write(command.terminal, b"\n")
        assert command.wait() == 0, command.output
        command.cleanup_verified()
    finally:
        command.stop()


def capture_started(command):
    """Wait for passive discovery recording to start before navigating to the read view."""
    command.pump()
    return "Capture started" in command.output


def run_installed_login(executable, site, profile):
    """Sign in once through record-client login without URL flags and verify Chrome closes cleanly."""
    from terminal_command import Command, eventually
    from test_login import complete_login

    environment = {**os.environ, "WEBSITE_CLIENT_PROFILE": str(profile)}
    command = Command(site, executable=str(executable), args=["login", *BROWSER], env=environment)
    try:
        eventually(command.ready)
        command.connect()
        complete_login(command, site)
        os.write(command.terminal, b"\n")
        assert command.wait() == 0, command.output
        command.cleanup_verified()
    finally:
        command.stop()


def run_installed_read(installed, interface, profile, tmp_path):
    """Run Client().read_records() or record-client read-records with no URL flags, no browser, and stdin closed."""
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
        arguments = [str(installed / "bin/python"), "-I", "-c", "import json; from record_client import Client; print(json.dumps(Client().read_records()))"]
    else:
        arguments = [str(installed / "bin/record-client"), "read-records"]
    return subprocess.run(
        arguments,
        cwd=tmp_path,
        env=environment,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )


def auth_only_records_site(tmp_path):
    """Serve a synthetic HTTPS site whose API authenticates on the MFA session cookie alone without requiring a read-view visit."""
    from fixture_site import Site, SiteRequestHandler

    class AuthOnlyRecordHandler(SiteRequestHandler):
        """Authenticate the API with the active MFA session cookie and log every request."""

        def do_GET(self):
            """Serve the read view during discovery and track any unexpected read-view visit during installed use."""
            if self.path not in {RECORDS_VIEW, "/records.js"}:
                return super().do_GET()
            if not self.authenticated:
                return self.redirect("/login")
            if self.path == RECORDS_VIEW:
                self.site.record_visits += 1
                if self.site.disable_read_view:
                    self.send_error(404)
                    return
                self.send_html((FIXTURES / "auth-only-records.html").read_text())
                return
            script = (FIXTURES / "auth-only-records.js").read_text()
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript")
            self.end_headers()
            self.wfile.write(script.encode())

        def do_POST(self):
            """Log each API call and enforce active MFA session authorization."""
            if self.path != API_PATH:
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
                }
            )
            if body.get("query", "").lstrip().startswith("mutation"):
                self.site.api_writes += 1
                return self.send_json({"errors": [{"message": "Writes disabled"}]}, 405)
            if not authorized:
                return self.send_json({"errors": [{"message": "Sign-in required"}]}, 401)
            self.send_json({"data": {"records": self.site.records}})

    site = Site(tmp_path, handler=AuthOnlyRecordHandler)
    site.records = [{"id": "before-generation"}]
    site.sessions_active = True
    site.api_receipts = []
    site.record_visits = 0
    site.disable_read_view = False
    return closing(site)
