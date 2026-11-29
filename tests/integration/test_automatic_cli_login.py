"""A generated read runs after MFA even when the installed command cannot read terminal input."""

import json
import os
import secrets
import subprocess
import tempfile
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright
from test_browser_login_and_pages import BROWSER
from test_existing_browser_attachment import DOCKER_CHROMIUM, REPOSITORY

pytestmark = pytest.mark.skipif(not DOCKER_CHROMIUM.is_file(), reason="Requires the Docker Chromium test container")

FIXTURES = REPOSITORY / "tests" / "fixtures"
RECORDS_VIEW = "/records"
API_PATH = "/record-api?operationName=ReadRecords"
REDIRECT_TARGET = "/unexpected-request"


@pytest.mark.parametrize("login_path", ["/login", "/app"], ids=["login-page", "discovery-entry"])
def test_installed_read_finishes_after_mfa_without_terminal_or_navigation(installed_records_cli, tmp_path, login_path):
    """After MFA alone from either entry, the CLI blocks incidental writes and fetches newer ordered IDs."""
    site, executable = installed_records_cli
    expected_ids = [record["id"] for record in site.after_sample]
    login_url = site.url.removesuffix("/app") + login_path

    result = sign_in_without_terminal_input(read_arguments(executable, site, login_url), site, tmp_path)

    assert result.returncode == 0, result.stderr
    assert [record["id"] for record in json.loads(result.stdout)["records"]] == expected_ids
    assert site.counts == {"password": 1, "mfa": 1, "app": 1}
    assert site.record_visits == 1, "The command should open the recorded view once after MFA"
    assert site.api_writes == 0, "Loading the recorded read view must block its incidental mutation"
    assert len(site.api_receipts) == 2, "Expected one native read and one direct read"
    native, direct = site.api_receipts
    assert native["browser"] and not direct["browser"]
    assert native["authorized"] and direct["authorized"]
    assert native["body"] == direct["body"]
    assert native["ids"] == ["during-session-capture"]
    assert direct["ids"] == expected_ids


@pytest.mark.parametrize("redirect_status", [307, 303])
def test_installed_read_stops_when_browser_sample_redirects(installed_records_cli, tmp_path, redirect_status):
    """A redirected sample must reach neither its destination nor the direct read, even if Chrome changes the method."""
    site, executable = installed_records_cli
    site.redirect_status = redirect_status
    login_url = site.url.removesuffix("/app") + "/login"

    result = sign_in_without_terminal_input(read_arguments(executable, site, login_url), site, tmp_path)

    assert site.redirect_requests == [], "The browser must stop every redirected request before its destination"
    assert result.returncode != 0
    assert not result.stdout
    assert site.counts == {"password": 1, "mfa": 1, "app": 1}
    assert site.record_visits == 1 and site.api_writes == 0
    assert len(site.api_receipts) == 1, "A rejected sample must stop before any direct read or retry"
    native = site.api_receipts[0]
    assert native["browser"] and native["authorized"]


@pytest.fixture
def installed_records_cli(tmp_path, monkeypatch):
    """Capture the synthetic view and install its generated wheel in an isolated Python environment."""
    monkeypatch.syspath_prepend(str(REPOSITORY / "docker"))
    monkeypatch.setenv("HOME", str(tmp_path))
    from test_login import install_generated_wheel

    with records_site(tmp_path) as site:
        capture = tmp_path / "capture"
        project = tmp_path / "generated"
        capture_record_read(site, capture)
        subprocess.run(
            ["website-client", "generate", "--manifest", str(capture / "manifest.json"), "--name", "automatic-record-client", "--output", str(project)],
            check=True,
            capture_output=True,
            text=True,
        )
        monkeypatch.delenv("PYTHONPATH", raising=False)
        installed = tmp_path / "installed"
        install_generated_wheel(project, installed)

        site.records = [{"id": "during-session-capture"}]
        site.after_sample = [{"id": "fresh-z"}, {"id": "fresh-a"}]
        site.session_context = secrets.token_hex(16)
        site.attempt_write = True
        site.api_receipts.clear()
        site.record_visits = 0
        site.counts = dict.fromkeys(site.counts, 0)
        yield site, installed / "bin/automatic-record-client"


def read_arguments(executable, site, login_url):
    """Build the documented read invocation without session headers or application navigation inputs."""
    return [
        str(executable),
        "ReadRecords",
        "--url",
        site.url.removesuffix("/app") + API_PATH,
        "--login",
        "--login-url",
        login_url,
        *BROWSER,
    ]


def capture_record_read(site, output):
    """Use normal discovery and observe the protected read from the user-selected view."""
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
    """Wait for passive recording before the user's navigation."""
    command.pump()
    return "Capture started" in command.output


