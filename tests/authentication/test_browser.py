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
    """A missing Chrome executable tells the caller how to supply a browser."""
    monkeypatch.setattr("website_client.browser.shutil.which", lambda _: None)

    with pytest.raises(BrowserError) as error:
        find_browser("chrome")

    assert str(error.value) == (
        "Browser not found. Install Chrome or Chromium, or supply --browser-path."
    )


def test_unknown_browser_is_rejected():
    """An unsupported browser name reports the two supported choices."""
    with pytest.raises(BrowserError) as error:
        find_browser("other")

    assert str(error.value) == "Choose chrome or chromium."


def test_relative_browser_path_is_rejected():
    """An explicit relative path cannot select the browser executable."""
    with pytest.raises(BrowserError) as error:
        find_browser("chrome", "relative-browser")

    assert str(error.value) == (
        "The --browser-path must name an existing executable using its absolute path."
    )


def test_playwright_control_request_returns_protocol_result():
    """A successful control request returns the protocol result unchanged."""
    protocol = Mock()
    connection = Connection(Mock(), protocol)
    expected_result = {"ok": True}
    protocol.send.return_value = expected_result

    observed_result = connection.call("Page.getFrameTree")

    assert observed_result == expected_result
    protocol.send.assert_called_once_with("Page.getFrameTree", {})


def test_playwright_control_errors_do_not_echo_private_diagnostics():
    """A failed control request replaces private diagnostics with a bounded message."""
    protocol = Mock()
    connection = Connection(Mock(), protocol)
    protocol.send.side_effect = RuntimeError("private-token")

    with pytest.raises(BrowserError) as error:
        connection.call("DOM.getDocument")

    assert str(error.value) == "The browser could not complete a control request."
    assert repr(connection) == "<BrowserConnection private>"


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
def readable_terminal(monkeypatch):
    """Make POSIX input immediately readable without requiring a real terminal file."""
    terminal_selector = Mock()
    terminal_selector.__enter__ = Mock(return_value=terminal_selector)
    terminal_selector.__exit__ = Mock(return_value=False)
    terminal_selector.select.return_value = [(None, None)]
    monkeypatch.setattr(
        "website_client.browser.selectors.DefaultSelector",
        lambda: terminal_selector,
    )
    return terminal_selector


@pytest.fixture
def session(monkeypatch, readable_terminal):
    """Provide a live same-origin page, protocol adapter and readable terminal for confirmation."""
    monkeypatch.setattr("website_client.browser.find_browser", lambda *_a: "/browser")
    browser_session = BrowserSession("https://example.test/app")
    browser_session._page = Mock()
    browser_session._page.is_closed.return_value = False
    browser_session._page.url = "https://example.test/app"
    browser_session._context = Mock()
    browser_session._playwright = Mock()
    browser_session._connection = Mock()
    browser_session._connection.call.return_value = {
        "frameTree": {"frame": {"url": "https://example.test/app"}}
    }
    monkeypatch.setattr(browser_session, "_password_visible", lambda: False)
    return browser_session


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


def test_confirmation_rejects_visible_password(session, monkeypatch):
    """A visible password field prevents confirmation on the requested origin."""
    monkeypatch.setattr(session, "_password_visible", lambda: True)

    with pytest.raises(BrowserError) as error:
        session.confirm_login(Terminal("\n"), io.StringIO())

    assert str(error.value) == (
        "Login is not complete. Sign in and return to the requested website before confirming."
    )


@pytest.mark.parametrize("path", ["login", "signin", "sign-in", "sign_in", "mfa"])
def test_confirmation_rejects_login_page(session, path):
    """Each recognized login path prevents confirmation even without a password field."""
    session._connection.call.return_value = {
        "frameTree": {"frame": {"url": f"https://example.test/{path}"}}
    }

    with pytest.raises(BrowserError) as error:
        session.confirm_login(Terminal("\n"), io.StringIO())

    assert str(error.value) == (
        "Login is not complete. Sign in and return to the requested website before confirming."
    )


