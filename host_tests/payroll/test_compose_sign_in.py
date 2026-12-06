"""Verify the documented local sign-in using installed Chrome and running Compose services."""

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, NoReturn
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import Page, Response, expect, sync_playwright

REPOSITORY = Path(__file__).resolve().parents[2]
PayrollProtocol = Literal["rest", "graphql"]
pytestmark = pytest.mark.skipif(
    Path("/work/docker/test-chromium.sh").is_file(),
    reason="Run this host Chrome check outside the isolated Docker test image; see tests/README.md",
)


@dataclass
class PrivateCredentials:
    """Hold disposable credentials without exposing their values in diagnostic representations."""

    username: str = field(repr=False)
    password: str = field(repr=False)
    code: str = field(repr=False)


@pytest.mark.parametrize("protocol", ["rest", "graphql"])
def test_host_chrome_recovers_from_bad_password_and_reads_expense_rows(protocol: PayrollProtocol) -> None:
    """Fresh installed Chrome completes sign-in and displays current backend expenses.

    Args:
        protocol: Compose service and API protocol to verify.
    """
    url, credentials = _compose_sign_in_inputs(protocol)
    with sync_playwright() as playwright:
        with playwright.chromium.launch(channel="chrome", headless=True) as browser:
            page = browser.new_page()
            assert page.context.cookies() == [], "Host Chrome must start without saved cookies"
            page.goto(url)
            expect(page.get_by_role("heading", name="Sign in", exact=True)).to_be_visible()

            _recover_from_rejected_password(page, credentials)
            _submit_verification_code(page, credentials, url)

            expect(page.get_by_role("link", name="Submitted expenses", exact=True)).to_be_visible()
            _expect_backend_expense_rows(page, protocol)


def _recover_from_rejected_password(page: Page, credentials: PrivateCredentials) -> None:
    """Verify a rejected password gives retry guidance and the valid password opens verification.

    Args:
        page: Chrome tab at the password form.
        credentials: Current disposable account for the selected site.
    """
    try:
        _submit_password(page, credentials, "synthetic-invalid-password")
        expect(page.get_by_role("alert")).to_contain_text(re.compile(r"try again", re.IGNORECASE))
        expect(page.get_by_label("Password", exact=True)).to_be_visible()
        _submit_password(page, credentials, credentials.password)
        expect(page.get_by_label("Verification code", exact=True)).to_be_visible()
    except Exception as error:
        _fail_without_private_values("Password rejection or recovery failed", error, credentials)


def _submit_password(page: Page, credentials: PrivateCredentials, password: str) -> None:
    """Submit the password form and wait for its next document to load.

    Args:
        page: Chrome tab with the password form visible.
        credentials: Disposable account whose username fills the form.
        password: Password to exercise, either intentionally invalid or current.
    """
    page.get_by_label("Username", exact=True).fill(credentials.username)
    page.get_by_label("Password", exact=True).fill(password)
    with page.expect_navigation(wait_until="domcontentloaded"):
        page.get_by_role("button", name="Sign in", exact=True).click()


def _submit_verification_code(page: Page, credentials: PrivateCredentials, dashboard_url: str) -> None:
    """Submit the verification form and wait for the protected dashboard.

    Args:
        page: Chrome tab with the verification form visible.
        credentials: Disposable account with the current verification code.
        dashboard_url: Localhost dashboard URL to expect after sign-in.
    """
    try:
        page.get_by_label("Verification code", exact=True).fill(credentials.code)
        page.get_by_role("button", name="Verify", exact=True).click()
        page.wait_for_url(dashboard_url)
    except Exception as error:
        _fail_without_private_values("Verification failed", error, credentials)


