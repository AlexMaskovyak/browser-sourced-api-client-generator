"""Installed clients borrow only the selected tab in disposable, already-open Chrome."""

import http.server
import json
import os
import queue
import shutil
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import Iterable, Iterator
from pathlib import Path

import pytest
from playwright.sync_api import BrowserContext, Page, sync_playwright
from test_browser_page_reads import APOLLO_CLIENT_NAME, FIXTURES, QUERY, LocalPageRead, assert_client_matches_website, page_read_handler

from website_client.discovery_manifest import write_manifest
from website_client.discovery_manifest.records import Artifact, Manifest, Service
from website_client.pipeline import generate_from_manifest

REPOSITORY = Path(__file__).resolve().parents[2]
DOCKER_CHROMIUM = Path("/work/docker/test-chromium.sh")
CHROME = next(
    (
        path
        for path in (
            DOCKER_CHROMIUM,
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        )
        if path.is_file()
    ),
    None,
)
pytestmark = pytest.mark.skipif(CHROME is None, reason="Requires the Docker Chromium wrapper or installed Chrome; uses a disposable headless test profile")


ExistingBrowser = tuple[LocalPageRead, Path, subprocess.Popen[bytes], BrowserContext, Page]


@pytest.fixture(scope="module")
def installed_attachment_client(
    tmp_path_factory: pytest.TempPathFactory, *, docker_chromium: Path = DOCKER_CHROMIUM, fixtures_directory: Path = FIXTURES, recorded_query: str = QUERY
) -> tuple[Path, Path]:
    """Build and install the generated wheel without installing the generator into the consumer directory.

    Args:
        tmp_path_factory: Module-scoped factory for the generated wheel and independent consumer directory.
        docker_chromium: Path to the test Chromium launcher in Docker.
        fixtures_directory: Directory holding the synthetic application and consumer files.
        recorded_query: Query document used by the synthetic application.
    """
    root = tmp_path_factory.mktemp("installed-attachment")
    document = Artifact.create("read.graphql", "graphql-operations", recorded_query, "external")
    manifest = root / "manifest.json"
    api = Service.create("graphql", "https://example.test/graphql", operations=(document.id,))
    write_manifest(Manifest.create((document,), (api,)), manifest)
    project = root / "generated"
    generate_from_manifest(manifest, project, "page-read-client")
    if docker_chromium.is_file():
        build_command = ["poetry", "--directory", str(project), "build", "--format", "wheel"]
    else:
        build_command = [sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-build-isolation", "--wheel-dir", str(project / "dist"), str(project)]
    subprocess.run(
        build_command,
        check=True,
        capture_output=True,
        text=True,
    )
    installed = root / "installed"
    wheel = next((project / "dist").glob("*.whl"))
    subprocess.run([sys.executable, "-m", "pip", "install", "--no-deps", "--target", str(installed), str(wheel)], check=True, capture_output=True, text=True)
    consumer = root / "outside-source"
    consumer.mkdir()
    shutil.copyfile(fixtures_directory / "consume_browser_attachment.py", consumer / "read.py")
    return installed, consumer / "read.py"


@pytest.fixture
def existing_local_browser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, chrome_executable: Path | None = CHROME, repository_directory: Path = REPOSITORY
) -> Iterator[ExistingBrowser]:
    """Start a loopback-only HTTPS fixture and fresh Chrome publishing its own ephemeral DevTools port.

    Args:
        tmp_path: Directory for the disposable Chrome profile and test certificate.
        monkeypatch: Fixture that restores the import path after loading local certificate helpers.
        chrome_executable: Path to the installed test Chrome, if available.
        repository_directory: Repository root used for local test helpers.
    """
    monkeypatch.syspath_prepend(str(repository_directory / "docker"))
    from fixture_site import prepare_tls

    certificate, key = prepare_tls(tmp_path, trust_browser_ca=False)
    site = LocalPageRead(tmp_path, "same-origin")
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(certificate, key)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), page_read_handler(site))
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    site.url = f"https://127.0.0.1:{server.server_port}/app"
    site.endpoint = f"https://127.0.0.1:{server.server_port}/graphql"
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    profile = tmp_path / "chrome-profile"
    browser = subprocess.Popen(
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
        active_port = profile / "DevToolsActivePort"
        deadline = time.monotonic() + 20
        while not active_port.is_file():
            assert browser.poll() is None, "Disposable Chrome exited before publishing its debugging port"
            assert time.monotonic() < deadline, "Disposable Chrome did not publish DevToolsActivePort"
            time.sleep(0.05)
        published = active_port.read_text().splitlines()
        with sync_playwright() as playwright:
            connection = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{int(published[0])}")
            context = connection.contexts[0]
            page = context.pages[0]
            page.goto(site.url)
            page.evaluate("localStorage.setItem('selected-profile', 'synthetic-employee'); window.selectionMarker = 'keep-this-document'")
            context.new_page()
            yield site, profile, browser, context, page
    finally:
        browser.terminate()
        browser.wait(timeout=15)
        server.shutdown()
        server.server_close()
        worker.join()


def test_installed_attach_observes_native_read_and_keeps_selected_session(
    installed_attachment_client: tuple[Path, Path], existing_local_browser: ExistingBrowser, *, apollo_client_name: str = APOLLO_CLIENT_NAME
) -> None:
    """An installed read observes post-attachment headers, returns changed data, and leaves the selected tab and profile alive.

    Args:
        installed_attachment_client: Installed wheel location and independent consumer script.
        existing_local_browser: Disposable browser with one matching app tab and one additional tab.
        apollo_client_name: Client identity required by the synthetic GraphQL API.
    """
    installed, consumer = installed_attachment_client
    site, profile, chrome, context, page = existing_local_browser
    original_pages = list(context.pages)
    environment = dict(os.environ, PYTHONPATH=str(installed))
    process = subprocess.Popen(
        [sys.executable, str(consumer), site.endpoint, site.url, str(profile), str(installed)],
        cwd=consumer.parent,
        env=environment,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    output = queue.Queue()
    reader = threading.Thread(target=read_lines, args=(process.stdout, output), daemon=True)
    reader.start()
    try:
        first_line = next_output_line(process, output)
        assert first_line == "ATTACHED", first_line
        assert site.posts == [], "Attachment must not issue an API read"
        assert context.pages == original_pages
        assert page.url == site.url
        assert page.evaluate("window.selectionMarker") == "keep-this-document"

        page.get_by_role("button", name="Read status", exact=True).click()
        page.get_by_text("Read complete", exact=True).wait_for()
        assert len(site.posts) == 1
        site.status = "Changed only after attachment and the native read"
        process.stdin.write("\n")
        process.stdin.flush()
        process.stdin.close()
        process.wait(timeout=35)
        reader.join(timeout=2)
        assert process.returncode == 0, process.stderr.read()
        lines = list(output.queue)
        result_line = next(line for line in lines if line.startswith("CLIENT_RESULT "))
        assert json.loads(result_line.removeprefix("CLIENT_RESULT ")) == {"status": site.status}
        assert "DETACHED" in lines
        assert_client_matches_website(site)
        assert site.posts[1].headers.get("apollographql-client-name") == apollo_client_name
        assert chrome.poll() is None
        assert context.pages == original_pages
        assert page.url == site.url
        assert page.evaluate("window.selectionMarker") == "keep-this-document"
        assert page.evaluate("localStorage.getItem('selected-profile')") == "synthetic-employee"
        assert page.get_by_role("button", name="Read status", exact=True).is_visible()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)


def test_installed_attach_rejects_ambiguous_origin_without_changing_tabs(
    installed_attachment_client: tuple[Path, Path], existing_local_browser: ExistingBrowser
) -> None:
    """Two matching HTTPS tabs fail before a native or generated request and leave every original document alive.

    Args:
        installed_attachment_client: Installed wheel location and independent consumer script.
        existing_local_browser: Disposable browser with one matching tab before the test introduces a second.
    """
    installed, consumer = installed_attachment_client
    site, profile, chrome, context, page = existing_local_browser
    duplicate = context.new_page()
    duplicate.goto(site.url + "#duplicate")
    original_pages = list(context.pages)

    result = subprocess.run(
        [sys.executable, str(consumer), site.endpoint, site.url, str(profile), str(installed)],
        cwd=consumer.parent,
        env=dict(os.environ, PYTHONPATH=str(installed)),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=25,
    )

    assert result.returncode != 0
    assert "BrowserError" in result.stderr
    assert "ATTACHED" not in result.stdout
    assert site.posts == []
    assert chrome.poll() is None
    assert context.pages == original_pages
    assert page.url == site.url
    assert duplicate.url == site.url + "#duplicate"
    assert page.evaluate("window.selectionMarker") == "keep-this-document"


def read_lines(stream: Iterable[str], output: queue.Queue[str]) -> None:
    """Collect consumer output without blocking the browser driver's event loop.

    Args:
        stream: Text stream from the installed consumer's stdout.
        output: Shared queue receiving each line without its trailing newline.
    """
    for line in stream:
        output.put(line.rstrip("\n"))


def next_output_line(process: subprocess.Popen[str], output: queue.Queue[str]) -> str:
    """Return a consumer milestone or its first process failure within a bounded wait.

    Args:
        process: Installed consumer process whose stderr explains early exits.
        output: Queue receiving the consumer's stdout lines.
    """
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        try:
            return output.get(timeout=0.1)
        except queue.Empty:
            if process.poll() is not None:
                raise AssertionError(process.stderr.read())
    raise AssertionError("Installed consumer did not report attachment")
