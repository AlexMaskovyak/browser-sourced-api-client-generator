"""Drive real browser login and independent installed consumers without API hints."""

from __future__ import annotations

import gzip
import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

if TYPE_CHECKING:
    from docker.message_site import MessageSite
    from docker.terminal_command import Command

BROWSER_PATH = "/work/docker/test-chromium.sh"
BROWSER = ["--browser", "chromium", "--browser-path", BROWSER_PATH]


def observe_natural_message(command: Command, site: MessageSite) -> dict[str, object]:
    """Observe the page's own fetch and rendering without injecting a request.

    Args:
        command: Terminal command that owns the browser used for sign-in.
        site: Message backend that supplies the expected record, URL, and wire encoding.
    """
    from terminal_command import eventually
    from test_login import complete_login

    page = command.connection.page
    origin = site.url.rsplit("/", 1)[0]
    expected_message = dict(site.messages["m1"])
    message_path = f"{site.message_path}?{site.query_parameter}=m1"
    message_url = origin + message_path

    with page.expect_response(site.url) as dashboard_response, page.expect_response(message_url) as message_response:
        complete_login(command, site)

    assert dashboard_response.value.headers["content-type"] == "text/html"
    assert expected_message["subject"] not in dashboard_response.value.text()
    response = message_response.value
    assert response.request.method == "GET"
    assert response.status == 200
    assert response.headers["content-type"] == "application/json"
    expected_encoding = "gzip" if site.gzip_json else "identity"
    assert response.headers.get("content-encoding", "identity") == expected_encoding
    assert response.json() == expected_message
    eventually(lambda: page.locator("#subject").inner_text() == expected_message["subject"])
    if site.parent_domain_cookie:
        session_cookies = [cookie for cookie in page.context.cookies(site.url) if cookie["name"] == "session"]
        assert len(session_cookies) == 1
        assert session_cookies[0]["domain"] == ".fixture.test"
        assert session_cookies[0]["value"] == site.secrets["cookie"]
        assert session_cookies[0]["secure"] is True
    return {
        "method": "GET",
        "path": message_path,
        "authenticated": True,
        "status": 200,
        "body": expected_message,
    }


def run_browser_sign_in(site, arguments, *, executable=None, environment=None):
    """Return the command report after verifying one sign-in and one dashboard fetch."""
    from terminal_command import Command, eventually
    from test_login import assert_no_credentials

    counts_before = site.counts.copy()
    requests_before = len(site.message_requests)
    command = Command(site, args=arguments, executable=executable, env=environment)
    try:
        try:
            eventually(command.ready)
        except AssertionError as error:
            raise AssertionError("Browser login did not become ready: " + command.output) from error
        command.connect()
        expected_natural_request = observe_natural_message(command, site)
        os.write(command.terminal, b"\n")
        assert command.wait() == 0, command.output
        # This checks the original browser listener is gone before any consumer runs.
        command.cleanup_verified()
        assert_no_credentials(command.output, site)
        assert site.counts == {step: count + 1 for step, count in counts_before.items()}
        new_requests = site.message_requests[requests_before:]
        for request in new_requests:
            assert_message_wire_response(site, request)
        natural_requests = [{key: request[key] for key in expected_natural_request} for request in new_requests]
        assert natural_requests == [expected_natural_request], "Generation or login replayed the dashboard request."
        return json.loads(command.output.splitlines()[-1])
    finally:
        command.stop()


@dataclass
class GeneratedApplication:
    project_directory: Path
    profile_directory: Path


def resolve_local_schema(document, schema):
    """Allow normal OpenAPI local references without assuming generator internals."""
    while "$ref" in schema:
        reference = schema["$ref"]
        assert reference.startswith("#/"), reference
        schema = document
        for part in reference[2:].split("/"):
            schema = schema[part.replace("~1", "/").replace("~0", "~")]
    return schema


@dataclass
class InstalledApplication:
    python_executable: Path
    cli_executable: Path
    consumer_script: Path
    working_directory: Path
    environment: dict


