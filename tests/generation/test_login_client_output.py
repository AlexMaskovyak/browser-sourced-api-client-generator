"""The login client's files are deterministic and contain only the website origin."""

import json
import subprocess
import sys
from pathlib import Path
from typing import NoReturn

import pytest

from website_client.browser import BrowserError
from website_client.cli import main
from website_client.login_generation import generate_login_client
from website_client.page_link import PageLink


def test_repeat_generation_is_identical_and_excludes_login_query(tmp_path: Path) -> None:
    """Both builds retain the origin, drop the private query and emit identical files.

    Args:
        tmp_path: Parent directory for the two generated projects.
    """
    first_directory = tmp_path / "first"
    second_directory = tmp_path / "second"
    for project_directory in (first_directory, second_directory):
        generate_login_client("https://app.example.test/sign-in?token=PRIVATE_TEST_VALUE", project_directory)

    first_files = project_files(first_directory)
    second_files = project_files(second_directory)

    assert second_files == first_files
    assert b"https://app.example.test" in first_files["login_client/_login.py"]
    assert all(b"PRIVATE_TEST_VALUE" not in data for data in first_files.values())


def project_files(root: Path) -> dict[str, bytes]:
    """Collect generated files for comparison across builds.

    Args:
        root: Generated project directory to read.

    Returns:
        A dictionary from each file's slash-separated path relative to root
        to its raw bytes. An empty project returns an empty dictionary.
    """
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}


@pytest.mark.parametrize(
    ("website", "shell_website"),
    [
        ("https://portal.example.test:8443", "https://portal.example.test:8443"),
        ("https://[::1]:8443", "'https://[::1]:8443'"),
    ],
)
def test_linked_page_readme_has_one_concrete_request_and_isolated_install(tmp_path: Path, website: str, shell_website: str) -> None:
    """The linked-page guide shows one read command and keeps the sign-in URL private.

    Args:
        tmp_path: Directory in which to generate the linked-page package.
        website: Synthetic HTTPS origin to capture.
        shell_website: Expected shell argument for the origin, including required quoting.
    """
    output = tmp_path / "linked-client"
    generate_login_client(
        website + "/private-sign-in?token=PRIVATE_TEST_VALUE",
        output,
        link=PageLink("/team/guide"),
    )

    readme = (output / "README.md").read_text()
    [operation] = json.loads((output / "generation.json").read_text())["operations"]
    assert "`GET /team/guide`" in readme
    expected_command = f'.venv/bin/login-client {operation} --url {shell_website} --login --login-url "$login_url" --output page.json'
    assert expected_command in readme
    assert readme.count(f"{operation} --url") == 1
    assert website + "/team/guide" not in readme
    assert "read -r login_url" in readme
    assert "python3 -m venv .venv && .venv/bin/python -m pip install -r requirements.txt" in readme
    assert "Python 3.11 or newer" in readme
    assert "JSON string" in readme
    assert "raw HTML" in readme
    assert "HTML source can differ from browser-rendered content" in readme
    assert "poetry run" not in readme
    assert "OPERATION" not in readme
    assert "from login_client" not in readme
    assert all(b"PRIVATE_TEST_VALUE" not in data and b"private-sign-in" not in data for data in project_files(output).values())
    definition = json.loads((output / "openapi.json").read_text())
    assert definition["paths"]["/team/guide"]["get"]["operationId"] == "read_linked_page"


def test_login_generates_an_openapi_package_with_no_endpoints(tmp_path: Path) -> None:
    """Login-only generation emits an importable SDK with an empty endpoint inventory.

    Args:
        tmp_path: Parent directory for the generated client.
    """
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


def test_readme_uses_package_sign_in_when_an_api_operation_is_named_login(tmp_path: Path) -> None:
    """Require the README to distinguish browser sign-in from the API login command.

    Args:
        tmp_path: Directory in which to generate the client that exposes the API operation.
    """
    fixture = Path(__file__).resolve().parents[1] / "fixtures/openapi.json"
    definition = json.loads(fixture.read_text())
    definition["paths"]["/items/{item_id}"]["get"]["operationId"] = "login"
    output = tmp_path / "client"

    report = generate_login_client("https://example.test", output, definition=definition)
    sign_in_help = subprocess.run(
        [sys.executable, "-m", "login_client._login", "login", "--help"],
        cwd=output,
        check=True,
        capture_output=True,
        text=True,
    )

    readme = (output / "README.md").read_text()
    assert "login" in report["operations"]
    assert "python3 -m login_client._login login" in readme
    assert "HTTPS website sign-in address" in sign_in_help.stdout


@pytest.mark.parametrize(
    ("error", "expected_exit"),
    [(KeyboardInterrupt(), 130), (BrowserError("Browser unavailable"), 1)],
    ids=["cancelled", "browser-unavailable"],
)
def test_interrupted_login_leaves_runnable_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: BaseException, expected_exit: int) -> None:
    """Browser cancellation or launch failure leaves a runnable client and reports the corresponding status.

    Args:
        tmp_path: Parent directory for the client left after interruption.
        monkeypatch: Fixture used to provide an interactive terminal and interrupt browser startup.
        error: Browser or cancellation exception raised during startup.
        expected_exit: Documented command exit status for that exception.
    """
    output = tmp_path / "retry-client"
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)

    def fail_to_open(*args: object) -> NoReturn:
        """Interrupt browser startup after checking the client README already exists.

        Args:
            *args: Browser startup arguments accepted by the replacement.
        """
        assert (output / "README.md").is_file()
        raise error

    monkeypatch.setattr("website_client.cli.BrowserSession", fail_to_open)
    actual_exit = main(["login", "--url", "https://app.example.test", "--output", str(output)])

    assert actual_exit == expected_exit
    subprocess.run([sys.executable, str(output / "client.py"), "--help"], check=True)


def test_invalid_url_still_creates_client_in_default_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An invalid address leaves a runnable retry client without storing the address.

    Args:
        tmp_path: Disposable home directory for the default client destination.
        monkeypatch: Fixture used to keep the test's default output in that directory.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    actual_exit = main(["login", "--url", "bad-url-PRIVATE_TEST_VALUE"])

    assert actual_exit == 1
    [project_directory] = (tmp_path / "website-clients").iterdir()
    assert (project_directory / "README.md").is_file()
    assert all(b"PRIVATE_TEST_VALUE" not in data for data in project_files(project_directory).values())
    launcher = project_directory / "client.py"
    help_result = subprocess.run([sys.executable, str(launcher), "login", "--help"], check=True, capture_output=True, text=True)
    missing_url = subprocess.run([sys.executable, str(launcher), "login"], check=False, capture_output=True, text=True)

    assert "Required HTTPS website sign-in address." in help_result.stdout
    assert missing_url.returncode == 2, missing_url.stderr
    assert "Supply the website login address" in missing_url.stderr
