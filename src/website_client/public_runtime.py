"""Call the upstream SDK through an origin-scoped, browser-free authenticated transport."""

import importlib
import json
from collections.abc import Collection, Iterable, Mapping
from contextlib import closing
from http.cookiejar import Cookie, CookieJar, DefaultCookiePolicy, eff_request_host
from importlib.resources import files
from os import PathLike
from typing import cast
from urllib.request import Request

import httpx

from .http_response import MAX_RESPONSE_BYTES, ResponseTooLarge, decoded_response, read_decoded_response_body
from .runtime_profile import AUTHENTICATION_REQUIRED, LOGIN_REQUIRED_MESSAGE, ProfileStore, StorageState, cookie_applies_to_host, service_origin

REQUEST_TIMEOUT_SECONDS = 30
TRANSPORT_HEADERS = frozenset({"host", "cookie", "content-length", "connection", "accept-encoding", "transfer-encoding"})


class OperationError(RuntimeError):
    """A bounded failure with no credentials or response body."""

    def __init__(
        self,
        code: str,
        status: int | None = None,
        *,
        authentication_required_code: str = AUTHENTICATION_REQUIRED,
        login_required_message: str = LOGIN_REQUIRED_MESSAGE,
    ) -> None:
        """Attach an optional HTTP status to a credential-free error code.

        Args:
            code: Fixed error code safe to display.
            status: HTTP response status when the server returned one.
            authentication_required_code: Diagnostic code for a missing or expired private session.
            login_required_message: Recovery text that tells the caller how to renew sign-in.
        """
        self.code = code
        self.diagnostic = code + (f" (HTTP {status})" if status is not None else "")
        super().__init__(f"{self.diagnostic}: {login_required_message}" if code == authentication_required_code else self.diagnostic)
        self.http_status = status


class SavedSessionCookies(httpx.Cookies):
    """Use the API's scoped cookies while retaining the rest of the saved profile."""

    def __init__(self, state: StorageState, endpoint: str) -> None:
        """Load cookies for the recorded API into a strict HTTP cookie jar.

        Args:
            state: Private storage state previously saved by login or a successful read.
            endpoint: Recorded HTTPS API address for this read.
        """
        self.state = state
        api_url = httpx.URL(endpoint)
        self.host = api_url.raw_host.decode("ascii")
        # CookieJar uses an effective host name for host-only cookies, such as
        # localhost.local for localhost. The saved profile keeps the real host.
        _, self.cookie_jar_host = eff_request_host(Request(str(api_url)))
        self.other_cookies = []
        policy = DefaultCookiePolicy(strict_ns_domain=DefaultCookiePolicy.DomainStrictNonDomain)
        super().__init__(CookieJar(policy=policy))

        for saved_cookie in state.get("cookies", []):
            saved_domain = saved_cookie["domain"]
            if not cookie_applies_to_host(saved_domain, self.host):
                # Preserve cookies used by the sign-in site without loading them
                # into the cookie jar that sends requests to the API.
                self.other_cookies.append(saved_cookie)
                continue

            # Login stores domain cookies with a leading dot. Host-only
            # cookies stay on the exact host even when its subdomains match.
            domain_cookie = saved_domain.startswith(".")
            domain = saved_domain.lower() if domain_cookie else self.cookie_jar_host

            # The login snapshot uses -1 for a session cookie. CookieJar uses
            # None for the same lifetime, so it must not treat -1 as expired.
            expiration = saved_cookie.get("expires", -1)
            attributes: dict[str, str | None] = {"SameSite": saved_cookie.get("sameSite", "Lax")}
            if saved_cookie.get("httpOnly"):
                attributes["HttpOnly"] = None
            self.jar.set_cookie(
                Cookie(
                    version=0,
                    name=saved_cookie["name"],
                    value=saved_cookie["value"],
                    port=None,
                    port_specified=False,
                    domain=domain,
                    domain_specified=domain_cookie,
                    domain_initial_dot=domain_cookie,
                    path=saved_cookie.get("path") or "/",
                    path_specified=True,
                    secure=saved_cookie.get("secure", False),
                    expires=int(expiration) if expiration >= 0 else None,
                    discard=expiration < 0,
                    comment=None,
                    comment_url=None,
                    rest=attributes,
                )
            )

    def storage_state(self) -> StorageState:
        """Keep unchanged browser state and export renewed cookies in login's format."""
        self.jar.clear_expired_cookies()
        updated_cookies = []
        for cookie in self.jar:
            domain = "." + cookie.domain.lstrip(".") if cookie.domain_specified else self.host
            # CookieJar's attribute accessors are case-sensitive, but Set-Cookie
            # attribute names and SameSite values are case-insensitive.
            attributes = {name.lower(): value for name, value in cookie._rest.items()}
            same_site = (attributes.get("samesite") or "").title()
            updated_cookies.append(
                {
                    "name": cookie.name,
                    "value": cookie.value,
                    "domain": domain,
                    "path": cookie.path,
                    "expires": cookie.expires if cookie.expires is not None else -1,
                    "secure": cookie.secure,
                    "httpOnly": "httponly" in attributes,
                    "sameSite": same_site if same_site in {"Strict", "None"} else "Lax",
                }
            )
        return {**self.state, "cookies": self.other_cookies + updated_cookies}


