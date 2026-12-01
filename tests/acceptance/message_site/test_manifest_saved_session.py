"""Check URL-free installed REST reads generated from a real browser discovery."""

import json
import os
import subprocess
from uuid import uuid4

from .support import BROWSER, GeneratedApplication, assert_installed_read_returns_fresh_subject, install_application, run_browser_sign_in


def test_manifest_rest_client_signs_in_and_reads_current_data(site, tmp_path):
    """A manifest-built wheel signs in at the recorded page and reads its prefixed API once per interface."""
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
    assert not profile.exists()
    assert site.sign_in_page_visits == 1
    site.secrets["cookie"] = uuid4().hex

    report = run_browser_sign_in(
        site,
        ["login", *BROWSER],
        executable=str(application.cli_executable),
        environment={"WEBSITE_CLIENT_PROFILE": str(profile)},
    )

    assert site.sign_in_page_visits == 2, "Installed login must open the recorded starting page."
    assert report["authentication"] == "user-confirmed"
    assert report["sessionClosed"] is True
    for interface in ("cli", "python"):
        assert_installed_read_returns_fresh_subject(application, site, interface)
        assert site.message_requests[-1]["browser_fetch"] is False


def publish_prefixed_api(site):
    """Serve a published API definition with a base path distinct from the sign-in page."""
    from message_site import MessageRequestHandler

    api_base = site.url.rsplit("/", 1)[0] + "/api/v1"
    site.message_path = "/api/v1/message"
    site.sign_in_page_visits = 0

    class PublishedAPIHandler(MessageRequestHandler):
        """Extend the fixture to publish the OpenAPI definition over HTTPS."""

        def do_GET(self):
            """Serve the definition to signed-in users and preserve other fixture routes."""
            if self.path == "/app" and not self.authenticated:
                self.site.sign_in_page_visits += 1
            if self.path == "/openapi.json" and self.authenticated:
                return self.send_json(message_definition(api_base))
            return super().do_GET()

    site.server.RequestHandlerClass = PublishedAPIHandler
    return api_base


def message_definition(api_base):
    """Describe the message GET with its published method and query argument names."""
    message = {
        "type": "object",
        "required": ["id", "subject"],
        "properties": {"id": {"type": "string"}, "subject": {"type": "string"}},
    }
    return {
        "openapi": "3.1.0",
        "info": {"title": "Message API", "version": "1.0.0"},
        "servers": [{"url": api_base}],
        "paths": {
            "/message": {
                "get": {
                    "operationId": "get_message",
                    "parameters": [{"name": "message_id", "in": "query", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "Current message", "content": {"application/json": {"schema": message}}}},
                },
            },
        },
    }


def capture_dashboard(site, destination):
    """Record the browser's own message fetch and the site's published definition."""
    from terminal_command import Command, eventually
    from test_login import assert_no_credentials, complete_login

    command = Command(site, discover_output=destination)
    try:
        eventually(command.ready)
        command.connect()
        complete_login(command, site)
        os.write(command.terminal, b"\n")

        def capture_ready():
            """Wait until subsequent browser actions will be recorded."""
            command.pump()
            return "Capture started." in command.output

        eventually(capture_ready)
        page = command.connection.page
        with page.expect_response(lambda response: site.message_path + "?" in response.url) as exchange:
            page.reload()
        assert exchange.value.json() == site.messages["m1"]
        definition = page.goto(site.url.rsplit("/", 1)[0] + "/openapi.json")
        assert definition.ok
        page.wait_for_load_state("networkidle")
        os.write(command.terminal, b"\n")
        assert command.wait() == 0, command.output
        command.cleanup_verified()
        assert_no_credentials(command.output, site)
        discovery = json.loads((destination / "discovery.json").read_text())
        assert discovery["source"] == "browser"
        assert discovery["website"] == site.url
    finally:
        command.stop()


def run_generator(*arguments):
    """Require each offline generator command to finish without an error."""
    result = subprocess.run(
        ["website-client", *arguments],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
