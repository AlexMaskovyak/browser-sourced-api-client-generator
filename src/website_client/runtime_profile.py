"""Keep explicitly created login state private and scoped to one service origin."""

import hashlib
import json
import os
import stat
import tempfile
from collections.abc import Collection
from contextlib import contextmanager
from dataclasses import dataclass, field
from ipaddress import ip_address
from pathlib import Path
from typing import NotRequired, Self, TypedDict
from urllib.parse import urlsplit

from filelock import FileLock
from platformdirs import user_state_path
from playwright.sync_api import BrowserContext
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Request, StorageState

from .http_response import AUTHENTICATION_REQUIRED as AUTHENTICATION_REQUIRED
from .http_response import LOGIN_REQUIRED_MESSAGE as LOGIN_REQUIRED_MESSAGE

# A profile contains browser credentials; limit reads and serialize renewals so
# concurrent calls cannot replace each other's refreshed state.
MAX_PROFILE_BYTES = 8 * 1024 * 1024
PROFILE_LOCK_TIMEOUT_SECONDS = 30
ASCII_SPACE_CODEPOINT = 32
SAVED_HEADER_NAMES = frozenset({"apollographql-client-name", "x-role-id"})
MAX_SAVED_HEADER_VALUE_BYTES = 4 * 1024
# Older installed clients use this field in the same private profile.
PROFILE_ENDPOINT_HEADERS_KEY = "graphql_session"


class _KeepEndpointHeaders:
    """Mark a cookie renewal that preserves existing application headers."""


_KEEP_ENDPOINT_HEADERS = _KeepEndpointHeaders()


class _Profile(TypedDict):
    """Private JSON profile fields used by the store."""

    version: NotRequired[int]
    origin: str
    storage_state: StorageState
    graphql_session: NotRequired[object]


class ProfileError(ValueError):
    """A bounded profile diagnostic safe to display."""

    def __init__(self, code: str, *, authentication_required_code: str = AUTHENTICATION_REQUIRED, login_required_message: str = LOGIN_REQUIRED_MESSAGE) -> None:
        """Keep the profile error code available while explaining how to sign in.

        Args:
            code: Fixed profile error code safe to display.
            authentication_required_code: Diagnostic code for a missing or expired private session.
            login_required_message: Recovery text that tells the caller how to renew sign-in.
        """
        self.code = self.diagnostic = code
        super().__init__(f"{code}: {login_required_message}" if code == authentication_required_code else code)


def service_origin(url: str, *, ascii_space_codepoint: int = ASCII_SPACE_CODEPOINT) -> str:
    """Validate an HTTPS URL and return its lowercase host and explicit port.

    Args:
        url: HTTPS service URL to check.
        ascii_space_codepoint: Highest ASCII control or space code point rejected in an HTTPS URL.
    """
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
            or any(ord(c) <= ascii_space_codepoint for c in url)
        ):
            raise ValueError()
        host = parsed.hostname.lower()
        if ":" in host:
            host = "[" + host + "]"
        port = parsed.port
        return f"https://{host}:{port if port is not None else 443}"
    except (ValueError, TypeError):
        raise ProfileError("invalid_service_origin") from None


def endpoint_route(url: str) -> str:
    """Return the HTTPS origin and exact path shared by requests to this endpoint.

    Args:
        url: API request URL to validate. Query parameters do not affect the route.
    """
    origin = service_origin(url)
    if "\\" in url:
        raise ProfileError("invalid_service_origin")
    return origin + (urlsplit(url).path or "/")


def profile_directory(endpoint, directory=None):
    """Resolve an explicit or environment profile path, otherwise hash the service origin."""
    selected = directory or os.environ.get("WEBSITE_CLIENT_PROFILE")
    if selected:
        return Path(selected).expanduser().absolute()
    digest = hashlib.sha256(service_origin(endpoint).encode()).hexdigest()
    return user_state_path("website-client") / "profiles" / digest


def private_path(path, directory=False):
    """Reject paths with the wrong type, another owner or group/other access."""
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(info.st_mode) or info.st_mode & 0o077 or (hasattr(os, "getuid") and info.st_uid != os.getuid()):
        raise ProfileError("unsafe_profile_permissions")


def cookie_applies_to_host(cookie_domain: str, host: str) -> bool:
    """Match a Playwright cookie domain to the hostname used for generated reads.

    Playwright marks domain cookies with a leading dot. A host-only cookie
    stays on its exact host, even when the service is one of its subdomains.
    """
    cookie_domain = cookie_domain.lower()
    if host == cookie_domain.removeprefix("."):
        return True
    if not cookie_domain.startswith(".") or not host.endswith(cookie_domain):
        return False

    # A suffix match is valid for DNS labels only. IP literals require equality.
    try:
        ip_address(host)
    except ValueError:
        return True
    return False