class ProfileTransport(httpx.HTTPTransport):
    """Send saved-session requests through HTTPX within a recorded HTTPS origin."""

    def __init__(
        self,
        cookies: SavedSessionCookies,
        endpoint: str,
        *,
        allowed_methods: Iterable[str] = ("GET",),
        max_response_bytes: int = MAX_RESPONSE_BYTES,
    ) -> None:
        """Configure the scoped cookie jar and a verified HTTPS transport with no retries.

        Args:
            cookies: Profile cookies selected for the recorded API.
            endpoint: HTTPS address whose origin may receive requests.
            allowed_methods: HTTP methods the transport is allowed to send.
            max_response_bytes: Maximum transfer and decoded response size in bytes.
        """
        self.cookies = cookies
        self.origin = service_origin(endpoint)
        self.allowed_methods = frozenset(allowed_methods)
        self.max_response_bytes = max_response_bytes
        super().__init__()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        """Send one authorized request and return a response bounded by decoded size.

        Args:
            request: HTTPX request to validate before sending profile cookies.
        """
        if request.method not in self.allowed_methods or service_origin(str(request.url)) != self.origin:
            raise OperationError("request_outside_supported_scope")

        try:
            outgoing_request = _request_with_transport_headers(request)
            # HTTPX can copy cookies without their policy. Apply the strict jar
            # after rebuilding the request so caller headers cannot override it.
            self.cookies.set_cookie_header(outgoing_request)
            with closing(super().handle_request(outgoing_request)) as response:
                # Content-Length describes the transfer on the wire. A compressed
                # response can pass this check and still exceed the decoded limit.
                declared_length = response.headers.get("content-length")
                if declared_length and int(declared_length) > self.max_response_bytes:
                    raise OperationError("response_too_large")

                response_body = read_decoded_response_body(response, max_response_bytes=self.max_response_bytes)
                response_headers = ({"name": name, "value": value} for name, value in response.headers.multi_items())
                return decoded_response(request, response.status_code, response_headers, response_body)
        except ResponseTooLarge:
            raise OperationError("response_too_large") from None
        except httpx.HTTPError:
            # HTTP client errors can include private request details.
            pass
        raise OperationError("request_failed") from None


class OpenAPIProfileTransport(ProfileTransport):
    """Keep saved-session REST requests inside the selected API base path."""

    def __init__(self, cookies: SavedSessionCookies, endpoint: str, *, max_response_bytes: int = MAX_RESPONSE_BYTES) -> None:
        """Keep the base path with a trailing slash to check complete path segments.

        Args:
            cookies: Profile cookies selected for the recorded API.
            endpoint: HTTPS API base address, including the allowed path prefix.
            max_response_bytes: Maximum transfer and decoded response size in bytes.
        """
        super().__init__(cookies, endpoint, max_response_bytes=max_response_bytes)
        path = httpx.URL(endpoint).raw_path
        self.base_path = path if path.endswith(b"/") else path + b"/"

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        """Reject paths that leave the recorded API before sending cookies.

        Args:
            request: HTTPX request whose path must stay under the saved API base.
        """
        path = request.url.raw_path.partition(b"?")[0]
        decoded_segments = request.url.path.replace("\\", "/").split("/")
        if not path.startswith(self.base_path) or {".", ".."}.intersection(decoded_segments):
            raise OperationError("request_outside_supported_scope")
        return super().handle_request(request)


