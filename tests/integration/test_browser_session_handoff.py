"""Installed clients capture one native session and then read without a running browser."""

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
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import BrowserContext, Page, sync_playwright
from test_existing_browser_attachment import CHROME, REPOSITORY, next_output_line, read_lines
from test_native_profile_reads import BODY, FIXTURES, ProfileSite, install_captured_client

pytestmark = pytest.mark.skipif(CHROME is None, reason="Requires disposable headless Chrome or the Docker Chromium wrapper")


@dataclass
class HandoffSite(ProfileSite):
    """Require independent session and selected-profile proof on each backend read."""

    cookie: str = field(default_factory=lambda: "fixture_session=" + secrets.token_hex(16), repr=False)
    context_token: str = field(default_factory=lambda: secrets.token_hex(16), repr=False)
    apollo_name: str = "independent-handoff-fixture"
    sign_ins: int = 0


HandoffBrowser = tuple[HandoffSite, Path, subprocess.Popen[bytes], BrowserContext, Page, Path]


@pytest.fixture
def handoff_browser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, chrome_executable: Path | None = CHROME, repository_directory: Path = REPOSITORY
) -> Iterator[HandoffBrowser]:
    """Serve a private HTTPS app and launch only a disposable local Chrome profile.

    Args:
        tmp_path: Directory for the fixture certificate and disposable Chrome profile.
        monkeypatch: Fixture that restores the import path after loading local certificate helpers.
        chrome_executable: Path to the installed test Chrome, if available.
        repository_directory: Repository root used for local test helpers.
    """
    monkeypatch.syspath_prepend(str(repository_directory / "docker"))
    from fixture_site import prepare_tls

    certificate, key = prepare_tls(tmp_path, trust_browser_ca=False)
    site = HandoffSite()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handoff_handler(site))
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(certificate, key)
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    site.url = f"https://127.0.0.1:{server.server_port}/app"
    site.endpoint = f"https://127.0.0.1:{server.server_port}/graphql?operationName=ListRecords"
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
            page.goto(site.url.removesuffix("/app") + "/sign-in")
            page.locator("#result").filter(has_text="captured-employee").wait_for()
            context.new_page()
            yield site, profile, chrome, context, page, tmp_path / "ca.crt"
    finally:
        if chrome.poll() is None:
            chrome.terminate()
            chrome.wait(timeout=15)
        server.shutdown()
        server.server_close()
        worker.join()


def test_installed_handoff_refreshes_once_then_reads_after_chrome_exits(
    handoff_browser: HandoffBrowser, tmp_path: Path, *, recorded_body: dict[str, object] = BODY, fixtures_directory: Path = FIXTURES
) -> None:
    """Automatic capture preserves cookie and generic app context, detaches, and returns new backend records through the installed API after Chrome closes.

    Args:
        handoff_browser: Disposable Chrome and its selected tab, test certificate, and backend request log.
        tmp_path: Directory for the capture, generated client, and independent install.
        recorded_body: GraphQL request body recorded by the synthetic application.
        fixtures_directory: Directory holding the synthetic application and consumer files.
    """
    site, profile, chrome, context, page, ca = handoff_browser
    installed, consumer = install_captured_client(site, tmp_path)
    shutil.copyfile(fixtures_directory / "consume_browser_session_handoff.py", consumer)
    original_pages = list(context.pages)
    previous_loads = site.app_loads
    previous_requests = len(site.receipts)
    process = subprocess.Popen(
        [sys.executable, str(consumer), site.endpoint, site.url, str(profile), str(installed)],
        cwd=consumer.parent,
        env=dict(os.environ, PYTHONPATH=str(installed), SSL_CERT_FILE=str(ca)),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    output = queue.Queue()
    reader = threading.Thread(target=read_lines, args=(process.stdout, output), daemon=True)
    reader.start()
    try:
        handoff_milestone = next_output_line(process, output)

        assert handoff_milestone == "CAPTURED"
        assert site.app_loads == previous_loads + 1, "Capture must refresh the selected application view once"
        assert len(site.receipts) == previous_requests + 1, "Capture must sample one native request without replaying it"
        assert chrome.poll() is None, "Capture must detach without closing user-owned Chrome"
        assert context.pages == original_pages
        assert page.url == site.url
        assert page.locator("#result").filter(has_text="captured-employee").is_visible()
        native_receipt = site.receipts[-1]
        assert native_receipt["response"] == {"data": {"records": site.records["employee"]}}

        chrome.terminate()
        chrome.wait(timeout=15)
        expected_records = [{"id": "new-after-browser-exit-z"}, {"id": "new-after-browser-exit-a"}]
        site.records["employee"] = expected_records
        process.stdin.write("\n")
        process.stdin.flush()
        process.stdin.close()
        process.wait(timeout=35)
        reader.join(timeout=2)

        assert process.returncode == 0, process.stderr.read()
        result_line = next(line for line in list(output.queue) if line.startswith("CLIENT_RESULT "))
        observed_result = json.loads(result_line.removeprefix("CLIENT_RESULT "))
        assert observed_result == {"records": expected_records}
        assert site.app_loads == previous_loads + 1, "An API read must not refresh the application after capture"
        assert len(site.receipts) == previous_requests + 2, "The installed method must issue one independent backend read"
        api_receipt = site.receipts[-1]
        expected_body = json.dumps(recorded_body, separators=(",", ":")).encode()
        assert api_receipt["target"] == native_receipt["target"] == "/graphql?operationName=ListRecords"
        assert api_receipt["bytes"] == native_receipt["bytes"] == expected_body
        assert api_receipt["authorized"] is True
        assert api_receipt["response"] == {"data": {"records": expected_records}}
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)


