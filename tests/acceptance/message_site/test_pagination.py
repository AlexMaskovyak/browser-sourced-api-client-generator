"""Independent pagination acceptance: natural browser discovery and installed live reads."""

import copy
import json
import os
import ssl
import subprocess
from hashlib import sha256
from http import HTTPStatus
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

import httpx
import pytest

from .support import BROWSER_PATH, GeneratedApplication, install_application, resolve_local_schema


@pytest.fixture
def pagination_site(tmp_path, monkeypatch):
    """Serve two disposable HTTPS pages and retain every request even when an assertion fails."""
    if not Path("/work/docker/test-chromium.sh").is_file():
        pytest.skip("Requires the installed-wheel Chromium test container")
    monkeypatch.syspath_prepend("/work/docker")
    from pagination_site import PaginationSite
    from test_login import assert_container_environment

    assert_container_environment()
    monkeypatch.setenv("HOME", str(tmp_path))
    site = PaginationSite(tmp_path)
    try:
        yield site
    finally:
        site.save_requests(tmp_path / "pagination-requests.json")
        site.close()


def test_fixture_pagination_requires_mfa_and_accepts_only_current_cursor(pagination_site, tmp_path):
    """Two authenticated pages have ordered nested records; password-only, unknown and stale cursors fail."""
    site = pagination_site
    trust = ssl.create_default_context(cafile=str(tmp_path / "ca.crt"))
    with httpx.Client(base_url=site.url.rsplit("/", 1)[0], verify=trust) as client:
        assert client.get("/messages").status_code == 401
        assert client.post("/login", data={key: site.secrets[key] for key in ("username", "password")}).status_code == 303
        assert client.get("/messages").status_code == 401
        assert client.post("/mfa", data={"code": "incorrect"}).status_code == 401
        assert client.get("/messages").status_code == 401
        assert client.post("/mfa", data={"code": site.secrets["code"]}).status_code == 303

        expected_records = copy.deepcopy(site.records)
        requests_before = len(site.page_requests)
        first = client.get("/messages")
        cursor = first.json()["next_cursor"]
        second = client.get("/messages", params={"cursor": cursor})
        assert_page_pair(site.page_requests[requests_before:], [first.json(), second.json()], expected_records)
        assert first.status_code == second.status_code == 200
        assert second.json()["next_cursor"] is None
        assert client.get("/messages", params={"cursor": "invented"}).status_code == 400
        site.replace_records("Changed backend")
        assert cursor not in site.cursor_offsets
        assert client.get("/messages", params={"cursor": cursor}).status_code == 400
        refreshed_first = client.get("/messages").json()
        assert refreshed_first["items"] == site.records[: site.page_size]
        assert refreshed_first["next_cursor"] != cursor
        for path in ("/openapi.json", "/swagger.json", "/api-docs", "/graphql"):
            assert client.get(path).status_code == 404
        site.sessions_active = False
        assert client.get("/messages").status_code == 401


@pytest.mark.parametrize("interface", ["python", "cli"])
def test_installed_pagination_reads_fresh_pages_using_returned_cursor(pagination_site, tmp_path, interface):
    """Each installed interface reads changed nested records in two authenticated calls after browser closure."""
    site = pagination_site
    generated = generate_from_dashboard(site, tmp_path)
    assert_pagination_capture(generated.project_directory)
    assert_pagination_inference(generated.project_directory)
    application = install_application(generated, tmp_path, consumer_filename="consume_pages.py")
    observed_cursor = site.page_requests[0]["body"]["next_cursor"]
    login_counts = site.counts.copy()
    site.replace_records(f"Fresh {interface} {uuid4()}")
    expected_records = copy.deepcopy(site.records)
    assert observed_cursor not in site.cursor_offsets
    requests_before = len(site.page_requests)

    actual_pages = consume_pages(application, interface)

    actual_requests = site.page_requests[requests_before:]
    save_consumer_proof(tmp_path / "pagination-proof.txt", interface, expected_records, actual_pages, actual_requests)
    assert_page_pair(actual_requests, actual_pages, expected_records)
    assert actual_pages[0]["next_cursor"] != observed_cursor
    assert site.cursor_offsets == {actual_pages[0]["next_cursor"]: site.page_size}
    assert site.counts == login_counts, "Installed pagination reopened browser sign-in or the dashboard."
    print((tmp_path / "pagination-proof.txt").read_text())


