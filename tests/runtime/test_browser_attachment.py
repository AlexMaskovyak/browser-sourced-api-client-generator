"""Check attachment scope and cleanup without contacting a real browser."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from playwright.sync_api import Error as PlaywrightError

from website_client.browser import BROWSER_START_TIMEOUT_MILLISECONDS, BrowserError
from website_client.client_cli import RequestState, show_failure
from website_client.session_handoff import BrowserSessionHandoff
from website_client.session_http import BrowserLoginTransport


def prepare_attachment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, urls: tuple[str, ...] = ("https://app.example.test/home",)
) -> tuple[Path, list[Mock], Mock, Mock, Mock, Mock]:
    """Supply a fake published Chrome socket and user-owned contexts to the runtime.

    Args:
        tmp_path: Temporary directory for Chrome's simulated profile and discovery file.
        monkeypatch: Substitutes a fake browser driver so no Chrome connection is opened.
        urls: URLs of the tabs Chrome reports for the selected browser context.
    """
    profile = tmp_path / "profile"
    profile.mkdir()
    (profile / "DevToolsActivePort").write_text("9222\n/devtools/browser/12345678-1234-1234-1234-123456789abc\n")
    pages = []
    for url in urls:
        page = Mock()
        page.url = url
        page.is_closed.return_value = False
        pages.append(page)
    context = Mock()
    context.pages = pages
    session = context.new_cdp_session.return_value
    browser = Mock()
    browser.contexts = [context]
    driver = Mock()
    driver.chromium.connect_over_cdp.return_value = browser
    monkeypatch.setattr("website_client.browser.sync_playwright", lambda: SimpleNamespace(start=lambda: driver))
    return profile, pages, context, session, browser, driver


def test_attachment_observes_before_return_and_preserves_user_resources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Attach installs observation without navigation and detach never closes Chrome or tabs.

    Args:
        tmp_path: Temporary directory for Chrome's simulated profile and discovery file.
        monkeypatch: Substitutes a fake browser driver so no Chrome connection is opened.
    """
    profile, pages, context, session, browser, driver = prepare_attachment(tmp_path, monkeypatch)

    transport = BrowserLoginTransport.attach("https://api.example.test/graphql", "POST", login_url="https://app.example.test", profile_directory=profile)
    transport.__enter__()
    transport.close()
    transport.close()

    driver.chromium.connect_over_cdp.assert_called_once_with(
        "ws://127.0.0.1:9222/devtools/browser/12345678-1234-1234-1234-123456789abc",
        timeout=120_000,
        no_defaults=True,
    )
    session.send.assert_called_once_with("Network.enable", {})
    session.detach.assert_called_once()
    driver.stop.assert_called_once()
    context.new_page.assert_not_called()
    pages[0].goto.assert_not_called()
    for resource in (pages[0], context, browser):
        resource.close.assert_not_called()
    assert transport._headers == {}


@pytest.mark.parametrize(
    "urls",
    [
        (),
        ("http://app.example.test/home",),
        ("https://other.example.test",),
        ("https://app.example.test:444",),
        ("https://app.example.test/one", "https://app.example.test/two"),
    ],
)
def test_attachment_requires_one_matching_https_tab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, urls: tuple[str, ...]) -> None:
    """No match and multiple matching tabs fail while keeping all user-owned resources open.

    Args:
        tmp_path: Temporary directory for Chrome's simulated profile and discovery file.
        monkeypatch: Substitutes a fake browser driver so no Chrome connection is opened.
        urls: URLs of the tabs Chrome reports for the selected browser context.
    """
    profile, pages, context, session, browser, driver = prepare_attachment(tmp_path, monkeypatch, urls)

    with pytest.raises(BrowserError, match="exactly one"):
        BrowserLoginTransport.attach("https://api.example.test/graphql", "POST", login_url="https://app.example.test", profile_directory=profile)

    driver.stop.assert_called_once()
    context.new_cdp_session.assert_not_called()
    for resource in (*pages, context, browser):
        resource.close.assert_not_called()


