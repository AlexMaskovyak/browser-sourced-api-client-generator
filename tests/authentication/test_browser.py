"""Verify browser selection, terminal confirmation and owned resource cleanup."""

import io
import signal
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from website_client.browser import BrowserError, BrowserSession, Connection, find_browser, origin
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
def test_rejects_unsafe_url(url: str) -> None:
    """The origin parser rejects insecure schemes, embedded credentials and malformed addresses.

    Args:
        url: Synthetic address with one disallowed or malformed component.
    """
    with pytest.raises(BrowserError):
        origin(url)


def test_origin_normalized() -> None:
    """Host case, paths and the default HTTPS port resolve to one HTTPS origin."""
    expected_origin = ("example.test", 443)

    uppercase_host_origin = origin("https://EXAMPLE.test/app")
    explicit_port_origin = origin("https://example.test:443/other")

    assert uppercase_host_origin == expected_origin
    assert explicit_port_origin == expected_origin


def test_missing_browser_is_clear(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing Chrome executable tells the caller how to supply a browser.

    Args:
        monkeypatch: Replaces executable lookup so no installed browser can satisfy it.
    """
    monkeypatch.setattr("website_client.browser.shutil.which", lambda _: None)

    with pytest.raises(BrowserError) as error:
        find_browser("chrome")

    assert str(error.value) == "Browser not found. Install Chrome or Chromium, or supply --browser-path."


def test_unknown_browser_is_rejected() -> None:
    """An unsupported browser name reports the two supported choices."""
    with pytest.raises(BrowserError) as error:
        find_browser("other")

    assert str(error.value) == "Choose chrome or chromium."


def test_relative_browser_path_is_rejected() -> None:
    """An explicit relative path cannot select the browser executable."""
    with pytest.raises(BrowserError) as error:
        find_browser("chrome", "relative-browser")

    assert str(error.value) == "The --browser-path must name an existing executable using its absolute path."


def test_playwright_control_request_returns_protocol_result() -> None:
    """A successful control request returns the protocol result unchanged."""
    protocol = Mock()
    connection = Connection(Mock(), protocol)
    expected_result = {"ok": True}
    protocol.send.return_value = expected_result

    observed_result = connection.call("Page.getFrameTree")

    assert observed_result == expected_result
    protocol.send.assert_called_once_with("Page.getFrameTree", {})


def test_playwright_control_errors_do_not_echo_private_diagnostics() -> None:
    """A failed control request replaces private diagnostics with a bounded message."""
    protocol = Mock()
    connection = Connection(Mock(), protocol)
    protocol.send.side_effect = RuntimeError("private-token")

    with pytest.raises(BrowserError) as error:
        connection.call("DOM.getDocument")

    assert str(error.value) == "The browser could not complete a control request."
    assert repr(connection) == "<BrowserConnection private>"


def test_playwright_events_are_forwarded_and_detached() -> None:
    """Protocol events reach the listener, polling advances the page, and closing detaches it."""
    page = Mock()
    protocol = Mock()
    connection = Connection(page, protocol)
    consumer = Mock()
    connection.on_event = consumer
    handlers = {name: handler for name, handler in (call.args for call in protocol.on.call_args_list)}
    event_name = "Network.requestWillBeSent"
    request_metadata = {"requestId": "1"}

    handlers[event_name](request_metadata)
    connection.pump(timeout=0.2)
    connection.close()

    consumer.assert_called_once_with(event_name, request_metadata)
    page.wait_for_timeout.assert_called_once_with(200)
    protocol.detach.assert_called_once()
    assert connection.on_event is None


class Terminal(io.StringIO):
    """An in-memory stream that reports itself as interactive."""

    def isatty(self) -> bool:
        """Allow confirmation to consume the test's in-memory input.

        Returns:
            True for every call, so the browser session treats this stream as interactive.
        """
        return True


@pytest.fixture
def readable_terminal(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Make POSIX input immediately readable without requiring a real terminal file.

    Args:
        monkeypatch: Installs a selector that always reports terminal input ready.

    Returns:
        The selector mock installed by the fixture. Entering it returns the same
        mock, and `select()` returns one stand-in event so the wait reads input.
    """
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
def session(monkeypatch: pytest.MonkeyPatch, readable_terminal: Mock) -> BrowserSession:
    """Set up a temporary browser session for simulated terminal confirmation.

    Args:
        monkeypatch: Replaces executable lookup and hides the synthetic password field.
        readable_terminal: Selector mock whose readiness event lets the session
            read terminal input on platforms that use selectors.

    Returns:
        A session with a mock page, context, driver and control connection.
        The frame reports the requested site's dashboard and there is no visible
        password field. The fixture launches no browser.
    """
    monkeypatch.setattr("website_client.browser.find_browser", lambda *_a: "/browser")
    browser_session = BrowserSession("https://example.test/app")
    browser_session._page = Mock()
    browser_session._page.is_closed.return_value = False
    browser_session._page.url = "https://example.test/app"
    browser_session._context = Mock()
    browser_session._playwright = Mock()
    browser_session._connection = Mock()
    browser_session._connection.call.return_value = {"frameTree": {"frame": {"url": "https://example.test/app"}}}
    monkeypatch.setattr(browser_session, "_password_visible", lambda: False)
    return browser_session


def test_confirmation_reports_uncertainty(session: BrowserSession) -> None:
    """User confirmation marks the session ready without claiming API verification or exposing its host.

    Args:
        session: Temporary browser session with a synthetic page and protocol connection.
    """
    expected_confirmation = {
        "sessionReady": True,
        "authentication": "user-confirmed",
        "apiVerified": False,
    }

    result = session.confirm_login(Terminal("\n"), io.StringIO())

    assert result == expected_confirmation
    assert "example.test" not in repr(session)


def test_confirmation_reads_current_frame_when_cached_url_is_stale(session: BrowserSession) -> None:
    """Login confirmation checks the current frame and accepts a ready same-origin page.

    Args:
        session: Temporary browser session with a synthetic page and protocol connection.
    """
    session._page.url = "https://example.test/mfa"

    confirmation = session.confirm_login(Terminal("\n"), io.StringIO())

    assert confirmation["sessionReady"] is True
    session._connection.call.assert_called_with("Page.getFrameTree")


def test_confirmation_rejects_visible_password(session: BrowserSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """A visible password field prevents confirmation on the requested origin.

    Args:
        session: Temporary browser session with a synthetic page and protocol connection.
        monkeypatch: Makes the password field appear visible on the signed-in origin.
    """
    monkeypatch.setattr(session, "_password_visible", lambda: True)

    with pytest.raises(BrowserError) as error:
        session.confirm_login(Terminal("\n"), io.StringIO())

    assert str(error.value) == ("Login is not complete. Sign in and return to the requested website before confirming.")


@pytest.mark.parametrize(
    "current_url",
    [
        "https://example.test/login",
        "https://example.test/signin",
        "https://example.test/sign-in",
        "https://example.test/sign_in",
        "https://example.test/mfa",
        "https://sso.test/app",
    ],
)
def test_confirmation_rejects_unfinished_navigation(session: BrowserSession, current_url: str) -> None:
    """A login route or another origin cannot confirm login to the requested site.

    Args:
        session: Temporary browser session with a synthetic page and protocol connection.
        current_url: Actual frame address that represents unfinished sign-in.
    """
    session._connection.call.return_value = {"frameTree": {"frame": {"url": current_url}}}

    with pytest.raises(BrowserError) as error:
        session.confirm_login(Terminal("\n"), io.StringIO())

    assert str(error.value) == ("Login is not complete. Sign in and return to the requested website before confirming.")


def test_confirmation_rejects_closed_browser(session: BrowserSession) -> None:
    """A closed page reports browser closure before accepting terminal confirmation.

    Args:
        session: Temporary browser session with a synthetic page and protocol connection.
    """
    session._page.is_closed.return_value = True

    with pytest.raises(BrowserError) as error:
        session.confirm_login(Terminal("\n"), io.StringIO())

    assert str(error.value) == ("The login browser closed. Start a fresh command to retry.")


def test_confirmation_preserves_cancellation(session: BrowserSession) -> None:
    """Signal cancellation raises KeyboardInterrupt rather than a browser error.

    Args:
        session: Temporary browser session with a synthetic page and protocol connection.
    """
    session._cancelled = True

    with pytest.raises(KeyboardInterrupt):
        session.confirm_login(Terminal("\n"), io.StringIO())

    session._connection.call.assert_not_called()


def test_confirmation_rejects_terminal_closure(session: BrowserSession) -> None:
    """An interactive terminal at EOF cannot silently confirm sign-in.

    Args:
        session: Temporary browser session with a synthetic page and protocol connection.
    """
    with pytest.raises(BrowserError) as error:
        session.confirm_login(Terminal(""), io.StringIO())

    assert str(error.value) == ("Terminal input closed. Start a fresh command to retry.")


def test_confirmation_rejects_piped_input(session: BrowserSession) -> None:
    """Noninteractive input is rejected before any browser polling occurs.

    Args:
        session: Temporary browser session with a synthetic page and protocol connection.
    """
    with pytest.raises(BrowserError) as error:
        session.confirm_login(io.StringIO("\n"), io.StringIO())

    assert str(error.value) == ("Login requires an interactive terminal, without piped input.")
    session._connection.call.assert_not_called()


def test_windows_confirmation_polls_until_enter(session: BrowserSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows confirmation keeps polling through idle time and unrelated keys until Enter.

    Args:
        session: Temporary browser session with a synthetic page and protocol connection.
        monkeypatch: Selects the Windows code path and supplies a controlled keyboard.
    """
    keyboard = Mock()
    keyboard.kbhit.side_effect = [False, True, True]
    keyboard.getwch.side_effect = ["x", "\r"]
    poll = Mock()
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


def test_windows_confirmation_preserves_ctrl_c(session: BrowserSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows Ctrl+C cancels after a frame check and browser event dispatch.

    Args:
        session: Temporary browser session with a synthetic page and protocol connection.
        monkeypatch: Selects the Windows code path and supplies a Ctrl+C keystroke.
    """
    keyboard = Mock()
    keyboard.kbhit.return_value = True
    keyboard.getwch.return_value = "\x03"
    monkeypatch.setattr("website_client.browser.sys.platform", "win32")
    monkeypatch.setitem(sys.modules, "msvcrt", keyboard)

    with pytest.raises(KeyboardInterrupt):
        session.wait_for_enter("Confirm sign-in", Terminal(""), io.StringIO())

    session._connection.call.assert_called_once_with("Page.getFrameTree")
    session._connection.pump.assert_called_once_with()
    keyboard.getwch.assert_called_once_with()


def test_cleanup_runs_after_browser_failure(session: BrowserSession) -> None:
    """Closing still stops the driver and removes the profile when context cleanup fails.

    Args:
        session: Temporary browser session with a synthetic page and protocol connection.
    """
    context = session._context
    driver = session._playwright
    context.close.side_effect = RuntimeError("private-value")
    profile = Mock()
    session._profile = profile

    session.close()

    context.close.assert_called_once()
    driver.stop.assert_called_once()
    profile.cleanup.assert_called_once()


def test_failed_launch_cleans_profile_and_signals(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed launch hides private errors, restores SIGINT handling, and removes its profile.

    Args:
        monkeypatch: Forces Playwright startup to fail after the profile is created.
    """
    monkeypatch.setattr("website_client.browser.find_browser", lambda *_a: "/browser")
    profile = Mock(name="profile")
    monkeypatch.setattr("website_client.browser.tempfile.TemporaryDirectory", lambda **_k: profile)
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


def test_cli_rejects_pipe_before_opening_browser(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Piped login input exits unsuccessfully before the browser factory can run.

    Args:
        tmp_path: Parent directory for the login project written before the input check.
        monkeypatch: Supplies noninteractive input and a browser factory that cannot run.
        capsys: Captures the diagnostic printed by the CLI.
    """
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n"))
    browser_session = Mock(side_effect=AssertionError("Must not launch"))
    monkeypatch.setattr("website_client.cli.BrowserSession", browser_session)
    output = tmp_path / "login-client"

    exit_code = main(["login", "--url", "https://example.test", "--output", str(output)])

    assert exit_code == 1
    assert (output / "client.py").is_file(), "The generator must write its login client before checking the terminal."
    assert "Login requires an interactive terminal" in capsys.readouterr().err
    browser_session.assert_not_called()


def test_login_help_explains_verification_and_data_retention() -> None:
    """Login help runs in a subprocess and explains verification and data retention."""
    result = subprocess.check_output([sys.executable, "-m", "website_client.cli", "login", "--help"], text=True)

    assert "verification" in result
    assert "does not save" in result
