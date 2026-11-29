"""Prove human sign-in failures explain the next action and allow recovery."""

import re

import pytest
from playwright.sync_api import expect


def test_rejected_password_explains_retry_and_valid_credentials_reach_mfa(payroll_site, browser_context):
    """A rejected password produces accessible guidance, then the same user can sign in successfully."""
    page = browser_context.new_page()
    page.goto(payroll_site.url)
    page.get_by_label("Username", exact=True).fill(payroll_site.secrets["username"])
    page.get_by_label("Password", exact=True).fill("synthetic-invalid-password")

    page.get_by_role("button", name="Sign in", exact=True).click()

    feedback = page.get_by_role("alert")
    expect(feedback).to_be_visible()
    expect(feedback).to_contain_text(re.compile(r"username|password", re.IGNORECASE))
    expect(feedback).to_contain_text(re.compile(r"try again|check|re-enter", re.IGNORECASE))
    expect(page.get_by_label("Password", exact=True)).to_be_visible()
    assert payroll_site.counts["password"] == 0
    assert payroll_site.counts["mfa"] == 0

    _submit_valid_password(page, payroll_site)
    _submit_valid_code(page, payroll_site)
    _expect_dashboard(page, payroll_site)


def test_rejected_verification_code_explains_retry_and_valid_code_reaches_dashboard(payroll_site, browser_context):
    """An incorrect code produces accessible retry guidance without requiring another password submission."""
    page = browser_context.new_page()
    page.goto(payroll_site.url)
    _submit_valid_password(page, payroll_site)
    page.get_by_label("Verification code", exact=True).fill("incorrect")

    page.get_by_role("button", name="Verify", exact=True).click()

    feedback = page.get_by_role("alert")
    expect(feedback).to_be_visible()
    expect(feedback).to_contain_text(re.compile(r"code", re.IGNORECASE))
    expect(feedback).to_contain_text(re.compile(r"try again|check|re-enter", re.IGNORECASE))
    expect(page.get_by_label("Verification code", exact=True)).to_be_visible()
    assert payroll_site.counts["password"] == 1
    assert payroll_site.counts["mfa"] == 0

    _submit_valid_code(page, payroll_site)
    _expect_dashboard(page, payroll_site)
    assert payroll_site.counts["password"] == 1


@pytest.mark.parametrize("challenge_state", ["missing", "invalidated"])
def test_missing_or_invalidated_mfa_challenge_offers_working_sign_in_restart(payroll_site, browser_context, challenge_state):
    """A lost or invalidated challenge explains the problem and offers a usable path through fresh sign-in."""
    page = browser_context.new_page()
    page.goto(payroll_site.url)
    _submit_valid_password(page, payroll_site)
    if challenge_state == "missing":
        browser_context.clear_cookies(name=payroll_site.challenge_cookie_name)
    else:
        with payroll_site.state_lock:
            payroll_site.challenges.clear()
    page.get_by_label("Verification code", exact=True).fill(payroll_site.secrets["code"])

    page.get_by_role("button", name="Verify", exact=True).click()

    feedback = page.get_by_role("alert")
    expect(feedback).to_be_visible()
    expect(feedback).to_contain_text(re.compile(r"expired|no longer|sign.in again|start.*again", re.IGNORECASE))
    assert payroll_site.counts["mfa"] == 0
    page.get_by_role("link", name=re.compile(r"sign.in again|start.*again", re.IGNORECASE)).click()
    expect(page.get_by_label("Username", exact=True)).to_be_visible()
    expect(page.get_by_label("Password", exact=True)).to_be_visible()

    _submit_valid_password(page, payroll_site)
    _submit_valid_code(page, payroll_site)
    _expect_dashboard(page, payroll_site)


def _submit_valid_password(page, site):
    """Enter the fixture-owned credentials through the visible password form."""
    page.get_by_label("Username", exact=True).fill(site.secrets["username"])
    page.get_by_label("Password", exact=True).fill(site.secrets["password"])
    page.get_by_role("button", name="Sign in", exact=True).click()
    expect(page.get_by_label("Verification code", exact=True)).to_be_visible()


def _submit_valid_code(page, site):
    """Submit the fixture-owned code through the visible MFA form."""
    page.get_by_label("Verification code", exact=True).fill(site.secrets["code"])
    page.get_by_role("button", name="Verify", exact=True).click()


def _expect_dashboard(page, site):
    """Require a successful real dashboard navigation without changing expense records."""
    page.wait_for_url(site.url)
    expect(page.get_by_role("link", name="Submitted expenses", exact=True)).to_be_visible()
    assert site.counts["mfa"] == 1
    assert site.snapshot()["mutations"] == []