@pytest.mark.parametrize(
    "contents",
    [
        "",
        "9222\n/devtools/browser/../../secret",
        "65536\n/devtools/browser/token",
        "9222\nws://foreign.test",
        "9222\n/devtools/browser/token\nextra",
        "x" * 1025,
    ],
)
def test_attachment_rejects_untrusted_discovery_before_connect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, contents: str) -> None:
    """Malformed discovery files cannot select a remote host, extra endpoint or oversized input.

    Args:
        tmp_path: Temporary directory for Chrome's simulated profile and discovery file.
        monkeypatch: Substitutes a fake browser driver so no Chrome connection is opened.
        contents: Untrusted text stored in Chrome's discovery file.
    """
    profile, pages, context, session, browser, driver = prepare_attachment(tmp_path, monkeypatch)
    (profile / "DevToolsActivePort").write_text(contents)

    with pytest.raises(BrowserError, match="DevToolsActivePort"):
        BrowserLoginTransport.attach("https://api.example.test/graphql", "POST", login_url="https://app.example.test", profile_directory=profile)

    driver.chromium.connect_over_cdp.assert_not_called()


def test_attachment_startup_failure_detaches_without_closing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Failure after creating a page session releases only that session and the local driver.

    Args:
        tmp_path: Temporary directory for Chrome's simulated profile and discovery file.
        monkeypatch: Substitutes a fake browser driver so no Chrome connection is opened.
    """
    profile, pages, context, session, browser, driver = prepare_attachment(tmp_path, monkeypatch)
    session.send.side_effect = RuntimeError("private diagnostics")

    with pytest.raises(BrowserError) as error:
        BrowserLoginTransport.attach("https://api.example.test/graphql", "POST", login_url="https://app.example.test", profile_directory=profile)

    assert "private" not in str(error.value)
    session.detach.assert_called_once()
    driver.stop.assert_called_once()
    for resource in (pages[0], context, browser):
        resource.close.assert_not_called()


def test_chrome_handoff_prints_safe_control_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """The existing Chrome handoff identifies the failed control step and keeps private diagnostics out of stderr.

    Args:
        tmp_path: Temporary directory for Chrome's simulated profile and discovery file.
        monkeypatch: Substitutes a fake browser driver so no Chrome connection is opened.
        capsys: Captures the safe diagnostic printed to stderr.
    """
    profile, pages, context, session, browser, driver = prepare_attachment(tmp_path, monkeypatch)
    private_url = "https://private.example.test/records?token=fixture-private-token"
    session.send.side_effect = PlaywrightError(f"CDPSession.send: Target page, context or browser has been closed: {private_url}")

    with pytest.raises(BrowserError) as error:
        BrowserSessionHandoff.capture(
            endpoint="https://api.example.test/graphql",
            login_url="https://app.example.test",
            profile_directory=profile,
            body=b'{"operationName":"ReadRecords","query":"query ReadRecords { records { id } }","variables":{}}',
        )
    show_failure(error.value, RequestState(started=True))
    diagnostic = capsys.readouterr().err

    assert "Chrome handoff failed" in diagnostic
    assert "Network.enable" in diagnostic
    assert "Chrome closed the control session" in diagnostic
    assert private_url not in diagnostic
    assert "fixture-private-token" not in diagnostic
    session.send.assert_called_once_with("Network.enable", {})
    session.detach.assert_called_once()
    driver.stop.assert_called_once()
    pages[0].goto.assert_not_called()
    for resource in (pages[0], context, browser):
        resource.close.assert_not_called()


def test_attachment_rejects_writes_without_a_new_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An attached mutation fails before opening a tab or navigating the user's document.

    Args:
        tmp_path: Temporary directory for Chrome's simulated profile and discovery file.
        monkeypatch: Substitutes a fake browser driver so no Chrome connection is opened.
    """
    profile, pages, context, session, browser, driver = prepare_attachment(tmp_path, monkeypatch)
    transport = BrowserLoginTransport.attach("https://api.example.test/graphql", "POST", login_url="https://app.example.test", profile_directory=profile)

    with transport, pytest.raises(BrowserError, match="read"):
        transport.handle_request(httpx.Request("POST", "https://api.example.test/graphql", json={"query": "mutation { changeStatus }"}))

    context.new_page.assert_not_called()
    pages[0].goto.assert_not_called()
    session.detach.assert_called_once()


