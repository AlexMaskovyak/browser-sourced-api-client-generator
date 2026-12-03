"""Check URL-free installed REST reads generated from a real browser discovery."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from .support import BROWSER, GeneratedApplication, assert_installed_read_returns_fresh_subject, install_application, run_browser_sign_in

if TYPE_CHECKING:
    from docker.message_site import MessageSite


@pytest.mark.parametrize("interface", ["cli", "python"])
def test_manifest_rest_client_signs_in_and_reads_current_data(
    site: MessageSite, tmp_path: Path, interface: str, forbid_playwright_start: Callable[[], dict[str, str]]
) -> None:
    """After Chrome closes, each interface reads the prefixed API with the initial and renewed cookies.

    Args:
        site: Disposable message app and its authoritative request log.
        tmp_path: Workspace for the capture, generated project, installed wheel, and saved profile.
        interface: Installed Python or CLI entry point used for the read.
        forbid_playwright_start: Guard activated after installed login finishes.
    """
    captured = tmp_path / "capture"
    manifest = tmp_path / "normalized.json"
    project = tmp_path / "login-client"
    profile = tmp_path / "private-runtime-profile"

    api_base = publish_prefixed_api(site)
    capture_dashboard(site, captured)
    run_generator("normalize", "--input", str(captured), "--output", str(manifest))
    services = json.loads(manifest.read_text())["services"]
    service = next(item for item in services if item["endpoint"] == api_base)
    run_generator(
        "generate",
        "--manifest",
        str(manifest),
        "--service",
        service["id"],
        "--name",
        "login-client",
        "--output",
        str(project),
    )
    application = install_application(GeneratedApplication(project, profile), tmp_path)
    assert not profile.exists(), "Discovery and offline generation must leave the installed profile unset."
    assert site.sign_in_page_visits == 1, "Discovery must visit the recorded sign-in page once."
    site.secrets["cookie"] = uuid4().hex

    report = run_browser_sign_in(
        site,
        ["login", *BROWSER],
        executable=str(application.cli_executable),
        environment={"WEBSITE_CLIENT_PROFILE": str(profile)},
    )

    assert site.sign_in_page_visits == 2, "Installed login must open the recorded starting page."
    assert report["authentication"] == "user-confirmed", "Installed login must report the user-confirmed sign-in."
    assert report["sessionClosed"] is True, "Installed login must close Chrome before any API read."
    guard_environment = forbid_playwright_start()
    application.environment.update(guard_environment)

    site.rotate_api_session = True
    initial_session = site.secrets["cookie"]
    assert_installed_read_returns_fresh_subject(application, site, interface)
    assert site.message_requests[-1]["has_fetch_metadata_header"] is False, "The installed read must omit Chrome's Sec-Fetch-Mode header."
    assert site.secrets["cookie"] != initial_session, "The server must invalidate the original cookie"

    assert_installed_read_returns_fresh_subject(application, site, interface)
    assert site.message_requests[-1]["has_fetch_metadata_header"] is False, "The installed read must omit Chrome's Sec-Fetch-Mode header."
    assert site.out_of_scope_cookie_seen is False, "A cookie scoped to /other must stay off requests to the recorded message API."


def publish_prefixed_api(site: MessageSite) -> str:
    """Serve a published API definition with a base path distinct from the sign-in page.

    Args:
        site: Running message fixture whose HTTPS handler will serve the prefixed API.
    """
    from message_site import MessageRequestHandler

    api_base = site.url.rsplit("/", 1)[0] + "/api/v1"
    site.message_path = "/api/v1/message"
    site.sign_in_page_visits = 0
    site.rotate_api_session = False
    site.out_of_scope_cookie_seen = False

    class PublishedAPIHandler(MessageRequestHandler):
        """Extend the fixture to publish the OpenAPI definition over HTTPS."""

        def do_GET(self) -> None:
            """Serve the definition to signed-in users and preserve other fixture routes."""
            if self.path == "/app" and not self.authenticated:
                self.site.sign_in_page_visits += 1
            if self.path == "/openapi.json" and self.authenticated:
                return self.send_json(message_definition(api_base))
            if urlsplit(self.path).path == self.site.message_path and "off_path=" in self.headers.get("Cookie", ""):
                self.site.out_of_scope_cookie_seen = True
            return super().do_GET()

        def end_headers(self) -> None:
            """Rotate the valid session on the first selected API response."""
            if self.site.rotate_api_session and urlsplit(self.path).path == self.site.message_path and self.authenticated:
                self.site.rotate_api_session = False
                self.site.secrets["cookie"] = uuid4().hex
                new_cookie = f"session={self.site.secrets['cookie']}; Path=/; Secure; HttpOnly"
                self.send_header("Set-Cookie", new_cookie)
                self.send_header("Set-Cookie", "off_path=synthetic; Path=/other; Secure")
            super().end_headers()

    site.server.RequestHandlerClass = PublishedAPIHandler
    return api_base


def message_definition(api_base: str) -> dict[str, object]:
    """Describe the message GET with its published method and query argument names.

    Args:
        api_base: Published API base URL, including the path prefix.
    """
    message_schema = {
        "type": "object",
        "required": ["id", "subject"],
        "properties": {"id": {"type": "string"}, "subject": {"type": "string"}},
    }
    response_content = {"application/json": {"schema": message_schema}}
    message_id_parameter = {"name": "message_id", "in": "query", "required": True, "schema": {"type": "string"}}
    return {
        "openapi": "3.1.0",
        "info": {"title": "Message API", "version": "1.0.0"},
        "servers": [{"url": api_base}],
        "paths": {
            "/message": {
                "get": {
                    "operationId": "get_message",
                    "parameters": [message_id_parameter],
                    "responses": {"200": {"description": "Current message", "content": response_content}},
                },
            },
        },
    }


def capture_dashboard(site: MessageSite, destination: Path) -> None:
    """Record the browser's own message fetch and the site's published definition.

    Args:
        site: Message app that supplies the dashboard and the expected record.
        destination: Directory for the discovery files recorded by the generator.
    """
    from terminal_command import Command, eventually
    from test_login import assert_no_credentials, complete_login

    discovery_command = Command(site, discover_output=destination)
    try:
        eventually(discovery_command.ready)
        discovery_command.connect()
        complete_login(discovery_command, site)
        os.write(discovery_command.terminal, b"\n")

        def capture_ready() -> bool:
            """Report when the capture command is ready to record browser actions."""
            discovery_command.pump()
            return "Capture started." in discovery_command.output

        eventually(capture_ready)
        page = discovery_command.connection.page
        message_request_prefix = site.message_path + "?"

        with page.expect_response(lambda response: message_request_prefix in response.url) as message_exchange:
            page.reload()

        dashboard_message = message_exchange.value.json()
        assert dashboard_message == site.messages["m1"], "The dashboard must fetch the fixture's first message during discovery."

        definition_url = site.url.rsplit("/", 1)[0] + "/openapi.json"
        definition_response = page.goto(definition_url)
        assert definition_response is not None and definition_response.ok, "Discovery must see the site's published OpenAPI document."
        page.wait_for_load_state("networkidle")
        os.write(discovery_command.terminal, b"\n")
        exit_status = discovery_command.wait()
        assert exit_status == 0, f"Discovery must finish successfully after confirmation. Output: {discovery_command.output}"
        discovery_command.cleanup_verified()
        assert_no_credentials(discovery_command.output, site)
        discovery_report_path = destination / "discovery.json"
        discovery_report = json.loads(discovery_report_path.read_text())

        assert discovery_report["source"] == "browser", "The discovery report must identify the browser as the capture source."
        assert discovery_report["website"] == site.url, "The discovery report must retain the recorded sign-in URL."
    finally:
        discovery_command.stop()


def run_generator(*arguments: str) -> None:
    """Require each offline generator command to finish without an error.

    Args:
        *arguments: Generator subcommand and its flags, passed as separate strings.
    """
    result = subprocess.run(
        ["website-client", *arguments],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, f"The offline generator command {arguments[0]!r} failed: {result.stderr or result.stdout}"