def _fail_without_private_values(step: str, error: Exception, credentials: PrivateCredentials) -> NoReturn:
    """Fail the test with browser diagnostics after removing the disposable credentials.

    Args:
        step: Action that failed.
        error: Original browser, assertion or timeout error.
        credentials: Account values to remove from the diagnostic.
    """
    diagnostic = str(error)
    for value in (credentials.username, credentials.password, credentials.code):
        diagnostic = diagnostic.replace(value, "[private input]")
    pytest.fail(f"{step}: {diagnostic}", pytrace=False)


def _compose_sign_in_inputs(protocol: PayrollProtocol) -> tuple[str, PrivateCredentials]:
    """Return the selected service's published dashboard URL and disposable account.

    Args:
        protocol: Name of the running Compose service.

    Raises:
        RuntimeError: Compose did not publish a valid HTTP port for the service.
    """
    project = os.environ.get("PAYROLL_COMPOSE_PROJECT", "website-client-payroll")
    published = _compose_output(project, "port", protocol, "8080").strip()
    port = int(published.rsplit(":", 1)[1])
    if not 1 <= port <= 65535:
        raise RuntimeError("The service has no valid published HTTP port")
    try:
        payload = json.loads(_compose_output(project, "exec", "-T", protocol, "cat", "/tmp/payroll/credentials.json"))
        values = [payload[key] for key in ("username", "password", "code")]
        if not all(isinstance(value, str) and value for value in values):
            raise ValueError("Incomplete disposable account")
        return f"http://localhost:{port}/app", PrivateCredentials(*values)
    except Exception:
        pytest.fail(f"Could not read a complete private account for Compose project {project}, service {protocol}. See tests/README.md.", pytrace=False)


def _compose_output(project: str, *arguments: str, repository: Path = REPOSITORY) -> str:
    """Return stdout from a read-only Compose command without printing it.

    Args:
        project: Name passed to `docker compose -p` when starting the sites.
        *arguments: Compose subcommand and its arguments.
        repository: Checkout containing the payroll Compose configuration.

    Raises:
        RuntimeError: Compose returned a nonzero exit status.
    """
    result = subprocess.run(
        ["docker", "compose", "-p", project, "-f", str(repository / "docker/payroll.compose.yaml"), *arguments],
        cwd=repository,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if result.returncode:
        raise RuntimeError(
            f"Compose project {project} could not read its running service. Start both sites or select PAYROLL_COMPOSE_PROJECT; see tests/README.md."
        )
    return result.stdout


def _expect_backend_expense_rows(page: Page, protocol: PayrollProtocol) -> None:
    """Open the expenses view and compare its visible rows with the actual response.

    Args:
        page: Chrome tab at the signed-in dashboard.
        protocol: API type that determines the response path and structure.
    """
    target_path = "/api/expenses" if protocol == "rest" else "/graphql"

    def is_expense_response(response: Response) -> bool:
        """Match only the expenses read issued by the website control.

        Args:
            response: Playwright response to compare with the expected request path.
        """
        return urlsplit(response.url).path == target_path and response.request.resource_type in {"fetch", "xhr"}

    with page.expect_response(is_expense_response) as received:
        page.get_by_role("link", name="Submitted expenses", exact=True).click()
    response = received.value
    assert response.status == 200, "The authenticated expense read must succeed"
    payload = response.json()
    if protocol == "graphql":
        assert not payload.get("errors"), "The GraphQL expense read must not return errors"
        payload = payload["data"]["expenses"]
    expenses = payload["items"]
    assert expenses, "The backend must return actual expenses to verify"
    rows = page.locator("[data-expense-id]")
    expect(rows).to_have_count(len(expenses))
    actual_ids = rows.evaluate_all("elements => elements.map(row => row.dataset.expenseId)")
    expected_ids = [expense["id"] for expense in expenses]
    assert actual_ids == expected_ids
    for index, expense in enumerate(expenses):
        row = rows.nth(index)
        expect(row).to_contain_text(expense["merchant"])
        expect(row).to_contain_text(f'{expense["currency"]} {expense["amount"]}')
        expect(row).to_contain_text(expense["status"])
