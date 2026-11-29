"""Validate the page evidence and terminal-free sign-in boundary for an automatic read."""

from types import SimpleNamespace

import pytest

from website_client import browser
from website_client.browser import BrowserError, BrowserSession
from website_client.operation_requests import captured_browser_pages


@pytest.mark.parametrize(
    "page",
    [
        "https://other.example/records",
        "https://app.example/records?token=private",
        "https://app.example/employee/1234",
        "https://app.example/records#private",
        "https://app.example/records%2Fother",
        "http://app.example/records",
        None,
    ],
)
def test_automatic_login_rejects_unsafe_or_unscoped_page_evidence(page):
    """The generator does not enable automatic navigation to private or unrelated addresses."""
    report = {"source": "browser", "loginLanding": "https://app.example/dashboard"}
    assert captured_browser_pages(report, {"applicationPages": [page]}) is None


def test_automatic_login_requires_an_unambiguous_browser_observation():
    """Only one browser-observed page on the login origin authorizes automatic navigation."""
    landing = "https://app.example/dashboard"
    view = "https://app.example/records"
    report = {"source": "browser", "loginLanding": landing}
    assert captured_browser_pages(report, {"applicationPages": [view]}) == (landing, view)
    assert captured_browser_pages(report, {"applicationPages": [view, "https://app.example/other"]}) is None
    assert captured_browser_pages({**report, "source": "har"}, {"applicationPages": [view]}) is None


def test_automatic_login_times_out_before_read_when_mfa_never_finishes(monkeypatch, capsys):
    """Stay on the MFA step until the finite timeout and print a safe failure without reading stdin."""
    timestamps = iter([0, 1, 301])
    monkeypatch.setattr(browser, "time", SimpleNamespace(monotonic=lambda: next(timestamps)))
    session = SimpleNamespace(
        current_url=lambda: "https://app.example/mfa",
        _connection=SimpleNamespace(pump=lambda **options: None),
    )
    with pytest.raises(BrowserError, match="No API read was sent"):
        BrowserSession.wait_for_landing(session, "https://app.example/dashboard")
    assert "The read will start automatically" in capsys.readouterr().err


def test_automatic_login_preserves_cancellation(monkeypatch):
    """A user cancellation stops the sign-in wait before the protected read is attempted."""

    def cancel():
        """Model a cancellation raised by the temporary browser's liveness check."""
        raise KeyboardInterrupt

    monkeypatch.setattr(browser, "time", SimpleNamespace(monotonic=lambda: 0))
    with pytest.raises(KeyboardInterrupt):
        BrowserSession.wait_for_landing(SimpleNamespace(current_url=cancel), "https://app.example/dashboard")
