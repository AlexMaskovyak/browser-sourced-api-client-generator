"""Exercise generated login and page reads against the protected HTTPS fixture."""

import json
from pathlib import Path
import ssl
import os
import sys

import httpx
import pytest


pytestmark = pytest.mark.skipif(
    not Path("/work/docker/test-chromium.sh").is_file(),
    reason="Requires the repository's installed-wheel Chromium test container",
)

BROWSER = ["--browser", "chromium", "--browser-path", "/work/docker/test-chromium.sh"]


@pytest.fixture
def site(tmp_path, monkeypatch):
    """Serve the login fixture with a fresh home directory for browser state."""
    monkeypatch.syspath_prepend("/work/docker")
    from fixture_site import Site
    from test_login import assert_container_environment

    assert_container_environment()
    monkeypatch.setenv("HOME", str(tmp_path))
    fixture = Site(tmp_path)
    try:
        yield fixture
    finally:
        fixture.close()


def test_generated_client_opens_its_own_login_browser(tmp_path, site):
    """An interrupted generation leaves a client that can complete its own fresh browser sign-in."""
    unfinished_project = tmp_path / "unfinished-client"
    project_directory = tmp_path / "confirmed-client"
    unfinished_login_arguments = ["login", "--url", site.url, "--output", str(unfinished_project), *BROWSER]
    sign_in(site, unfinished_login_arguments, finish=False)
    assert (unfinished_project / "README.md").is_file()
    assert site.counts == {"password": 0, "mfa": 0, "app": 0}

    confirmed_login_arguments = ["login", "--url", site.url, "--output", str(project_directory), *BROWSER]
    confirmed_generation_output = sign_in(site, confirmed_login_arguments)

    assert '"clientGenerated": true' in confirmed_generation_output
    assert site.counts == {"password": 1, "mfa": 1, "app": 1}
    assert (project_directory / "README.md").is_file()

    client_login_arguments = [str(unfinished_project / "client.py"), "login", *BROWSER]
    console = sign_in(site, client_login_arguments, executable=sys.executable)
    assert '"authentication": "user-confirmed"' in console
    assert site.counts == {"password": 2, "mfa": 2, "app": 2}


def login_and_read_paths(site, project_directory):
    """Check the reported link against the generated OpenAPI paths and return those paths."""
    console = sign_in(site, ["login", "--url", site.url, "--output", str(project_directory), *BROWSER])
    result = json.loads(console.splitlines()[-1])
    paths = json.loads((project_directory / "openapi.json").read_text())["paths"]
    assert result["linkedPath"] == next(iter(paths), None)
    return paths


def test_installed_client_reads_the_discovered_protected_page(tmp_path, site):
    """The installed login command confirms sign-in, then the page command reads fresh protected HTML."""
    from test_login import install_generated_wheel

    site.dashboard_hrefs = ["team/guide"]
    origin = site.url.rsplit("/", 1)[0]
    tls_context = ssl.create_default_context(cafile=str(tmp_path / "ca.crt"))
    unauthenticated_response = httpx.get(origin + "/team/guide", verify=tls_context)
    assert unauthenticated_response.status_code == 401

    project = tmp_path / "one-link"
    paths = login_and_read_paths(site, project)
    assert list(paths) == ["/team/guide"]
    assert list(paths["/team/guide"]) == ["get"]
    assert site.guide_reads == 0

    installed = tmp_path / "installed"
    install_generated_wheel(project, installed)
    assert_installed_login(site, installed)

    # Change the page after generation. Only a fresh authenticated GET can return it.
    site.guide_html = "<main>Updated team guide</main>"
    response_path = tmp_path / "page.json"
    sign_in(
        site,
        ["read_linked_page", "--url", origin, "--login", *BROWSER, "--output", str(response_path)],
        executable=str(installed / "bin/login-client"),
    )
    assert json.loads(response_path.read_text()) == site.guide_html
    assert site.guide_reads == 1
    assert site.counts == {"password": 3, "mfa": 3, "app": 3}


def test_dashboard_without_links_generates_a_working_login_client(tmp_path, site):
    """A zero-operation package supports fresh sign-in and cleanup through its launcher and installed command."""
    from test_login import install_generated_wheel

    project = tmp_path / "no-links"
    paths = login_and_read_paths(site, project)

    assert paths == {}
    report = json.loads((project / "generation.json").read_text())
    assert report["operations"] == []
    assert (project / "README.md").is_file()

    installed = tmp_path / "installed-zero-operation-client"
    install_generated_wheel(project, installed)

    console = sign_in(
        site,
        ["-I", str(project / "client.py"), "login", *BROWSER],
        executable=str(installed / "bin/python"),
    )

    sign_in_result = json.loads(console.splitlines()[-1])
    assert sign_in_result["authentication"] == "user-confirmed"
    assert sign_in_result["sessionClosed"] is True
    assert site.counts == {"password": 2, "mfa": 2, "app": 2}
    assert site.guide_reads == 0

    assert_installed_login(site, installed)


def assert_installed_login(site, installed):
    """Require the wheel's login command to complete both forms and close its own browser."""
    executable = installed / "bin/login-client"
    assert executable.is_file(), "The installed wheel must provide the login-client command"
    expected_counts = {stage: count + 1 for stage, count in site.counts.items()}
    reads_before_login = site.guide_reads

    console = sign_in(site, ["login", *BROWSER], executable=str(executable))

    sign_in_result = json.loads(console.splitlines()[-1])
    assert sign_in_result["authentication"] == "user-confirmed"
    assert sign_in_result["sessionClosed"] is True
    assert site.counts == expected_counts
    assert site.guide_reads == reads_before_login


def test_only_record_link_generates_login_client_without_endpoints(tmp_path, site):
    """A record-specific dashboard link produces a login client with zero endpoints."""
    site.dashboard_hrefs = ["/records/507f1f77bcf86cd799439011"]
    project = tmp_path / "record-only"

    paths = login_and_read_paths(site, project)

    assert paths == {}
    report = json.loads((project / "generation.json").read_text())
    assert report["operations"] == []
    assert "zero endpoints" in (project / "README.md").read_text()


def test_record_link_before_help_generates_only_help_endpoint(tmp_path, site):
    """Discovery skips a record-specific link and exposes the following help link as a GET."""
    site.dashboard_hrefs = ["/records/507f1f77bcf86cd799439011", "/help"]
    project = tmp_path / "record-then-help"

    paths = login_and_read_paths(site, project)

    assert list(paths) == ["/help"]
    assert list(paths["/help"]) == ["get"]


def sign_in(site, args, *, executable=None, finish=True):
    """Confirm the browser at the chosen login stage and return the terminal output after cleanup."""
    from terminal_command import Command, eventually
    from test_login import complete_login

    command = Command(site, args=args, executable=executable)
    try:
        eventually(command.ready)
        command.connect()
        eventually(lambda: command.node('input[name="username"]'))
        if finish:
            complete_login(command, site)
        os.write(command.terminal, b"\n")
        assert command.wait() == (0 if finish else 1), command.output
        command.cleanup_verified()
        return command.output
    except AssertionError as error:
        raise AssertionError(f"{error}\nCommand output:\n{command.output}") from error
    finally:
        command.stop()
