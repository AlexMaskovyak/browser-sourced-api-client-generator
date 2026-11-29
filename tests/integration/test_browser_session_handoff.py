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
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import sync_playwright
from test_existing_browser_attachment import CHROME, REPOSITORY, next_output_line, read_lines
from test_native_profile_reads import BODY, FIXTURES, ProfileSite, install_captured_client

pytestmark = pytest.mark.skipif(CHROME is None, reason="Requires disposable headless Chrome or the Docker Chromium wrapper")


RENAME_RECORD = {"operationName": "RenameRecord", "query": "mutation RenameRecord { renameRecord { id } }", "variables": {}}


@dataclass
class HandoffSite(ProfileSite):
    """Require independent session and selected-profile proof on each backend read."""

    cookie: str = field(default_factory=lambda: "fixture_session=" + secrets.token_hex(16), repr=False)
    context_token: str = field(default_factory=lambda: secrets.token_hex(16), repr=False)
    apollo_name: str = "independent-handoff-fixture"
    sign_ins: int = 0
    read_status: int = 200
    writes: int = 0


@pytest.fixture
def handoff_browser(tmp_path, monkeypatch):
    """Serve a private HTTPS app and launch only a disposable local Chrome profile."""
    monkeypatch.syspath_prepend(str(REPOSITORY / "docker"))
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
            str(CHROME),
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
            browser = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{int(port_file.read_text().splitlines()[0])}")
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


def test_installed_handoff_refreshes_once_then_reads_after_chrome_exits(handoff_browser, tmp_path):
    """Automatic capture preserves cookie and generic app context, detaches, and returns new backend records through the installed API after Chrome closes."""
    site, profile, chrome, context, page, ca = handoff_browser
    installed, consumer = install_captured_client(site, tmp_path)
    shutil.copyfile(FIXTURES / "consume_browser_session_handoff.py", consumer)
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
        assert next_output_line(process, output) == "CAPTURED"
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
        expected_body = json.dumps(BODY, separators=(",", ":")).encode()
        assert api_receipt["target"] == native_receipt["target"] == "/graphql?operationName=ListRecords"
        assert api_receipt["bytes"] == native_receipt["bytes"] == expected_body
        assert api_receipt["authorized"] is True
        assert api_receipt["response"] == {"data": {"records": expected_records}}
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)


@pytest.mark.parametrize(("interface", "backend_status"), [("cli", 200), ("python", 200), ("cli", 503)])
def test_installed_public_handoff_reads_after_chrome_exits(handoff_browser, tmp_path, interface, backend_status):
    """The installed command and Python method send one direct GraphQL read after Chrome exits, even on HTTP failure."""
    site, profile, chrome, context, page, ca = handoff_browser
    installed, consumer = install_captured_client(site, tmp_path)
    command, environment = public_consumer(interface, "ListRecords", site, profile, ca, installed, consumer)
    initial_requests = len(site.receipts)
    initial_loads = site.app_loads
    initial_pages = list(context.pages)
    initial_records = site.records["employee"]

    with subprocess.Popen(
        command, cwd=consumer.parent, env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    ) as process:
        try:
            wait_for_python_connection(process, consumer.parent / "connecting")
            captured_requests = site.receipts[initial_requests:]
            assert len(captured_requests) == 1, "Capture should observe one authenticated browser read before Python connects"
            assert captured_requests[0]["response"] == {"data": {"records": initial_records}}
            assert captured_requests[0]["authorized"] is True
            assert site.app_loads == initial_loads + 1
            assert chrome.poll() is None, "Capturing session context should leave the existing browser open"
            assert context.pages == initial_pages and page.url == site.url
            assert site.sign_ins == 1

            chrome.terminate()
            chrome.wait(timeout=15)
            site.records["employee"] = [{"id": f"{interface}-changed-z"}, {"id": f"{interface}-changed-a"}]
            site.read_status = backend_status
            (consumer.parent / "resume").touch()
            stdout, stderr = process.communicate(timeout=35)
        finally:
            if process.poll() is None:
                process.kill()

    direct_requests = site.receipts[initial_requests + 1 :]
    assert len(direct_requests) == 1, "A handoff must send one read, including after a backend error"
    assert (consumer.parent / "connecting").read_text().splitlines() == ["connect"]
    direct_request = direct_requests[0]
    assert direct_request["method"] == "POST"
    assert direct_request["target"] == captured_requests[0]["target"] == "/graphql?operationName=ListRecords"
    assert direct_request["bytes"] == captured_requests[0]["bytes"] == json.dumps(BODY, separators=(",", ":")).encode()
    assert direct_request["authorized"] is True
    assert direct_request["status"] == backend_status
    assert site.app_loads == initial_loads + 1, "The actual result must not come from a browser page refresh"
    assert (site.sign_ins, site.writes) == (1, 0)
    if backend_status == 503:
        assert process.returncode != 0
        assert "HTTP 503" in stderr
        assert not stdout
        return

    assert process.returncode == 0, stderr
    backend_records = site.records["employee"]
    backend_ids = [record["id"] for record in backend_records]
    returned_ids = [record["id"] for record in json.loads(stdout)["records"]]
    assert direct_request["response"] == {"data": {"records": backend_records}}
    assert returned_ids == backend_ids
    print(f"{interface}: backend IDs {backend_ids}, installed IDs {returned_ids}, one capture and one direct read")


