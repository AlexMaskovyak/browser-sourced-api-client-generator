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


def test_next_cannot_create_workers_after_login(pagination_site, tmp_path):
    """A real Next click returns page two but its dedicated-worker and service-worker scripts never arrive."""
    from fixture_site import SITE_PAGES
    from pagination_site import PaginationRequestHandler

    class WorkerAttemptHandler(PaginationRequestHandler):
        """Serve a harmless worker attempt alongside the existing continuation read."""

        def do_GET(self):
            """Record actual worker requests and add the attempt to the website's Next handler."""
            if self.path in {"/late-worker.js", "/dedicated-worker.js"}:
                self.site.worker_requests.append(self.path)
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript")
                self.end_headers()
                self.wfile.write(b"/* Harmless worker fixture. */")
                return
            if self.path == "/assets/pagination.js":
                script = (SITE_PAGES / "pagination.js").read_text()
                script += """
nextButton.addEventListener("click", () => {
  try { new Worker("/dedicated-worker.js"); } catch {}
  try { navigator.serviceWorker.register("/late-worker.js").catch(() => {}); } catch {}
});
"""
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript")
                self.end_headers()
                self.wfile.write(script.encode())
                return
            super().do_GET()

    site = pagination_site
    site.worker_requests = []
    site.server.RequestHandlerClass = WorkerAttemptHandler

    generated = test_pagination.generate_from_dashboard(site, tmp_path)

    assert generated.project_directory.is_dir()
    assert len(site.page_requests) == 2
    assert site.worker_requests == []


def test_service_worker_dependent_sign_in_remains_available(pagination_site, tmp_path):
    """Sign-in can register its required worker; the generator then skips the automatic Next action."""
    import json
    import os

    from fixture_site import SITE_PAGES
    from pagination_site import PaginationRequestHandler
    from terminal_command import Command, eventually
    from test_login import complete_login

    from .support import BROWSER_PATH

    class WorkerLoginHandler(PaginationRequestHandler):
        """Enable the password form only after a real service-worker registration succeeds."""

        def do_GET(self):
            """Keep the existing forms but require a harmless worker before submitting password."""
            if self.path == "/login-worker.js":
                self.site.login_worker_requests += 1
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript")
                self.end_headers()
                self.wfile.write(b"self.addEventListener('install', () => self.skipWaiting());")
                return
            if self.path == "/login":
                html = (SITE_PAGES / "login.html").read_text().replace("<button>", "<button disabled>")
                html += """<script>
navigator.serviceWorker.register("/login-worker.js", {scope: "/login"}).then(registration => {
  if (registration && registration.scope) document.querySelector("button").disabled = false;
});
</script>"""
                self.send_html(html)
                return
            super().do_GET()

    site = pagination_site
    site.login_worker_requests = 0
    site.server.RequestHandlerClass = WorkerLoginHandler
    project = tmp_path / "worker-login-client"
    arguments = ["login", "--url", site.url, "--output", str(project), "--profile", str(tmp_path / "profile")]
    command = Command(site, args=arguments, env={"WEBSITE_CLIENT_BROWSER_PATH": BROWSER_PATH})
    try:
        eventually(command.ready)
        command.connect()
        page = command.connection.page
        eventually(lambda: page.locator("button").is_enabled())
        with page.expect_response(site.url.rsplit("/", 1)[0] + "/messages"):
            complete_login(command, site)
        eventually(lambda: page.locator("#next-page").is_enabled())

        os.write(command.terminal, b"\n")
        assert command.wait() == 0, command.output
        command.cleanup_verified()

        assert site.login_worker_requests == 1
        assert site.counts == {"password": 1, "mfa": 1, "app": 1}
        assert len(site.page_requests) == 1
        assert "/messages" in json.loads((project / "openapi.json").read_text())["paths"]
    finally:
        command.stop()
