"""Manage temporary browser ownership or detach-only attachment through Playwright."""

import os
import re
import selectors
import shutil
import signal
import sys
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, Self
from urllib.parse import urlsplit, urlunsplit

from playwright.sync_api import CDPSession, Page, Request
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

BROWSER_START_TIMEOUT_MILLISECONDS = 20_000
ATTACHMENT_PERMISSION_TIMEOUT_MILLISECONDS = 120_000
NAVIGATION_TIMEOUT_MILLISECONDS = 30_000
EVENT_POLL_SECONDS = 0.1
MAX_ORIGIN_URL_CHARACTERS = 8192
ASCII_SPACE_CODEPOINT = 32
MAX_DEVTOOLS_DISCOVERY_BYTES = 1024

# Chrome defines the fields available to each command and network event.
CDPEventHandler = Callable[[str, dict[str, Any]], None]


class BrowserError(Exception):
    """A bounded message safe to show without browser diagnostics."""


class BrowserControlError(BrowserError):
    """Identify a failed Chrome command without retaining its private diagnostic."""

    def __init__(self, method: str, diagnostic: str) -> None:
        """Map recognized protocol failures to fixed descriptions.

        Args:
            method: Chrome DevTools Protocol command that failed.
            diagnostic: Original browser error text used to choose a safe reason.
        """
        super().__init__("The browser could not complete a control request.")
        self.method = method
        normalized = diagnostic.lower()
        if "target page, context or browser has been closed" in normalized or "session closed" in normalized or "target closed" in normalized:
            self.reason = "Chrome closed the control session"
        elif "invalid interceptionid" in normalized:
            self.reason = "Chrome no longer recognizes the intercepted request"
        elif "frame was detached" in normalized or "frame not found" in normalized:
            self.reason = "Chrome no longer recognizes the selected page frame"
        elif "no resource with given identifier" in normalized or "no data found for resource" in normalized:
            self.reason = "Chrome no longer has the response body"
        else:
            self.reason = "Chrome rejected the control command"


def origin(value):
    """Validate an HTTPS URL and return its lowercase host and effective port.

    Reject embedded credentials, fragments, whitespace/control characters and oversized
    inputs before they can define a browser or request security boundary.
    """
    try:
        if not isinstance(value, str) or len(value) > MAX_ORIGIN_URL_CHARACTERS or any(ord(c) <= ASCII_SPACE_CODEPOINT for c in value):
            raise ValueError()
        parsed = urlsplit(value)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
            raise ValueError()
        return parsed.hostname.lower(), parsed.port or 443
    except (ValueError, TypeError):
        raise BrowserError("Use an HTTPS URL without embedded credentials or a fragment.") from None


class Connection:
    """Adapt Playwright CDP sessions to network capture and request policy.

    Playwright owns protocol framing, response matching and event dispatch.
    This adapter only selects events and bounds user-facing error messages.
    """

    def __init__(self, page: Page, session: CDPSession) -> None:
        """Forward selected CDP network and interception events through one replaceable callback.

        Args:
            page: Playwright page used to keep browser events flowing.
            session: Chrome DevTools Protocol session attached to the page.
        """
        self.page = page
        self.session = session
        self.on_event: CDPEventHandler | None = None
        for method in (
            "Network.requestWillBeSent",
            "Network.responseReceived",
            "Network.responseReceivedExtraInfo",
            "Network.loadingFinished",
            "Network.loadingFailed",
            "Network.requestServedFromCache",
            "Fetch.requestPaused",
            "Network.webSocketCreated",
            "Network.webTransportCreated",
        ):
            # Capture each method name now so later callbacks keep their own event type.
            session.on(method, lambda params, name=method: self._event(name, params))

    def _event(self, method, params):
        """Deliver a selected protocol event only while a consumer callback is installed."""
        if self.on_event:
            self.on_event(method, params)

    def call(self, method: str, params: dict[str, object] | None = None) -> dict[str, Any]:
        """Send a CDP command, preserving cancellation but replacing browser error details.

        Args:
            method: Chrome DevTools Protocol command to send.
            params: Command-specific fields. Omit these for a command without inputs.
        """
        try:
            return self.session.send(method, params or {})
        except KeyboardInterrupt:
            raise
        except Exception as error:
            raise BrowserControlError(method, str(error)) from None

    def pump(self, timeout=EVENT_POLL_SECONDS):
        """Wait through Playwright so browser events continue dispatching during terminal waits."""
        self.page.wait_for_timeout(timeout * 1000)

    def close(self):
        """Remove the consumer callback and detach this page-specific CDP session."""
        self.on_event = None
        self.session.detach()

    def __repr__(self):
        """Return a fixed description that exposes no page or protocol session details."""
        return "<BrowserConnection private>"


