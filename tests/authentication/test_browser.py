import io
import signal
import subprocess
import sys
from unittest.mock import Mock

import pytest

from website_client.browser import (
    BrowserSession,
    BrowserError,
    Connection,
    find_browser,
    origin,
)
from website_client.cli import main


@pytest.mark.parametrize(
    "url",
    [
        "http://example.test",
        "https://u:p@example.test",
        "https://example.test/#secret",
        "https://example.test:bad",
        "https://example.test/\nsecret",
        "https:///missing",
    ],
)
def test_rejects_unsafe_url(url):
    """The origin parser rejects insecure schemes, embedded credentials and malformed addresses."""
    with pytest.raises(BrowserError):
        origin(url)


def test_origin_normalized():
    """Host case, paths, and the default HTTPS port resolve to the same origin."""
    uppercase_host_origin = origin("https://EXAMPLE.test/app")
    explicit_port_origin = origin("https://example.test:443/other")

    assert uppercase_host_origin == explicit_port_origin


def test_missing_browser_is_clear(monkeypatch):
    """Missing executables, unknown browser names, and relative paths raise BrowserError."""
    monkeypatch.setattr("website_client.browser.shutil.which", lambda _: None)
    with pytest.raises(BrowserError, match="Browser not found"):
        find_browser("chrome")
    with pytest.raises(BrowserError):
        find_browser("other")
    with pytest.raises(BrowserError):
        find_browser("chrome", "relative-browser")


def test_playwright_control_errors_do_not_echo_private_diagnostics():
    """Protocol calls return successful results and hide private diagnostics on failure."""
    page = Mock()
    protocol = Mock()
    connection = Connection(page, protocol)
    protocol.send.return_value = {"ok": True}

    assert connection.call("Page.getFrameTree") == {"ok": True}

    protocol.send.side_effect = RuntimeError("private-token")
    with pytest.raises(BrowserError) as error:
        connection.call("DOM.getDocument")

    assert "private-token" not in str(error.value)
    assert "private-token" not in repr(connection)


def test_playwright_events_are_forwarded_and_detached():
    """Protocol events reach the listener, polling advances the page, and closing detaches it."""
    page = Mock()
    protocol = Mock()
    connection = Connection(page, protocol)
    connection.on_event = Mock()
    listener = protocol.on.call_args_list[0].args[1]
    listener({"requestId": "1"})

    connection.on_event.assert_called_once_with(
        "Network.requestWillBeSent", {"requestId": "1"}
    )

    connection.pump(timeout=0.2)

    page.wait_for_timeout.assert_called_once_with(200)

    connection.close()

    protocol.detach.assert_called_once()
    assert connection.on_event is None


class Terminal(io.StringIO):
    def isatty(self):
        """Report an interactive terminal so confirmation can consume the supplied input."""
        return True


@pytest.fixture
def session(monkeypatch):
    """Attach browser doubles to a same-origin session so confirmation runs without Chrome."""
    monkeypatch.setattr("website_client.browser.find_browser", lambda *_a: "/browser")
    owned = BrowserSession("https://example.test/app")
    owned._page = Mock()
    owned._page.is_closed.return_value = False
    owned._page.url = "https://example.test/app"
    owned._context = Mock()
    owned._playwright = Mock()
    owned._connection = Mock()
    owned._connection.call.return_value = {
        "frameTree": {"frame": {"url": "https://example.test/app"}}
    }
    monkeypatch.setattr(owned, "_password_visible", lambda: False)
    selector = Mock()
    selector.__enter__ = Mock(return_value=selector)
    selector.__exit__ = Mock(return_value=False)
    selector.select.return_value = [(None, None)]
    monkeypatch.setattr(
        "website_client.browser.selectors.DefaultSelector", lambda: selector
    )
    return owned


def test_confirmation_reports_uncertainty(session):
    """User confirmation marks the session ready without claiming API verification or exposing its host."""
    result = session.confirm_login(Terminal("\n"), io.StringIO())

    assert result == {
        "sessionReady": True,
        "authentication": "user-confirmed",
        "apiVerified": False,
    }
    assert "example.test" not in repr(session)


def test_confirmation_reads_current_frame_when_cached_url_is_stale(session):
    """Login confirmation checks the current frame and accepts a ready same-origin page."""
    session._page.url = "https://example.test/mfa"
    confirmation = session.confirm_login(Terminal("\n"), io.StringIO())

    assert confirmation["sessionReady"] is True
    session._connection.call.assert_called_with("Page.getFrameTree")


@pytest.mark.parametrize(
    "state", ["password", "login", "sso", "closed", "cancelled", "eof", "pipe"]
)
def test_incomplete_or_cancelled_login_fails(session, monkeypatch, state):
    """Incomplete, closed, cancelled, or noninteractive login confirmation fails."""
    if state == "password":
        monkeypatch.setattr(session, "_password_visible", lambda: True)
    if state in {"login", "sso"}:
        url = (
            "https://example.test/login" if state == "login" else "https://sso.test/app"
        )
        session._connection.call.return_value = {"frameTree": {"frame": {"url": url}}}
    if state == "closed":
        session._page.is_closed.return_value = True
    if state == "cancelled":
        session._cancelled = True
    incoming = (
        io.StringIO("\n")
        if state == "pipe"
        else Terminal("" if state == "eof" else "\n")
    )
    with pytest.raises((BrowserError, KeyboardInterrupt)):
        session.confirm_login(incoming, io.StringIO())


def test_cleanup_runs_after_browser_failure(session):
    """Closing still stops the driver and removes the profile when context cleanup fails."""
    context = session._context
    driver = session._playwright
    context.close.side_effect = RuntimeError("private-value")
    session._profile = Mock()
    profile = session._profile
    session.close()

    context.close.assert_called_once()
    driver.stop.assert_called_once()
    profile.cleanup.assert_called_once()


def test_failed_launch_cleans_profile_and_signals(monkeypatch):
    """A failed launch hides private errors, restores SIGINT handling, and removes its profile."""
    monkeypatch.setattr("website_client.browser.find_browser", lambda *_a: "/browser")
    profile = Mock(name="profile")
    monkeypatch.setattr(
        "website_client.browser.tempfile.TemporaryDirectory", lambda **_k: profile
    )
    monkeypatch.setattr(
        "website_client.browser.sync_playwright",
        Mock(side_effect=RuntimeError("private-value")),
    )
    previous_interrupt_handler = signal.getsignal(signal.SIGINT)
    with pytest.raises(BrowserError) as error:
        with BrowserSession("https://example.test/app"):
            pass

    assert "private-value" not in str(error.value)
    assert signal.getsignal(signal.SIGINT) == previous_interrupt_handler
    profile.cleanup.assert_called_once()


def test_cli_rejects_pipe_before_opening_browser(monkeypatch):
    """Piped login input exits unsuccessfully before the browser factory can run."""
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n"))
    browser_session = Mock(side_effect=AssertionError("Must not launch"))
    monkeypatch.setattr("website_client.cli.BrowserSession", browser_session)
    exit_code = main(["login", "--url", "https://example.test"])

    assert exit_code == 1
    browser_session.assert_not_called()


def test_login_help_explains_verification_and_data_retention():
    """Login help runs in a subprocess and explains verification and data retention."""
    result = subprocess.check_output(
        [sys.executable, "-m", "website_client.cli", "login", "--help"], text=True
    )

    assert "verification" in result
    assert "does not save" in result