def test_confirmation_rejects_other_origin(session):
    """A page on the identity provider cannot confirm the requested site's login."""
    session._connection.call.return_value = {
        "frameTree": {"frame": {"url": "https://sso.test/app"}}
    }

    with pytest.raises(BrowserError) as error:
        session.confirm_login(Terminal("\n"), io.StringIO())

    assert str(error.value) == (
        "Login is not complete. Sign in and return to the requested website before confirming."
    )


def test_confirmation_rejects_closed_browser(session):
    """A closed page reports browser closure before accepting terminal confirmation."""
    session._page.is_closed.return_value = True

    with pytest.raises(BrowserError) as error:
        session.confirm_login(Terminal("\n"), io.StringIO())

    assert str(error.value) == (
        "The login browser closed. Start a fresh command to retry."
    )


def test_confirmation_preserves_cancellation(session):
    """Signal cancellation raises KeyboardInterrupt rather than a browser error."""
    session._cancelled = True

    with pytest.raises(KeyboardInterrupt):
        session.confirm_login(Terminal("\n"), io.StringIO())

    session._connection.call.assert_not_called()


def test_confirmation_rejects_terminal_closure(session):
    """An interactive terminal at EOF cannot silently confirm sign-in."""
    with pytest.raises(BrowserError) as error:
        session.confirm_login(Terminal(""), io.StringIO())

    assert str(error.value) == (
        "Terminal input closed. Start a fresh command to retry."
    )


def test_confirmation_rejects_piped_input(session):
    """Noninteractive input is rejected before any browser polling occurs."""
    with pytest.raises(BrowserError) as error:
        session.confirm_login(io.StringIO("\n"), io.StringIO())

    assert str(error.value) == (
        "Login requires an interactive terminal, without piped input."
    )
    session._connection.call.assert_not_called()


def test_windows_confirmation_polls_until_enter(session, monkeypatch):
    """Windows confirmation keeps polling through idle time and unrelated keys until Enter."""
    keyboard = Mock()
    key_ready_results = iter([False, True, True])
    poll = Mock()

    def key_is_ready():
        """Require the frame check and callback before each keyboard readiness check."""
        assert session._connection.call.call_count == keyboard.kbhit.call_count
        assert poll.call_count == keyboard.kbhit.call_count
        return next(key_ready_results)

    keyboard.kbhit.side_effect = key_is_ready
    keyboard.getwch.side_effect = ["x", "\r"]
    monkeypatch.setattr("website_client.browser.sys.platform", "win32")
    monkeypatch.setitem(sys.modules, "msvcrt", keyboard)
    output = io.StringIO()

    session.wait_for_enter("Confirm sign-in", Terminal(""), output, poll)

    assert poll.call_count == 3
    assert session._connection.call.call_count == 3
    session._connection.call.assert_called_with("Page.getFrameTree")
    session._connection.pump.assert_not_called()
    assert keyboard.getwch.call_count == 2
    assert output.getvalue() == "Confirm sign-in\n"


def test_windows_confirmation_preserves_ctrl_c(session, monkeypatch):
    """Windows Ctrl+C cancels after a frame check and browser event dispatch."""
    keyboard = Mock()
    keyboard.kbhit.return_value = True

    def read_cancel_key():
        """Require default browser dispatch before consuming the cancellation key."""
        session._connection.call.assert_called_once_with("Page.getFrameTree")
        session._connection.pump.assert_called_once_with()
        return "\x03"

    keyboard.getwch.side_effect = read_cancel_key
    monkeypatch.setattr("website_client.browser.sys.platform", "win32")
    monkeypatch.setitem(sys.modules, "msvcrt", keyboard)

    with pytest.raises(KeyboardInterrupt):
        session.wait_for_enter("Confirm sign-in", Terminal(""), io.StringIO())

    session._connection.call.assert_called_once_with("Page.getFrameTree")
    session._connection.pump.assert_called_once_with()
    keyboard.getwch.assert_called_once_with()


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
