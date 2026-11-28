"""Keep explicitly created login state private and scoped to one service origin."""

from contextlib import contextmanager
import hashlib
from ipaddress import ip_address
import json
import os
from pathlib import Path
import stat
import tempfile
from urllib.parse import urlsplit

from filelock import FileLock
from platformdirs import user_state_path


# A profile contains browser credentials; limit reads and serialize renewals so
# concurrent calls cannot replace each other's refreshed state.
MAX_PROFILE_BYTES = 8 * 1024 * 1024
PROFILE_LOCK_TIMEOUT_SECONDS = 30
ASCII_SPACE_CODEPOINT = 32


class ProfileError(ValueError):
    """A bounded profile diagnostic safe to display."""


def service_origin(url):
    """Validate an HTTPS URL and return its lowercase host and explicit port."""
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.fragment
            or any(ord(c) <= ASCII_SPACE_CODEPOINT for c in url)
        ):
            raise ValueError()
        host = parsed.hostname.lower()
        if ":" in host:
            host = "[" + host + "]"
        return f"https://{host}:{parsed.port or 443}"
    except (ValueError, TypeError):
        raise ProfileError("invalid_service_origin") from None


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
    if (
        not expected(info.st_mode)
        or info.st_mode & 0o077
        or (hasattr(os, "getuid") and info.st_uid != os.getuid())
    ):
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


class ProfileStore:
    """Lock the load, request and atomic credential renewal as one operation."""

    def __init__(self, endpoint, directory=None):
        """Select origin-scoped storage outside the generated package without creating it."""
        self.origin = service_origin(endpoint)
        self.root = profile_directory(endpoint, directory)
        module_directory = Path(__file__).resolve().parent
        package_root = (
            module_directory.parent
            if (module_directory.parent / "pyproject.toml").is_file()
            else module_directory
        )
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
        """Read bounded private storage state, rejecting missing, malformed or foreign-origin profiles."""
        try:
            private_path(self.path)
            if self.path.stat().st_size > MAX_PROFILE_BYTES:
                raise ProfileError("invalid_profile")
            value = json.loads(self.path.read_text())
            if value["origin"] != self.origin:
                raise ProfileError("profile_origin_mismatch")
            return value["storage_state"]
        except FileNotFoundError:
            raise ProfileError("authentication_required") from None
        except (KeyError, TypeError, json.JSONDecodeError):
            raise ProfileError("invalid_profile") from None

    def save(self, state):
        """Atomically replace state after retaining only cookies and storage for this origin."""
        if self.path.exists() or self.path.is_symlink():
            self.load()
        host = urlsplit(self.origin).hostname
        state = {
            "cookies": [
                cookie
                for cookie in state.get("cookies", [])
                if cookie_applies_to_host(cookie.get("domain", ""), host)
            ],
            "origins": [
                item
                for item in state.get("origins", [])
                if service_origin(item["origin"]) == self.origin
            ],
        }
        descriptor, temporary = tempfile.mkstemp(prefix=".state-", dir=self.root)
        try:
            with os.fdopen(descriptor, "w") as stream:
                json.dump(
                    {"version": 1, "origin": self.origin, "storage_state": state},
                    stream,
                )
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


def save_browser_profile(context, directory, endpoint):
    """Save only a fresh, explicitly confirmed login session for this origin."""
    with ProfileStore(endpoint, directory).locked() as store:
        store.save(context.storage_state())