def generate_from_dashboard(site, tmp_path):
    """Confirm normal sign-in, then require the generator itself to activate Next before closing its browser."""
    from terminal_command import Command, eventually
    from test_login import assert_no_credentials, complete_login

    generated = GeneratedApplication(tmp_path / "message-client", tmp_path / "private-runtime-profile")
    arguments = ["login", "--url", site.url, "--output", str(generated.project_directory), "--profile", str(generated.profile_directory)]
    command = Command(site, args=arguments, env={"WEBSITE_CLIENT_BROWSER_PATH": BROWSER_PATH})
    expected_records = copy.deepcopy(site.records)
    next_clicks = []

    def record_next_click(message):
        """Observe the fixture handler's trusted-input signal without activating any page control."""
        if message.text.startswith("fixture-next-click:"):
            next_clicks.append(message.text.removeprefix("fixture-next-click:"))

    def command_finished():
        """Collect browser events while the generator finishes and closes its browser."""
        command.pump()
        if command.status is not None:
            return True
        command.connection.page.wait_for_timeout(20)
        return False

    try:
        eventually(command.ready)
        command.connect()
        page = command.connection.page
        page.on("console", record_next_click)
        with page.expect_response(site.url.rsplit("/", 1)[0] + "/messages") as first_response:
            complete_login(command, site)
        assert first_response.value.request.method == "GET"
        assert first_response.value.status == 200
        first_page = first_response.value.json()
        assert first_page["items"] == expected_records[: site.page_size]
        assert isinstance(first_page["next_cursor"], str) and first_page["next_cursor"]
        eventually(lambda: page.locator("#next-page").is_enabled())
        assert expected_records[0]["subject"] in page.locator("#messages").inner_text()
        assert len(site.page_requests) == 1, "The dashboard must wait for a Next action before fetching page two."
        assert next_clicks == [], "The driver must not activate Next during sign-in."

        # Only the generator may follow Next after this human sign-in confirmation.
        os.write(command.terminal, b"\n")
        eventually(command_finished)
        assert command.status == 0, command.output
        command.cleanup_verified()
        assert_no_credentials(command.output, site)
        assert site.counts == {"password": 1, "mfa": 1, "app": 1}
        browser_pages = [request["body"] for request in site.page_requests]
        assert_page_pair(site.page_requests, browser_pages, expected_records, stage="Browser discovery must follow Next")
        assert next_clicks == ["trusted"], "Discovery must activate the page's own Next handler through real browser input."
        for request in site.page_requests:
            assert request["fetch_mode"] == "cors"
            assert request["referer"] == site.url
        assert json.loads(command.output.splitlines()[-1])["clientGenerated"] is True
        return generated
    finally:
        (tmp_path / "generator-output.txt").write_text(command.output)
        (tmp_path / "browser-next-clicks.json").write_text(json.dumps(next_clicks) + "\n")
        command.stop()


def assert_page_pair(requests, actual_pages, expected_records, *, stage="Installed pagination"):
    """Compare complete ordered results with the pre-call backend snapshot and require exactly two authenticated reads."""
    assert len(requests) == 2, f"{stage}: expected exactly two authenticated GETs; observed {len(requests)}"
    assert len(actual_pages) == 2
    assert [len(page["items"]) for page in actual_pages] == [3, 3]
    actual_records = [item for page in actual_pages for item in page["items"]]
    assert actual_records == expected_records, f"{stage}: returned records differ from the ordered backend snapshot"
    first_cursor = actual_pages[0]["next_cursor"]
    assert isinstance(first_cursor, str) and first_cursor
    assert actual_pages[1]["next_cursor"] is None
    expected_paths = ["/messages", "/messages?" + urlencode({"cursor": first_cursor})]
    for request, expected_path, actual_page in zip(requests, expected_paths, actual_pages):
        assert request["method"] == "GET"
        assert request["path"] == expected_path
        assert request["authenticated"] is True
        assert request["status"] == 200
        assert request["body"] == actual_page


def save_consumer_proof(path, interface, expected_records, actual_pages, requests):
    """Save readable backend and consumer IDs with hashed cursors and no authentication material."""
    first_cursor = actual_pages[0]["next_cursor"]
    cursor_fingerprint = sha256(first_cursor.encode()).hexdigest()[:12]
    lines = [
        f"Interface: {interface}",
        "Expected ordered IDs (backend snapshot taken before calls): " + json.dumps([record["id"] for record in expected_records]),
        "Observed ordered IDs (installed consumer): " + json.dumps([record["id"] for page in actual_pages for record in page["items"]]),
        f"First response cursor SHA-256 prefix: {cursor_fingerprint}",
        f"Terminal next_cursor: {actual_pages[-1]['next_cursor']!r}",
    ]
    for number, request in enumerate(requests, start=1):
        target = urlsplit(request["path"])
        request_cursor = parse_qs(target.query).get("cursor", [None])[0]
        safe_path = target.path
        if request_cursor is not None:
            safe_path += "?cursor=sha256:" + sha256(request_cursor.encode()).hexdigest()[:12]
        lines.append(f"Request {number}: {request['method']} {safe_path}; authenticated={request['authenticated']}; status={request['status']}")
        lines.append("Response IDs: " + json.dumps([record["id"] for record in request["body"].get("items", [])]))
        if number == 2:
            lines.append(f"Request cursor equals first response cursor: {request_cursor == first_cursor}")
    path.write_text("\n".join(lines) + "\n")