def find_browser(name, explicit=None):
    """Find Chrome/Chromium, or validate an explicit absolute executable path."""
    if explicit:
        path = Path(explicit).expanduser()
        if path.is_absolute() and path.is_file() and os.access(path, os.X_OK):
            return str(path)
        raise BrowserError("The --browser-path must name an existing executable using its absolute path.")
    if name not in {"chrome", "chromium"}:
        raise BrowserError("Choose chrome or chromium.")
    if sys.platform == "win32" and name == "chrome":
        candidates = [
            str(Path(os.environ.get(root, "")) / "Google/Chrome/Application/chrome.exe") for root in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")
        ]
    elif name == "chrome":
        candidates = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "google-chrome",
            "google-chrome-stable",
        ]
    else:
        candidates = [
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            "chromium",
            "chromium-browser",
        ]
    for candidate in candidates:
        found = shutil.which(candidate)
        if found:
            return found
    raise BrowserError("Browser not found. Install Chrome or Chromium, or supply --browser-path.")


class BrowserSession:
    """Keep an owned browser alive until the caller exits its context manager."""

    def __init__(
        self,
        url: str,
        browser: str = "chrome",
        browser_path: str | os.PathLike[str] | None = None,
        on_event: CDPEventHandler | None = None,
        block_service_workers: bool = False,
        *,
        on_request: Callable[[Request], None] | None = None,
    ) -> None:
        """Validate the website and executable and stage ownership of a temporary browser.

        No browser is launched until context entry; an optional network listener is
        installed before the first navigation.

        Args:
            url: HTTPS website to open in the temporary browser.
            browser: Chrome or Chromium executable to find when no path is supplied.
            browser_path: Optional absolute path to the browser executable.
            on_event: Optional callback for selected Chrome network events.
            block_service_workers: Block service workers when starting the browser.
            on_request: Optional Playwright request listener installed before navigation.
        """
        self._origin = origin(url)
        self._url = url
        self._executable = find_browser(browser, browser_path)
        self._profile = None
        self._connection = None
        self._playwright = None
        self._context = None
        self._page = None
        self._signals = {}
        self._cancelled = False
        self._on_event = on_event
        self._block_service_workers = block_service_workers
        self._on_request = on_request

    def __repr__(self):
        """Return a fixed session description without URLs or authentication state."""
        return "<BrowserSession temporary; credentials not exported>"

    def __enter__(
        self,
        *,
        browser_start_timeout_milliseconds: int = BROWSER_START_TIMEOUT_MILLISECONDS,
        navigation_timeout_milliseconds: int = NAVIGATION_TIMEOUT_MILLISECONDS,
    ) -> Self:
        """Launch an isolated visible browser, attach observation and navigate to the website.

        Block downloads and optionally service workers. On startup failure, release the
        profile, driver and signal handlers before reporting a bounded error.

        Args:
            browser_start_timeout_milliseconds: Time in milliseconds allowed for Chrome to start.
            navigation_timeout_milliseconds: Time in milliseconds allowed for browser navigation.
        """
        try:
            if threading.current_thread() is threading.main_thread():
                for event in (signal.SIGINT, signal.SIGTERM):
                    self._signals[event] = signal.signal(event, self._cancel)

            self._profile = tempfile.TemporaryDirectory(prefix="website-client-browser-")
            self._playwright = sync_playwright().start()
            self._context = self._playwright.chromium.launch_persistent_context(
                self._profile.name,
                executable_path=self._executable,
                headless=False,
                chromium_sandbox=True,
                accept_downloads=False,
                service_workers="block" if self._block_service_workers else "allow",
                timeout=browser_start_timeout_milliseconds,
                handle_sigint=False,
                handle_sigterm=False,
                handle_sighup=False,
            )

            self._page = self._context.pages[0] if self._context.pages else self._context.new_page()

            self._connection = self.connection_for(self._page)
            self._connection.call("Browser.setDownloadBehavior", {"behavior": "deny"})
            if self._on_event:
                self._connection.on_event = self._on_event
                self._connection.call("Network.enable")
            if self._on_request is not None:
                self._page.on("request", self._on_request)

            self._page.goto(
                self._url,
                wait_until="domcontentloaded",
                timeout=navigation_timeout_milliseconds,
            )
            return self
        except (KeyboardInterrupt, BrowserError):
            self.close()
            raise
        except Exception:
            self.close()
            raise BrowserError("Could not start the browser session. Check the browser installation and retry.") from None

    def _cancel(self, *_args):
        """Defer signal cancellation to the next browser liveness check."""
        self._cancelled = True

    def connection_for(self, page):
        """Create a page-specific CDP adapter within this session's owned browser context."""
        return Connection(page, self._context.new_cdp_session(page))

    def current_url(self):
        """Check liveness and read the current frame URL directly from Chrome."""
        self._check()
        # Enter can arrive between event dispatches. Read Chrome's current frame
        # rather than treating Playwright's cached URL as the login result.
        return self._connection.call("Page.getFrameTree")["frameTree"]["frame"]["url"]

    def _check(self):
        """Raise cancellation or a bounded error if the owned page is no longer available."""
        if self._cancelled:
            raise KeyboardInterrupt()
        if self._page is None or self._page.is_closed():
            raise BrowserError("The login browser closed. Start a fresh command to retry.")

    def dashboard_links(self):
        """Snapshot the document address and resolved anchor URLs without following them."""
        snapshot_script = Path(__file__).with_name("dashboard_links.js").read_text(encoding="utf-8")
        return self._page.evaluate(snapshot_script)

    def save_session_state(self, directory):
        """Save this fresh site's confirmed authentication outside generated code."""
        from .runtime_profile import save_browser_profile

        self._check()
        save_browser_profile(self._context, directory, self._url)

    def observe_network(self, callback):
        """Install passive capture before opening and navigating this browser."""
        if self._context is not None:
            raise BrowserError("Install network capture before opening the browser.")
        self._on_event = callback

    def wait_for_enter(self, prompt, input_stream=None, output_stream=None, poll=None):
        """Wait for interactive confirmation while dispatching browser events or a poll callback.

        Reject piped input and terminal closure; keep browser cancellation and liveness
        checks active throughout the Windows or selector-based terminal loop.
        """
        incoming = sys.stdin if input_stream is None else input_stream
        outgoing = sys.stderr if output_stream is None else output_stream
        if not incoming.isatty():
            raise BrowserError("Login requires an interactive terminal, without piped input.")

        print(prompt, file=outgoing, flush=True)
        try:
            if sys.platform == "win32":
                import msvcrt

                while True:
                    self.current_url()
                    if poll:
                        poll()
                    else:
                        self._connection.pump()

                    if not msvcrt.kbhit():
                        continue
                    key = msvcrt.getwch()
                    if key == "\x03":
                        raise KeyboardInterrupt()
                    if key in {"\r", "\n"}:
                        return
            else:
                with selectors.DefaultSelector() as terminal:
                    terminal.register(incoming, selectors.EVENT_READ)
                    while True:
                        self.current_url()
                        if poll:
                            poll()
                        else:
                            self._connection.pump()

                        if not terminal.select(timeout=EVENT_POLL_SECONDS):
                            continue
                        if not incoming.readline():
                            raise BrowserError("Terminal input closed. Start a fresh command to retry.")
                        return
        except (BrowserError, KeyboardInterrupt):
            raise
        except Exception:
            raise BrowserError("The browser session ended unexpectedly. Start a fresh command to retry.") from None

    def confirm_login(self, input_stream=None, output_stream=None, prompt=None):
        """Accept user confirmation only on the website origin outside recognizable login UI.

        The result records user-confirmed authentication, not a verified API request.
        """
        self.wait_for_enter(
            prompt
            or "Log in in the browser, including verification codes. Return to the requested website, " "then press Enter here to finish. Ctrl+C cancels.",
            input_stream,
            output_stream,
        )
        try:
            current_frame_url = self.current_url()
            final_path_segment = urlsplit(current_frame_url).path.rstrip("/").split("/")[-1].lower()
            if origin(current_frame_url) != self._origin or final_path_segment in {"login", "signin", "sign-in", "sign_in", "mfa"} or self._password_visible():
                raise BrowserError("Login is not complete. Sign in and return to the requested website before confirming.")
        except (BrowserError, KeyboardInterrupt):
            raise
        except Exception:
            raise BrowserError("The browser session ended unexpectedly. Start a fresh command to retry.") from None
        return {
            "sessionReady": True,
            "authentication": "user-confirmed",
            "apiVerified": False,
        }

    def _password_visible(self):
        """Detect visible password inputs without reading their values."""
        return self._page.locator('input[type="password"]:visible').count() > 0

    def close(self):
        """Best-effort close owned resources, remove the temporary profile and restore signals.

        A disconnected browser must not prevent driver/profile cleanup or restoration
        of the caller's signal handlers.
        """
        try:
            for resource, action in (
                (self._context, "close"),
                (self._playwright, "stop"),
                (self._profile, "cleanup"),
            ):
                if resource is None:
                    continue
                try:
                    getattr(resource, action)()
                except Exception:
                    pass
        finally:
            self._connection = None
            self._context = None
            self._page = None
            self._playwright = None
            self._profile = None
            for event, previous in self._signals.items():
                signal.signal(event, previous)
            self._signals.clear()

    def __exit__(self, *_args):
        """Release the owned browser resources when leaving the context manager."""
        self.close()


