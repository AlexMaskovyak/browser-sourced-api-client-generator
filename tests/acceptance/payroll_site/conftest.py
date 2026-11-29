"""Run each payroll contract against isolated REST and GraphQL websites."""

import os
from pathlib import Path

import pytest

from .support import complete_sign_in


@pytest.fixture(params=["rest", "graphql"])
def payroll_site(request, tmp_path, monkeypatch):
    """Start a disposable payroll backend without supplying any expected answers to its UI."""
    if not Path("/work/docker/test-chromium.sh").is_file():
        pytest.skip("Requires the installed-wheel Chromium test container")

    repository = Path(__file__).resolve().parents[3]
    monkeypatch.syspath_prepend(str(repository / "docker"))
    from payroll_site import PayrollSite

    monkeypatch.setenv("HOME", str(tmp_path))
    site = PayrollSite(tmp_path, protocol=request.param)
    try:
        yield site
    finally:
        site.close()


@pytest.fixture
def browser_context(payroll_site, tmp_path, monkeypatch):
    """Launch real Chromium with downloads enabled and the fixture's trusted certificate."""
    from playwright.sync_api import sync_playwright

    executable = os.environ.get("PAYROLL_TEST_CHROMIUM", "/usr/bin/chromium")
    if not Path(executable).is_file():
        pytest.fail("Real Chromium is required; run this suite in the repository Docker image")

    monkeypatch.setenv("NODE_EXTRA_CA_CERTS", str(tmp_path / "ca.crt"))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=executable, headless=True, args=["--no-sandbox"])
        context = browser.new_context(accept_downloads=True)
        try:
            yield context
        finally:
            context.close()
            browser.close()


@pytest.fixture
def signed_in_page(payroll_site, browser_context):
    """Complete both real browser forms before returning an authenticated dashboard."""
    page = browser_context.new_page()
    complete_sign_in(page, payroll_site)
    return page