def sign_in_without_terminal_input(args, site, tmp_path):
    """Drive only browser controls while stdin stays closed during the entire installed read."""
    from terminal_command import eventually

    # Chromium binds a Unix socket using the profile path, which has a short length limit.
    with tempfile.TemporaryDirectory(prefix="cli-", dir="/tmp") as directory:
        profiles = Path(directory)
        environment = {**os.environ, "TMPDIR": str(profiles), "SSL_CERT_FILE": str(tmp_path / "ca.crt")}
        with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=environment, text=True) as process:
            try:
                eventually(lambda: process.poll() is not None or browser_port_file(profiles))
                if process.poll() is None:
                    port = int(browser_port_file(profiles).read_text().splitlines()[0])
                    with sync_playwright() as playwright:
                        browser = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
                        page = browser.contexts[0].pages[0]
                        page.locator('input[name="username"]').fill(site.secrets["username"])
                        page.locator('input[name="password"]').fill(site.secrets["password"])
                        page.get_by_role("button", name="Sign in").click()
                        code = page.locator('input[name="code"]')
                        code.wait_for()
                        assert site.api_receipts == [] and site.record_visits == 0, "The read must wait for MFA"
                        code.fill(site.secrets["code"])
                        page.get_by_role("button", name="Verify").click(no_wait_after=True)
                        stdout, stderr = process.communicate(timeout=25)
                else:
                    stdout, stderr = process.communicate()
                assert not list(profiles.glob("website-client-browser-*")), "The command should remove its temporary Chrome profile"
                return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)
            finally:
                if process.poll() is None:
                    process.kill()


def browser_port_file(profiles):
    """Return the test-only loopback browser port published by the Chromium test wrapper."""
    return next(profiles.glob("website-client-browser-*/DevToolsActivePort"), None)


def records_site(tmp_path):
    """Serve the existing password/MFA fixture with a separate protected record view and API."""
    from contextlib import closing

    from fixture_site import Site, SiteRequestHandler

    class RecordHandler(SiteRequestHandler):
        """Require the secure session cookie and the authenticated view's fresh context value."""

        def parse_request(self):
            """Record every request to the redirect destination regardless of HTTP method."""
            if not super().parse_request():
                return False
            if self.path != REDIRECT_TARGET:
                return True
            self.site.redirect_requests.append(self.command)
            self.send_error(409)
            return False

        def do_GET(self):
            """Let only authenticated viewers load the records page and its script."""
            if self.path not in {RECORDS_VIEW, "/records.js"}:
                return super().do_GET()
            if not self.authenticated:
                return self.redirect("/login")
            if self.path == RECORDS_VIEW:
                self.site.record_visits += 1
                return self.send_html((FIXTURES / "automatic-login-records.html").read_text())
            script = (
                (FIXTURES / "automatic-login-records.js")
                .read_text()
                .replace("__CONTEXT__", json.dumps(self.site.session_context))
                .replace("__ATTEMPT_WRITE__", json.dumps(self.site.attempt_write))
            )
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript")
            self.end_headers()
            self.wfile.write(script.encode())

        def do_POST(self):
            """Log each endpoint call and change the authoritative result after the browser sample."""
            if self.path != API_PATH:
                return super().do_POST()
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            authorized = self.authenticated and self.headers.get("X-Fixture-Context") == self.site.session_context
            browser = self.headers.get("Sec-Fetch-Mode") == "cors"
            self.site.api_receipts.append({"authorized": authorized, "browser": browser, "body": body, "ids": [record["id"] for record in self.site.records]})
            if body.get("query", "").lstrip().startswith("mutation"):
                self.site.api_writes += 1
                return self.send_json({"errors": [{"message": "Writes disabled"}]}, 405)
            if not authorized:
                return self.send_json({"errors": [{"message": "Read rejected"}]}, 403)
            status = self.site.redirect_status if browser else self.site.direct_status
            if status in (303, 307):
                self.send_response(status)
                self.send_header("Location", REDIRECT_TARGET)
                self.end_headers()
                return
            if status in (401, 403):
                return self.send_json({"errors": [{"message": "Session expired"}]}, status)
            records = self.site.records
            if browser and self.site.after_sample is not None:
                self.site.records = self.site.after_sample
            self.send_json({"data": {"records": records}})

    site = Site(tmp_path, handler=RecordHandler)
    site.records = [{"id": "before-generation"}]
    site.session_context = secrets.token_hex(16)
    site.after_sample = None
    site.attempt_write = False
    site.api_receipts = []
    site.record_visits = 0
    site.redirect_status = None
    site.direct_status = None
    site.redirect_requests = []
    return closing(site)