class AttachedBrowserSession:
    """Own only a driver and protocol session connected to an existing Chrome page."""

    def __init__(self, url: str, profile_directory: str | os.PathLike[str], on_event: CDPEventHandler | None) -> None:
        """Stage a loopback attachment without inspecting credentials or launching Chrome.

        Args:
            url: HTTPS address whose origin must match exactly one open tab.
            profile_directory: Absolute Chrome user-data directory containing DevToolsActivePort.
            on_event: Optional callback for selected Chrome network events.
        """
        self._origin = origin(url)
        self._url = url
        self._endpoint = _published_browser_socket(profile_directory)
        self._on_event = on_event
        self._playwright = self._context = self._page = self._connection = None

    def __enter__(self, *, attachment_permission_timeout_milliseconds: int = ATTACHMENT_PERMISSION_TIMEOUT_MILLISECONDS) -> Self:
        """Select one existing HTTPS tab and install observation before returning.

        Args:
            attachment_permission_timeout_milliseconds: Time in milliseconds to wait for Chrome attachment permission.
        """
        try:
            self._playwright = sync_playwright().start()
            try:
                browser = self._playwright.chromium.connect_over_cdp(
                    self._endpoint,
                    timeout=attachment_permission_timeout_milliseconds,
                    no_defaults=True,
                )
            except PlaywrightTimeoutError:
                raise BrowserError(
                    "Chrome attachment timed out after 120 seconds. Retry attachment, then click Allow in Chrome's remote debugging permission prompt within 120 seconds."
                ) from None
            except TypeError:
                raise BrowserError("Chrome attachment requires Playwright 1.61 or newer. Upgrade Playwright in this client's Python environment.") from None

            matches = [(context, page) for context in browser.contexts for page in context.pages if _matches_page_origin(page.url, self._origin)]
            if len(matches) != 1:
                raise BrowserError("Keep exactly one existing HTTPS tab open for the declared login origin, then retry attachment.")
            self._context, self._page = matches[0]
            self._connection = Connection(self._page, self._context.new_cdp_session(self._page))
            self._connection.on_event = self._on_event
            self._connection.call("Network.enable")
            return self
        except BaseException as error:
            self.close()
            if isinstance(error, (BrowserError, KeyboardInterrupt, SystemExit)):
                raise
            raise BrowserError("Could not attach to existing Chrome. Check remote debugging permission and the supplied user-data directory.") from None

    def _check(self) -> None:
        """Stop the read when the user closes the selected page."""
        if self._page is None or self._page.is_closed():
            raise BrowserError("The attached Chrome tab closed. Open the application tab and attach again.")

    def close(self) -> None:
        """Detach our protocol session and driver while preserving every user-owned resource."""
        for resource, action in ((self._connection, "close"), (self._playwright, "stop")):
            if resource is None:
                continue
            try:
                getattr(resource, action)()
            except BaseException:
                # Cancellation must not leave the local driver attached or close Chrome.
                pass
        self._connection = self._playwright = self._context = self._page = None

    def __exit__(self, *_args: object) -> None:
        """Detach without closing the browser, context or page on every outcome.

        Args:
            _args: Context-manager exception details. Cleanup is the same for every outcome.
        """
        self.close()