def install_application(generated_application: GeneratedApplication, tmp_path: Path, *, consumer_filename: str = "consume_message.py") -> InstalledApplication:
    """Install the wheel in isolation and prepare a consumer with only its saved profile.

    Args:
        generated_application: Generated project and the private profile to give its consumer.
        tmp_path: Temporary directory for installation and the separate consumer workspace.
        consumer_filename: Fixture script to copy into the consumer workspace.
    """
    from test_login import install_generated_wheel

    environment_directory = tmp_path / "installed-application"
    install_generated_wheel(generated_application.project_directory, environment_directory)
    clean_directory = tmp_path / "independent-consumer"
    clean_directory.mkdir()
    consumer = clean_directory / "consume_message.py"
    shutil.copyfile(Path(__file__).with_name(consumer_filename), consumer)
    environment = {key: value for key, value in os.environ.items() if key not in {"PYTHONPATH", "PYTHONHOME"} and not key.startswith("WEBSITE_CLIENT_")}
    environment.update(
        {
            "PATH": str(environment_directory / "bin") + ":/usr/bin:/bin",
            "WEBSITE_CLIENT_PROFILE": str(generated_application.profile_directory),
            # API execution must not start another browser or prompt for credentials.
            "WEBSITE_CLIENT_BROWSER_PATH": str(tmp_path / "no-browser-executable"),
            "NODE_EXTRA_CA_CERTS": str(tmp_path / "ca.crt"),
            "SSL_CERT_FILE": str(tmp_path / "ca.crt"),
        }
    )
    return InstalledApplication(
        environment_directory / "bin/python",
        environment_directory / "bin/login-client",
        consumer,
        clean_directory,
        environment,
    )


def run_installed_consumer(application, interface, message_id, *, query_parameter="message_id"):
    """Invoke Python or the CLI without terminal input and return its exit status and output."""
    if interface == "python":
        arguments = [str(application.python_executable), "-I", str(application.consumer_script), message_id]
    else:
        flag = "--" + query_parameter.replace("_", "-")
        arguments = [str(application.cli_executable), "get-message", flag, message_id]
    return subprocess.run(
        arguments,
        cwd=application.working_directory,
        env=application.environment,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )


def assert_message_wire_response(site, request):
    """Verify logged bytes really contain the JSON response in the selected wire encoding."""
    wire_body = request["wire_body"]
    expected_encoding = "gzip" if site.gzip_json else "identity"
    assert request["content_encoding"] == expected_encoding
    if site.gzip_json:
        assert wire_body.startswith(b"\x1f\x8b"), "The gzip scenario sent uncompressed JSON."
        decoded_body = gzip.decompress(wire_body)
    else:
        decoded_body = wire_body
    assert json.loads(decoded_body) == request["body"]


def assert_single_message_request(
    site: MessageSite,
    requests_before: int,
    message_id: str,
    status: int,
    authenticated: bool,
    *,
    query_parameter: str = "message_id",
) -> dict[str, str]:
    """Return the backend response body after checking the sole request made by this call.

    Args:
        site: Message backend whose request log records the installed call.
        requests_before: Number of entries in the log before the installed call.
        message_id: Message ID expected in the backend request.
        status: Expected HTTP status code.
        authenticated: Whether the backend should recognize the request as authenticated.
        query_parameter: Name of the message lookup parameter in this fixture scenario.
    """
    new_requests = site.message_requests[requests_before:]
    assert len(new_requests) == 1, "Installed call must make exactly one backend request."
    actual_request = new_requests[0]
    assert actual_request["method"] == "GET"
    expected_path = f"{site.message_path}?{query_parameter}={message_id}"
    assert actual_request["path"] == expected_path
    assert actual_request["status"] == status, (
        f'{actual_request["method"]} {actual_request["path"]}: '
        f'expected HTTP {status}, received HTTP {actual_request["status"]}; '
        f'authenticated={actual_request["authenticated"]}'
    )
    assert actual_request["authenticated"] is authenticated
    assert_message_wire_response(site, actual_request)
    return actual_request["body"]


def assert_installed_read_returns_fresh_subject(
    application,
    site,
    interface,
    *,
    query_parameter="message_id",
):
    """Change the backend, call one installed interface and verify its output and sole authenticated request."""
    login_counts = site.counts.copy()
    expected_subject = f"Fresh {interface} subject {uuid4()}"
    site.messages["m2"]["subject"] = expected_subject
    requests_before = len(site.message_requests)

    result = run_installed_consumer(
        application,
        interface,
        "m2",
        query_parameter=query_parameter,
    )

    backend_body = assert_single_message_request(
        site,
        requests_before,
        "m2",
        200,
        True,
        query_parameter=query_parameter,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    actual_subject = result.stdout.strip() if interface == "python" else json.loads(result.stdout)["subject"]
    assert actual_subject == expected_subject
    assert backend_body == site.messages["m2"]
    assert backend_body["subject"] == expected_subject
    assert site.counts == login_counts, "Installed read repeated browser login or dashboard navigation."