class PublicClient:
    """Use this package's recorded service and a private machine login profile."""

    def __init__(self, *, profile: str | PathLike[str] | None = None) -> None:
        """Use the recorded service and read credentials only when an operation runs.

        Args:
            profile: Private saved-session directory. Omit to use the configured profile.
        """
        self._profile = profile

    def _execute(
        self,
        name: str,
        arguments: Mapping[str, object],
        *,
        timeout_seconds: float = REQUEST_TIMEOUT_SECONDS,
        authentication_required_code: str = AUTHENTICATION_REQUIRED,
    ) -> object:
        """Validate path arguments and save refreshed session state after a successful SDK read.

        Reject empty and dot-segment path values before HTTPX can change the request path.

        Args:
            name: Recorded public Python method name.
            arguments: Keyword values to pass to the upstream OpenAPI request method.
            timeout_seconds: Timeout in seconds for the HTTP client.
            authentication_required_code: Diagnostic code for a missing or expired private session.
        """
        metadata = json.loads(files(__package__).joinpath("_public.json").read_text())
        website = metadata["website"]
        endpoint = metadata.get("apiBaseUrl", website)
        operation = metadata["operations"][name]
        _validate_path_arguments(operation["parameters"], arguments)

        module = importlib.import_module(operation["module"])
        upstream = importlib.import_module(__package__ + ".client").Client
        store = ProfileStore(website, self._profile, api_endpoint=endpoint)
        with store.locked():
            cookies = SavedSessionCookies(store.load(), endpoint)
            transport = OpenAPIProfileTransport(cookies, endpoint)
            with httpx.Client(
                base_url=endpoint,
                cookies=cookies.jar,
                transport=transport,
                follow_redirects=False,
                timeout=timeout_seconds,
            ) as http:
                client = upstream(base_url=endpoint, follow_redirects=False)
                client.set_httpx_client(http)
                response = module.sync_detailed(client=client, **arguments)
            status_code = int(response.status_code)
            if status_code in {401, 403} or 300 <= status_code < 400:
                raise OperationError(authentication_required_code, status_code, authentication_required_code=authentication_required_code)
            if status_code == 404:
                raise OperationError("not_found", status_code)
            if not 200 <= status_code < 300:
                raise OperationError("http_error", status_code)
            if response.parsed is None:
                raise OperationError("unsupported_response", status_code)

            store.save(cookies.storage_state())
            return response.parsed


def _validate_path_arguments(parameters: Iterable[Mapping[str, object]], arguments: Mapping[str, object]) -> None:
    """Reject path values that could change the route during URL normalization.

    Args:
        parameters: Recorded operation parameters with their location and Python name.
        arguments: Values supplied to the generated read by its caller.

    Raises:
        OperationError: A path value is an empty string or a dot segment.
    """
    path_argument_names = (cast(str, parameter["python"]) for parameter in parameters if parameter.get("location") == "path")
    path_values = (arguments[name] for name in path_argument_names)
    if any(isinstance(value, str) and value in {"", ".", ".."} for value in path_values):
        raise OperationError("invalid_path_argument")


def _request_with_transport_headers(request: httpx.Request, *, transport_headers: Collection[str] = TRANSPORT_HEADERS) -> httpx.Request:
    """Rebuild Host and body framing from the validated URL and payload.

    Args:
        request: Validated request supplied by the generated operation.
        transport_headers: Lowercase header names reserved for the HTTP transport.
    """
    forwarded_headers = ((name, value) for name, value in request.headers.multi_items() if name not in transport_headers)
    outgoing_headers = list(forwarded_headers)
    request_body = request.read() or None
    return httpx.Request(request.method, request.url, headers=outgoing_headers, content=request_body, extensions=request.extensions)