def _published_browser_socket(profile_directory: str | os.PathLike[str], *, max_devtools_discovery_bytes: int = MAX_DEVTOOLS_DISCOVERY_BYTES) -> str:
    """Read only Chrome's bounded discovery file and construct a loopback-only socket.

    Args:
        profile_directory: Absolute Chrome user-data directory containing DevToolsActivePort.
        max_devtools_discovery_bytes: Maximum readable size of Chrome's endpoint discovery file in bytes.
    """
    try:
        directory = Path(profile_directory).expanduser()
        if not directory.is_absolute():
            raise ValueError()
        discovery = directory / "DevToolsActivePort"
        if discovery.is_symlink() or not discovery.is_file():
            raise ValueError()
        with discovery.open("rb") as source:
            contents = source.read(max_devtools_discovery_bytes + 1)
        if len(contents) > max_devtools_discovery_bytes:
            raise ValueError()
        lines = contents.decode("ascii").splitlines()
        if len(lines) != 2 or not re.fullmatch(r"[0-9]{1,5}", lines[0]):
            raise ValueError()
        port = int(lines[0])
        if not 1 <= port <= 65535 or not re.fullmatch(r"/devtools/browser(?:/[A-Za-z0-9-]+)?", lines[1]):
            raise ValueError()
        return f"ws://127.0.0.1:{port}{lines[1]}"
    except (OSError, ValueError, TypeError):
        raise BrowserError("Chrome did not publish a valid DevToolsActivePort. Enable remote debugging and supply its absolute user-data directory.") from None


def _matches_page_origin(url: str, expected: tuple[str, int]) -> bool:
    """Ignore unrelated browser pages while matching the HTTPS origin and effective port.

    Args:
        url: Open tab address, which may contain a fragment.
        expected: Lowercase HTTPS hostname and effective port to match.
    """
    try:
        return origin(urlunsplit(urlsplit(url)._replace(fragment=""))) == expected
    except BrowserError:
        return False
