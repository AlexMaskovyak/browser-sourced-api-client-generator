"""The login client's files are deterministic and contain only the website origin."""

import json
import subprocess
import sys

import pytest

from website_client.cli import main
from website_client.browser import BrowserError
from website_client.login_generation import generate_login_client
from website_client.page_link import PageLink


def test_repeat_generation_is_identical_and_excludes_login_query(tmp_path):
    """Repeated login generation emits identical files that retain the origin and omit the private query."""
    first_directory = tmp_path / "first"
    second_directory = tmp_path / "second"
    for project_directory in (first_directory, second_directory):
        generate_login_client(
            "https://app.example.test/sign-in?token=PRIVATE_TEST_VALUE", project_directory
        )

    first_files = project_files(first_directory)
    assert first_files == project_files(second_directory)
    assert b"https://app.example.test" in first_files["login_client/_login.py"]
    assert all(b"PRIVATE_TEST_VALUE" not in data for data in first_files.values())


def project_files(root):
    """Index generated file bytes by relative path so runs in separate directories can be compared."""
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*") if path.is_file()
    }


@pytest.mark.parametrize(
    ("website", "shell_website"),
    [
        ("https://portal.example.test:8443", "https://portal.example.test:8443"),
        ("https://[::1]:8443", "'https://[::1]:8443'"),
    ],
)
def test_linked_page_readme_has_one_concrete_request_and_isolated_install(
    tmp_path, website, shell_website
):
    """Linked-page instructions contain one runnable request and isolated installation without private login data."""
    output = tmp_path / "linked-client"
    generate_login_client(
        website + "/private-sign-in?token=PRIVATE_TEST_VALUE",
        output,
        link=PageLink("/team/guide"),
    )

    readme = (output / "README.md").read_text()
    [operation] = json.loads((output / "generation.json").read_text())["operations"]
    assert "`GET /team/guide`" in readme
    expected_command = (
        f'.venv/bin/login-client {operation} '
        f'--url {shell_website} --login '
        '--login-url "$login_url" --output page.json'
    )
    assert expected_command in readme
    assert readme.count(f"{operation} --url") == 1
    assert website + "/team/guide" not in readme
    assert 'read -r login_url' in readme
    assert (
        'python3 -m venv .venv && .venv/bin/python -m pip install -r requirements.txt'
        in readme
    )
    assert "Python 3.11 or newer" in readme
    assert "JSON string" in readme
    assert "raw HTML" in readme
    assert "HTML source can differ from browser-rendered content" in readme
    assert "poetry run" not in readme
    assert "OPERATION" not in readme
    assert "from login_client" not in readme
    assert all(
        b"PRIVATE_TEST_VALUE" not in data and b"private-sign-in" not in data
        for data in project_files(output).values()
    )
    definition = json.loads((output / "openapi.json").read_text())
    assert definition["paths"]["/team/guide"]["get"]["operationId"] == "read_linked_page"


def test_login_generates_an_openapi_package_with_no_endpoints(tmp_path):
    """Login-only generation emits an importable upstream client with an empty endpoint inventory."""
    output = tmp_path / "client"
    generate_login_client("https://example.test", output)

    definition = json.loads((output / "openapi.json").read_text())
    report = json.loads((output / "generation.json").read_text())
    assert definition["paths"] == {}
    assert report["generator"] == "openapi-python-client"
    assert report["operations"] == []
    assert "zero endpoints" in (output / "README.md").read_text()

    # Import the upstream SDK from its published directory in a new interpreter.
    subprocess.run(
        [sys.executable, "-c", "from login_client import Client; Client(base_url='https://example.test')"],
        cwd=output,
        check=True,
    )


@pytest.mark.parametrize(
    ("error", "expected_exit"),
    [(KeyboardInterrupt(), 130), (BrowserError("Browser unavailable"), 1)],
    ids=["cancelled", "browser-unavailable"],
)
def test_interrupted_login_leaves_runnable_client(
    tmp_path, monkeypatch, error, expected_exit
):
    """Browser cancellation or startup failure returns its expected status and leaves a runnable client."""
    output = tmp_path / "retry-client"
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)

    def fail_to_open(*args):
        """Interrupt browser startup after checking the client README already exists."""
        assert (output / "README.md").is_file()
        raise error

    monkeypatch.setattr("website_client.cli.BrowserSession", fail_to_open)
    actual_exit = main(["login", "--url", "https://app.example.test", "--output", str(output)])

    assert actual_exit == expected_exit
    subprocess.run([sys.executable, str(output / "client.py"), "--help"], check=True)


def test_invalid_url_still_creates_client_in_default_directory(tmp_path, monkeypatch):
    """An invalid login URL returns failure but leaves a runnable client without retaining the private URL."""
    monkeypatch.setenv("HOME", str(tmp_path))
    actual_exit = main(["login", "--url", "bad-url-PRIVATE_TEST_VALUE"])

    assert actual_exit == 1
    [project_directory] = (tmp_path / "website-clients").iterdir()
    assert (project_directory / "README.md").is_file()
    assert all(b"PRIVATE_TEST_VALUE" not in data for data in project_files(project_directory).values())
    subprocess.run([sys.executable, str(project_directory / "client.py"), "--help"], check=True)
