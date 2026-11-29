"""A real Next handler cannot send incidental writes through guarded discovery."""

from . import test_pagination

pagination_site = test_pagination.pagination_site


def test_next_handler_continues_collection_but_never_sends_incidental_post(pagination_site, tmp_path):
    """Chromium follows the valid cursor while the same handler's POST never reaches the server."""
    from fixture_site import SITE_PAGES
    from pagination_site import PaginationRequestHandler

    class IncidentalWriteHandler(PaginationRequestHandler):
        """Add an incidental write to the ordinary website-owned Next handler."""

        def do_GET(self):
            """Serve the original script with an additional synthetic Next listener."""
            if self.path != "/assets/pagination.js":
                super().do_GET()
                return
            script = (SITE_PAGES / "pagination.js").read_text()
            script += '\nnextButton.addEventListener("click", () => fetch("/incidental-write", {method: "POST"}).catch(() => {}));\n'
            self.send_response(200)
            self.send_header("Content-Type", "text/javascript")
            self.end_headers()
            self.wfile.write(script.encode())

        def do_POST(self):
            """Count actual attempted writes separately from the permitted sign-in forms."""
            if self.path == "/incidental-write":
                self.site.incidental_writes.append(self.path)
                self.send_json({"received": True})
                return
            super().do_POST()

    site = pagination_site
    site.incidental_writes = []
    site.server.RequestHandlerClass = IncidentalWriteHandler

    generated = test_pagination.generate_from_dashboard(site, tmp_path)

    assert generated.project_directory.is_dir()
    assert len(site.page_requests) == 2
    assert site.incidental_writes == []


def test_collection_redirect_destination_never_receives_a_request(pagination_site, tmp_path):
    """Chromium can receive a continuation redirect but cannot send its destination request."""
    import json
    import os

    from pagination_site import PaginationRequestHandler
    from terminal_command import Command, eventually
    from test_login import complete_login

    from .support import BROWSER_PATH

    class RedirectHandler(PaginationRequestHandler):
        """Return a redirect for the valid continuation and record any destination send."""

        def do_GET(self):
            """Keep normal page one but redirect a continuation to an unrelated path."""
            if self.path.startswith("/messages?"):
                self.site.continuation_redirects += 1
                self.redirect("/unrelated-destination")
                return
            if self.path == "/unrelated-destination":
                self.site.destination_requests.append(self.path)
            super().do_GET()

    site = pagination_site
    site.continuation_redirects = 0
    site.destination_requests = []
    site.server.RequestHandlerClass = RedirectHandler
    project = tmp_path / "redirect-client"
    arguments = ["login", "--url", site.url, "--output", str(project), "--profile", str(tmp_path / "profile")]
    command = Command(site, args=arguments, env={"WEBSITE_CLIENT_BROWSER_PATH": BROWSER_PATH})
    try:
        eventually(command.ready)
        command.connect()
        page = command.connection.page
        with page.expect_response(site.url.rsplit("/", 1)[0] + "/messages"):
            complete_login(command, site)
        eventually(lambda: page.locator("#next-page").is_enabled())

        os.write(command.terminal, b"\n")
        assert command.wait() == 0, command.output
        command.cleanup_verified()

        assert site.continuation_redirects == 1
        assert site.destination_requests == []
        assert len(site.page_requests) == 1
        assert "/messages" in json.loads((project / "openapi.json").read_text())["paths"]
    finally:
        command.stop()