def assert_pagination_capture(project: Path) -> None:
    """Check the sanitized HAR entries for the first page and the continuation request.

    Args:
        project: Generated project directory containing the capture.har file.
    """
    # Keep only requests to the collection and check their argument order.
    capture = json.loads((project / "capture.har").read_text())
    entries = [entry for entry in capture["log"]["entries"] if urlsplit(entry["request"]["url"]).path == "/messages"]
    assert len(entries) == 2, "Capture lost a browser pagination request/response pair."
    query_names_by_request = [{item["name"] for item in entry["request"]["queryString"]} for entry in entries]
    assert query_names_by_request == [set(), {"cursor"}], "Only the second captured request must have a cursor argument."

    # Verify both page bodies before inspecting the continuation values.
    page_bodies = []
    for entry in entries:
        assert entry["request"]["method"] == "GET", "Each captured page request must use GET."
        assert entry["response"]["status"] == HTTPStatus.OK, "Each page response must retain HTTP 200."
        assert entry["response"]["content"]["mimeType"] == "application/json", "Both page responses must identify their content as JSON."
        body = json.loads(entry["response"]["content"]["text"])
        assert isinstance(body, dict), "Each page response body must be a JSON object."
        page_bodies.append(body)
        items = body.get("items")
        has_page_items = isinstance(items, list) and bool(items)
        assert has_page_items, "Each response must retain a nonempty items list."
        first_item = items[0]
        sender = first_item.get("sender") if isinstance(first_item, dict) else None
        assert isinstance(sender, dict), "Each first page item must retain its sender object."
        sender_fields = set(sender)
        assert sender_fields == {"name", "address"}, "The first item must retain the nested sender fields."
    first_body, last_body = page_bodies
    assert isinstance(first_body["next_cursor"], str), "The first page must supply a string cursor."
    assert last_body["next_cursor"] is None, "The last page must have no continuation cursor."


def assert_pagination_inference(project):
    """Require one operation with an optional string cursor and nested page item schema."""
    document = json.loads((project / "openapi.json").read_text())
    path = document["paths"].get("/messages", {})
    assert "get" in path, "Inference lost GET /messages."
    operation = path["get"]
    parameters = [resolve_local_schema(document, parameter) for parameter in path.get("parameters", []) + operation.get("parameters", [])]
    cursor = next((parameter for parameter in parameters if parameter.get("in") == "query" and parameter.get("name") == "cursor"), None)
    assert cursor is not None, "Inference lost the observed cursor query argument."
    assert cursor.get("required", False) is False, "The first observed request omits cursor."
    assert resolve_local_schema(document, cursor["schema"])["type"] == "string"
    response = resolve_local_schema(document, operation["responses"]["200"])
    page = resolve_local_schema(document, response["content"]["application/json"]["schema"])
    items = resolve_local_schema(document, page["properties"]["items"])
    assert items["type"] == "array"
    item = resolve_local_schema(document, items["items"])
    assert {"id", "subject", "sender"} <= set(item["properties"])
    sender = resolve_local_schema(document, item["properties"]["sender"])
    assert {"name", "address"} <= set(sender["properties"])
    assert "next_cursor" in page["properties"]


def consume_pages(application, interface):
    """Use the returned cursor through installed Python models or two separate CLI invocations."""
    if interface == "python":
        return run_consumer(application, [str(application.python_executable), "-I", str(application.consumer_script)])
    first_page = run_consumer(application, [str(application.cli_executable), "get-messages"])
    assert isinstance(first_page["next_cursor"], str) and first_page["next_cursor"]
    second_page = run_consumer(application, [str(application.cli_executable), "get-messages", "--cursor", first_page["next_cursor"]])
    return [first_page, second_page]


def run_consumer(application, arguments):
    """Run an isolated installed caller with closed stdin and return its JSON output."""
    result = subprocess.run(
        arguments,
        cwd=application.working_directory,
        env=application.environment,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)