class EndpointHeaderObserver:
    """Observe supported headers on ordinary API calls made by the sign-in website."""

    def __init__(self, website: str, endpoint: str) -> None:
        """Fix the allowed source and destination before browser navigation.

        Args:
            website: HTTPS sign-in website that must own the request's main frame.
            endpoint: Exact HTTPS API route eligible for header capture.
        """
        self._website_origin = service_origin(website)
        self._api_origin = service_origin(endpoint)
        self._endpoint = endpoint_route(endpoint)
        self._values = {}

    def observe(self, request: Request) -> None:
        """Keep only bounded application header values from the specified HTTPS route.

        Args:
            request: Playwright request observed during explicit browser sign-in.
        """
        if request.resource_type not in ("fetch", "xhr") or request.method not in ("GET", "POST") or request.redirected_from is not None:
            return
        try:
            frame = request.frame
            # Only the sign-in website's top-level page may supply session headers.
            # An iframe or a page on another origin can send different credentials.
            if frame != frame.page.main_frame or service_origin(frame.url) != self._website_origin:
                return

            # This profile can replay headers only to the recorded API route.
            # A request to a different path on that API may use a different role.
            if endpoint_route(request.url) != self._endpoint:
                return

            headers = request.all_headers()
        except (PlaywrightError, ProfileError):
            return

        # A sandboxed document can have a matching URL and an opaque browser origin.
        origin_header = headers.get("origin")
        if origin_header is None and self._website_origin != self._api_origin:
            return
        if origin_header is not None and origin_header != self._website_origin.removesuffix(":443"):
            return
        values = _saved_header_values(headers)
        if values:
            # Keep the application identity and role from the same observed request.
            self._values = values

    def saved(self) -> "EndpointProfileHeaders | None":
        """Snapshot the observed values, leaving an empty session without saved headers."""
        if self._values:
            return EndpointProfileHeaders(self._endpoint, self._values)
        return None


@dataclass(frozen=True)
class EndpointProfileHeaders:
    """Pair private application headers with their exact recorded API endpoint."""

    endpoint: str
    values: dict[str, str] = field(repr=False)

    def __post_init__(self) -> None:
        """Normalize the HTTPS route and copy only the supported header values."""
        object.__setattr__(self, "endpoint", endpoint_route(self.endpoint))
        object.__setattr__(self, "values", _saved_header_values(self.values))

    @classmethod
    def from_profile(cls, value: object) -> Self | None:
        """Read optional metadata without rejecting older cookie-only profiles.

        Args:
            value: Optional decoded profile metadata before checking its shape.
        """
        if not isinstance(value, dict):
            return None
        try:
            return cls(value["endpoint"], value["headers"])
        except (KeyError, ProfileError):
            return None


def _saved_header_values(
    headers: object, *, max_saved_header_value_bytes: int = MAX_SAVED_HEADER_VALUE_BYTES, saved_header_names: Collection[str] = SAVED_HEADER_NAMES
) -> dict[str, str]:
    """Select the two supported names and reject values unsafe to send over HTTP.

    Args:
        headers: Header values from a browser request or decoded profile.
        max_saved_header_value_bytes: Maximum byte length of one saved header value.
        saved_header_names: Allowlisted lowercase names for saved application headers.
    """
    if not isinstance(headers, dict):
        return {}
    named_headers = ((name.lower(), value) for name, value in headers.items() if isinstance(name, str))
    supported_headers = ((name, value) for name, value in named_headers if name in saved_header_names and isinstance(value, str))
    printable_headers = (
        (name, value)
        for name, value in supported_headers
        if 0 < len(value) <= max_saved_header_value_bytes and value == value.strip(" ") and all(" " <= character <= "~" for character in value)
    )
    return dict(printable_headers)