def handoff_handler(site: HandoffSite) -> type[http.server.BaseHTTPRequestHandler]:
    """Check the website's native cookie and context at the actual receiving backend.

    Args:
        site: Fixture state with current records and session values required by the backend.
    """

    class Handler(http.server.BaseHTTPRequestHandler):
        """Serve a synthetic signed-in view without exposing any session through test output."""

        def log_message(self, *_arguments: object) -> None:
            """Suppress request and synthetic credential logging.

            Args:
                *_arguments: HTTP server log format and values, left unused to avoid logging session details.
            """

        def do_GET(self, *, recorded_body: dict[str, object] = BODY, fixtures_directory: Path = FIXTURES) -> None:
            """Issue a secure HttpOnly session cookie and the application's own read code.

            Args:
                recorded_body: GraphQL request body recorded by the synthetic application.
                fixtures_directory: Directory holding the synthetic application and consumer files.
            """
            if self.path == "/sign-in":
                site.sign_ins += 1
                self.send_response(302)
                self.send_header("Location", "/app")
                self.send_header("Set-Cookie", site.cookie + "; Secure; HttpOnly; SameSite=Lax; Path=/")
                self.end_headers()
                return
            if self.path == "/app":
                site.app_loads += 1
                if self.headers.get("Cookie") != site.cookie:
                    self.send_error(401)
                    return
                content = (fixtures_directory / "browser-session-handoff.html").read_bytes()
                media_type = "text/html"
            elif self.path == "/app.js":
                content = (
                    (fixtures_directory / "browser-session-handoff.js")
                    .read_text()
                    .replace("__ENDPOINT__", json.dumps(site.endpoint))
                    .replace("__BODY__", json.dumps(recorded_body, separators=(",", ":")))
                    .replace("__CONTEXT__", json.dumps(site.context_token))
                    .replace("__APOLLO__", json.dumps(site.apollo_name))
                    .encode()
                )
                media_type = "text/javascript"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", media_type)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(content)

        def do_POST(self, *, recorded_body: dict[str, object] = BODY) -> None:
            """Reject absent session context and compare fresh reads with independent backend records.

            Args:
                recorded_body: GraphQL request body recorded by the synthetic application.
            """
            raw_body = self.rfile.read(int(self.headers["Content-Length"]))
            body = json.loads(raw_body)
            authorized = (
                self.headers.get("Cookie") == site.cookie
                and self.headers.get("X-Profile-Context") == site.context_token
                and self.headers.get("apollographql-client-name") == site.apollo_name
            )
            exact_read = self.path == "/graphql?operationName=ListRecords" and body == recorded_body
            status = 200 if authorized and exact_read else 403
            response = {"data": {"records": site.records["employee"]}} if status == 200 else {"errors": [{"message": "Read rejected"}]}
            site.receipts.append(
                {
                    "method": "POST",
                    "path": urlsplit(self.path).path,
                    "target": self.path,
                    "body": body,
                    "bytes": raw_body,
                    "authorized": authorized,
                    "status": status,
                    "response": response,
                }
            )
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(json.dumps(response).encode())

    return Handler
