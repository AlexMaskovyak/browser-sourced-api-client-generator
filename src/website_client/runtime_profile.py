"""Keep explicitly created login state private and scoped to one service origin."""

import hashlib
import json
import os
import stat
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit

from filelock import FileLock
from platformdirs import user_state_path
from playwright.sync_api import Error as PlaywrightError

# A profile contains browser credentials; limit reads and serialize renewals so
# concurrent calls cannot replace each other's refreshed state.
MAX_PROFILE_BYTES = 8 * 1024 * 1024
PROFILE_LOCK_TIMEOUT_SECONDS = 30
ASCII_SPACE_CODEPOINT = 32
AUTHENTICATION_REQUIRED = "authentication_required"
LOGIN_REQUIRED_MESSAGE = "Run the installed client's login command."
SAVED_HEADER_NAMES = frozenset({"apollographql-client-name", "x-role-id"})
MAX_SAVED_HEADER_VALUE_BYTES = 4 * 1024
_KEEP_ENDPOINT_HEADERS = object()
# Older installed clients use this field in the same private profile.
PROFILE_ENDPOINT_HEADERS_KEY = "graphql_session"


class ProfileError(ValueError):
    """A bounded profile diagnostic safe to display."""

    def __init__(self, code):
        """Keep the profile error code available while explaining how to sign in."""
        self.code = self.diagnostic = code
        super().__init__(f"{code}: {LOGIN_REQUIRED_MESSAGE}" if code == AUTHENTICATION_REQUIRED else code)


def service_origin(url):
    """Validate an HTTPS URL and return its lowercase host and explicit port."""
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
            or any(ord(c) <= ASCII_SPACE_CODEPOINT for c in url)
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
    """Return the HTTPS origin and exact path shared by requests to this endpoint."""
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

    def __init__(self, website: str, endpoint: str):
        """Fix the allowed source and destination before browser navigation."""
        self._website_origin = service_origin(website)
        self._api_origin = service_origin(endpoint)
        self._endpoint = endpoint_route(endpoint)
        self._values = {}

    def observe(self, request):
        """Keep only bounded application header values from the specified HTTPS route."""
        if request.resource_type not in ("fetch", "xhr") or request.method not in ("GET", "POST") or request.redirected_from is not None:
            return
        try:
            frame = request.frame
            if frame != frame.page.main_frame or service_origin(frame.url) != self._website_origin:
                return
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

    def saved(self):
        """Snapshot the observed values, leaving an empty session without saved headers."""
        if self._values:
            return EndpointProfileHeaders(self._endpoint, self._values)
        return None


@dataclass(frozen=True)
class EndpointProfileHeaders:
    """Pair private application headers with their exact recorded API endpoint."""

    endpoint: str
    values: dict[str, str] = field(repr=False)

    def __post_init__(self):
        """Normalize the HTTPS route and copy only the supported header values."""
        object.__setattr__(self, "endpoint", endpoint_route(self.endpoint))
        object.__setattr__(self, "values", _saved_header_values(self.values))

    @classmethod
    def from_profile(cls, value):
        """Read optional metadata without rejecting older cookie-only profiles."""
        if not isinstance(value, dict):
            return None
        try:
            return cls(value["endpoint"], value["headers"])
        except (KeyError, ProfileError):
            return None


def _saved_header_values(headers):
    """Select the two supported names and reject values unsafe to send over HTTP."""
    if not isinstance(headers, dict):
        return {}
    return {
        name.lower(): value
        for name, value in headers.items()
        if isinstance(name, str)
        and name.lower() in SAVED_HEADER_NAMES
        and isinstance(value, str)
        and 0 < len(value) <= MAX_SAVED_HEADER_VALUE_BYTES
        and value == value.strip(" ")
        and all(" " <= character <= "~" for character in value)
    }


class ProfileStore:
    """Lock the load, request and atomic credential renewal as one operation."""

    def __init__(self, endpoint, directory=None, *, api_endpoint=None):
        """Select origin-scoped storage outside the generated package without creating it."""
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

    def load(self):
        """Read the private browser storage state without application headers."""
        return self._read()["storage_state"]

    def load_endpoint(self, endpoint):
        """Return storage state and any saved headers scoped to this exact HTTPS route."""
        profile = self._read()
        saved = EndpointProfileHeaders.from_profile(profile.get(PROFILE_ENDPOINT_HEADERS_KEY))
        headers = saved.values if saved is not None and saved.endpoint == endpoint_route(endpoint) else {}
        return profile["storage_state"], headers

    def _read(self):
        """Read a bounded private profile, rejecting missing, malformed or foreign-origin state."""
        try:
            private_path(self.path)
            if self.path.stat().st_size > MAX_PROFILE_BYTES:
                raise ProfileError("invalid_profile")
            value = json.loads(self.path.read_text())
            if value["origin"] != self.origin:
                raise ProfileError("profile_origin_mismatch")
            if not isinstance(value["storage_state"], dict):
                raise ProfileError("invalid_profile")
            return value
        except FileNotFoundError:
            raise ProfileError(AUTHENTICATION_REQUIRED) from None
        except (KeyError, TypeError, json.JSONDecodeError):
            raise ProfileError("invalid_profile") from None

    def save(self, state, *, endpoint_headers=_KEEP_ENDPOINT_HEADERS):
        """Atomically store scoped state, keeping saved headers during cookie renewal."""
        previous = {}
        if self.path.exists() or self.path.is_symlink():
            previous = self._read()
        if endpoint_headers is _KEEP_ENDPOINT_HEADERS:
            endpoint_headers = EndpointProfileHeaders.from_profile(previous.get(PROFILE_ENDPOINT_HEADERS_KEY))
        state = {
            "cookies": [
                cookie for cookie in state.get("cookies", []) if any(cookie_applies_to_host(cookie.get("domain", ""), host) for host in self.cookie_hosts)
            ],
            "origins": [item for item in state.get("origins", []) if service_origin(item["origin"]) == self.origin],
        }
        profile = {"version": 1, "origin": self.origin, "storage_state": state}
        if endpoint_headers is not None and endpoint_headers.values:
            profile[PROFILE_ENDPOINT_HEADERS_KEY] = {"endpoint": endpoint_headers.endpoint, "headers": endpoint_headers.values}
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


def save_browser_profile(context, directory, endpoint, *, api_endpoint=None, endpoint_headers=None):
    """Replace the saved session and its application headers after explicit login."""
    with ProfileStore(endpoint, directory, api_endpoint=api_endpoint).locked() as store:
        store.save(context.storage_state(), endpoint_headers=endpoint_headers)