class ProfileStore:
    """Lock the load, request and atomic credential renewal as one operation."""

    def __init__(self, endpoint: str, directory: str | os.PathLike[str] | None = None, *, api_endpoint: str | None = None) -> None:
        """Select origin-scoped storage outside the generated package without creating it.

        Args:
            endpoint: HTTPS sign-in website used to scope the profile.
            directory: Optional private profile directory. Omit to use configured or default storage.
            api_endpoint: Additional HTTPS API address whose host may need its own cookies.
        """
        self.origin = service_origin(endpoint)
        self.cookie_hosts = {urlsplit(self.origin).hostname}
        if api_endpoint is not None:
            self.cookie_hosts.add(urlsplit(service_origin(api_endpoint)).hostname)
        self.root = profile_directory(endpoint, directory)
        module_directory = Path(__file__).resolve().parent
        package_root = module_directory.parent if (module_directory.parent / "pyproject.toml").is_file() else module_directory
        if self.root.resolve().is_relative_to(package_root):
            raise ProfileError("profile_inside_package")
        self.path = self.root / "state.json"

    @contextmanager
    def locked(self):
        """Yield this store under a private file lock shared by profile readers and writers."""
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        private_path(self.root, True)
        lock = self.root / "state.lock"
        try:
            descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            private_path(lock)
        else:
            os.close(descriptor)
        with FileLock(lock, timeout=PROFILE_LOCK_TIMEOUT_SECONDS, mode=0o600):
            private_path(lock)
            yield self

    def load(self) -> StorageState:
        """Read the private browser storage state without application headers."""
        return self._read()["storage_state"]

    def load_endpoint(self, endpoint: str, *, profile_endpoint_headers_key: str = PROFILE_ENDPOINT_HEADERS_KEY) -> tuple[StorageState, dict[str, str]]:
        """Return storage state and any saved headers scoped to this exact HTTPS route.

        Args:
            endpoint: HTTPS API route that will receive any saved headers.
            profile_endpoint_headers_key: Name of the stored field for API endpoint headers.
        """
        profile = self._read()
        saved = EndpointProfileHeaders.from_profile(profile.get(profile_endpoint_headers_key))
        headers = saved.values if saved is not None and saved.endpoint == endpoint_route(endpoint) else {}
        return profile["storage_state"], headers

    def _read(self, *, authentication_required_code: str = AUTHENTICATION_REQUIRED, max_profile_bytes: int = MAX_PROFILE_BYTES) -> _Profile:
        """Read a bounded private profile, rejecting missing, malformed or foreign-origin state.

        Args:
            authentication_required_code: Diagnostic code for a missing or expired private session.
            max_profile_bytes: Maximum readable size of a saved profile in bytes.
        """
        try:
            private_path(self.path)
            if self.path.stat().st_size > max_profile_bytes:
                raise ProfileError("invalid_profile")
            value = json.loads(self.path.read_text())
            if value["origin"] != self.origin:
                raise ProfileError("profile_origin_mismatch")
            if not isinstance(value["storage_state"], dict):
                raise ProfileError("invalid_profile")
            return value
        except FileNotFoundError:
            raise ProfileError(authentication_required_code, authentication_required_code=authentication_required_code) from None
        except (KeyError, TypeError, json.JSONDecodeError):
            raise ProfileError("invalid_profile") from None

    def save(
        self,
        state: StorageState,
        *,
        endpoint_headers: EndpointProfileHeaders | _KeepEndpointHeaders | None = _KEEP_ENDPOINT_HEADERS,
        profile_endpoint_headers_key: str = PROFILE_ENDPOINT_HEADERS_KEY,
    ) -> None:
        """Atomically store scoped state, keeping saved headers during cookie renewal.

        Args:
            state: Playwright storage state to filter and store under the profile lock.
            endpoint_headers: Replacement application headers. Pass None to clear them or omit this argument to preserve them.
            profile_endpoint_headers_key: Name of the stored field for API endpoint headers.
        """
        previous = {}
        if self.path.exists() or self.path.is_symlink():
            previous = self._read()
        if isinstance(endpoint_headers, _KeepEndpointHeaders):
            endpoint_headers = EndpointProfileHeaders.from_profile(previous.get(profile_endpoint_headers_key))
        scoped_cookies = [
            cookie for cookie in state.get("cookies", []) if any(cookie_applies_to_host(cookie.get("domain", ""), host) for host in self.cookie_hosts)
        ]
        scoped_origins = [item for item in state.get("origins", []) if service_origin(item["origin"]) == self.origin]
        scoped_state: StorageState = {"cookies": scoped_cookies, "origins": scoped_origins}
        profile: _Profile = {"version": 1, "origin": self.origin, "storage_state": scoped_state}
        if endpoint_headers is not None and endpoint_headers.values:
            profile[profile_endpoint_headers_key] = {"endpoint": endpoint_headers.endpoint, "headers": endpoint_headers.values}
        descriptor, temporary = tempfile.mkstemp(prefix=".state-", dir=self.root)
        try:
            with os.fdopen(descriptor, "w") as stream:
                json.dump(profile, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


def save_browser_profile(
    context: BrowserContext,
    directory: str | os.PathLike[str] | None,
    endpoint: str,
    *,
    api_endpoint: str | None = None,
    endpoint_headers: EndpointProfileHeaders | None = None,
) -> None:
    """Replace the saved session and its application headers after explicit login.

    Args:
        context: Signed-in Playwright browser context to snapshot.
        directory: Private profile directory, or None to use configured or default storage.
        endpoint: HTTPS sign-in website used to scope the profile.
        api_endpoint: Additional HTTPS API address whose host may need its own cookies.
        endpoint_headers: Application headers observed during this sign-in. None clears old values.
    """
    with ProfileStore(endpoint, directory, api_endpoint=api_endpoint).locked() as store:
        store.save(context.storage_state(), endpoint_headers=endpoint_headers)