def test_closed_attachment_cannot_reopen_a_temporary_browser(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reentering after detach fails instead of launching an ordinary login browser.

    Args:
        tmp_path: Temporary directory for Chrome's simulated profile and discovery file.
        monkeypatch: Substitutes a fake browser driver so no Chrome connection is opened.
    """
    profile, pages, context, session, browser, driver = prepare_attachment(tmp_path, monkeypatch)
    launch = Mock(side_effect=AssertionError("Must never launch"))
    monkeypatch.setattr("website_client.session_http.BrowserSession", launch)
    transport = BrowserLoginTransport.attach("https://api.example.test/graphql", "POST", login_url="https://app.example.test", profile_directory=profile)
    transport.close()

    with pytest.raises(BrowserError, match="closed"):
        transport.__enter__()

    launch.assert_not_called()
    driver.stop.assert_called_once()


@pytest.mark.parametrize("error", [KeyboardInterrupt(), TypeError("unsupported keyword"), RuntimeError("private socket details")])
def test_attachment_connection_failure_stops_only_its_driver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: BaseException) -> None:
    """Cancellation and connection errors release the driver and never close user-owned Chrome.

    Args:
        tmp_path: Temporary directory for Chrome's simulated profile and discovery file.
        monkeypatch: Substitutes a fake browser driver so no Chrome connection is opened.
        error: Driver exception to raise while connecting to the Chrome socket.
    """
    profile, pages, context, session, browser, driver = prepare_attachment(tmp_path, monkeypatch)
    driver.chromium.connect_over_cdp.side_effect = error
    expected_error = KeyboardInterrupt if isinstance(error, KeyboardInterrupt) else BrowserError

    with pytest.raises(expected_error) as observed:
        BrowserLoginTransport.attach("https://api.example.test/graphql", "POST", login_url="https://app.example.test", profile_directory=profile)

    if isinstance(error, TypeError):
        assert "Upgrade Playwright" in str(observed.value)
    assert "private socket" not in str(observed.value)
    driver.stop.assert_called_once()
    session.detach.assert_not_called()
    for resource in (*pages, context, browser):
        resource.close.assert_not_called()


def test_attachment_missing_discovery_does_not_start_driver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing Chrome discovery file fails before starting a driver or connecting.

    Args:
        tmp_path: Temporary directory for Chrome's simulated profile and discovery file.
        monkeypatch: Substitutes a fake browser driver so no Chrome connection is opened.
    """
    profile, pages, context, session, browser, driver = prepare_attachment(tmp_path, monkeypatch)
    (profile / "DevToolsActivePort").unlink()

    with pytest.raises(BrowserError, match="DevToolsActivePort"):
        BrowserLoginTransport.attach("https://api.example.test/graphql", "POST", login_url="https://app.example.test", profile_directory=profile)

    driver.chromium.connect_over_cdp.assert_not_called()
    driver.stop.assert_not_called()


def test_attachment_accepts_chrome_permission_socket_without_identifier(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Chrome's consent workflow can publish the bare browser socket instead of a UUID suffix.

    Args:
        tmp_path: Temporary directory for Chrome's simulated profile and discovery file.
        monkeypatch: Substitutes a fake browser driver so no Chrome connection is opened.
    """
    profile, pages, context, session, browser, driver = prepare_attachment(tmp_path, monkeypatch)
    (profile / "DevToolsActivePort").write_text("9222\n/devtools/browser\n")

    with BrowserLoginTransport.attach("https://api.example.test/graphql", "POST", login_url="https://app.example.test", profile_directory=profile):
        pass

    driver.chromium.connect_over_cdp.assert_called_once_with("ws://127.0.0.1:9222/devtools/browser", timeout=120_000, no_defaults=True)
    session.detach.assert_called_once()
    for resource in (*pages, context, browser):
        resource.close.assert_not_called()


def test_attachment_permission_timeout_explains_chrome_allow_and_keeps_browser_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, browser_start_timeout_milliseconds: int = BROWSER_START_TIMEOUT_MILLISECONDS
) -> None:
    """A consent timeout gives bounded Allow instructions and releases only the local driver.

    Args:
        tmp_path: Temporary directory for Chrome's simulated profile and discovery file.
        monkeypatch: Substitutes a fake browser driver so no Chrome connection is opened.
        browser_start_timeout_milliseconds: Time in milliseconds allowed for Chrome to start.
    """
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    profile, pages, context, session, browser, driver = prepare_attachment(tmp_path, monkeypatch)
    driver.chromium.connect_over_cdp.side_effect = PlaywrightTimeoutError("private socket diagnostics")

    with pytest.raises(BrowserError) as observed:
        BrowserLoginTransport.attach("https://api.example.test/graphql", "POST", login_url="https://app.example.test", profile_directory=profile)

    assert "120 seconds" in str(observed.value)
    assert "Allow" in str(observed.value)
    assert "Chrome" in str(observed.value)
    assert "remote debugging permission prompt" in str(observed.value)
    assert "private" not in str(observed.value)
    assert browser_start_timeout_milliseconds == 20_000
    assert driver.chromium.connect_over_cdp.call_args.kwargs["timeout"] == 120_000
    driver.stop.assert_called_once()
    session.detach.assert_not_called()
    for resource in (*pages, context, browser):
        resource.close.assert_not_called()