@pytest.mark.parametrize("interface", ["cli", "python"])
def test_installed_public_handoff_rejects_a_confirmed_write(handoff_browser, tmp_path, interface):
    """Even explicit write permission cannot send a generated mutation through the read-only handoff."""
    site, profile, _, _, _, ca = handoff_browser
    write_observation = {
        "request": {"url": site.endpoint, "method": "POST", "postData": {"text": json.dumps(RENAME_RECORD)}},
        "response": {"status": 200, "content": {"mimeType": "application/json", "text": '{"data":{"renameRecord":{"id":"synthetic-record"}}}'}},
    }
    installed, consumer = install_captured_client(site, tmp_path, additional_observations=[write_observation])
    command, environment = public_consumer(interface, "RenameRecord", site, profile, ca, installed, consumer)
    before = (site.sign_ins, site.app_loads, len(site.receipts), site.writes)

    result = subprocess.run(command, cwd=consumer.parent, env=environment, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=35)

    assert result.returncode != 0
    assert "read-only" in result.stderr, result.stderr
    assert not result.stdout
    assert (site.sign_ins, site.app_loads, len(site.receipts), site.writes) == before
    assert not (consumer.parent / "connecting").exists()


def public_consumer(interface, operation, site, profile, ca, installed, consumer):
    """Build public wheel invocations and add a process-local barrier for observing the Python socket."""
    hook = consumer.parent / "sitecustomize.py"
    shutil.copyfile(FIXTURES / "browser_handoff_socket_barrier.py", hook)
    environment = dict(
        os.environ,
        PYTHONPATH=os.pathsep.join((str(installed), str(consumer.parent))),
        SSL_CERT_FILE=str(ca),
        HANDOFF_TEST_BARRIER=str(consumer.parent),
        HANDOFF_TEST_BACKEND_PORT=str(urlsplit(site.endpoint).port),
    )
    if interface == "python":
        shutil.copyfile(FIXTURES / "consume_public_browser_handoff.py", consumer)
        return [sys.executable, str(consumer), site.endpoint, site.url, str(profile), str(installed), operation], environment

    command = [
        str(installed / "bin/native-profile-client"),
        operation,
        "--url",
        site.endpoint,
        "--browser-handoff",
        "--login-url",
        site.url,
        "--profile",
        str(profile),
    ]
    if operation == "RenameRecord":
        command += ["--confirm-write", operation]
    return command, environment


def wait_for_python_connection(process, marker):
    """Report early command errors and require the direct Python connect before changing backend data."""
    deadline = time.monotonic() + 30
    while not marker.is_file():
        if process.poll() is not None:
            stdout, stderr = process.communicate()
            pytest.fail(f"Installed consumer exited {process.returncode} before a direct Python connection.\n{stderr}{stdout}")
        assert time.monotonic() < deadline, "Installed consumer did not attempt a direct Python connection"
        time.sleep(0.02)


def handoff_handler(site):
    """Check the website's native cookie and context at the actual receiving backend."""

    class Handler(http.server.BaseHTTPRequestHandler):
        """Serve a synthetic signed-in view without exposing any session through test output."""

        def log_message(self, *_arguments):
            """Suppress request and synthetic credential logging."""

        def do_GET(self):
            """Issue a secure HttpOnly session cookie and the application's own read code."""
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
                content = (FIXTURES / "browser-session-handoff.html").read_bytes()
                media_type = "text/html"
            elif self.path == "/app.js":
                content = (
                    (FIXTURES / "browser-session-handoff.js")
                    .read_text()
                    .replace("__ENDPOINT__", json.dumps(site.endpoint))
                    .replace("__BODY__", json.dumps(BODY, separators=(",", ":")))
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

        def do_POST(self):
            """Reject absent session context and compare fresh reads with independent backend records."""
            raw_body = self.rfile.read(int(self.headers["Content-Length"]))
            body = json.loads(raw_body)
            authorized = (
                self.headers.get("Cookie") == site.cookie
                and self.headers.get("X-Profile-Context") == site.context_token
                and self.headers.get("apollographql-client-name") == site.apollo_name
            )
            exact_read = self.path == "/graphql?operationName=ListRecords" and body == BODY
            if authorized and body == RENAME_RECORD:
                site.writes += 1
            status = site.read_status if authorized and exact_read else 403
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
