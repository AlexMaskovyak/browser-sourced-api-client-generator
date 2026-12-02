"""Call the upstream SDK through an origin-scoped, browser-free authenticated transport."""

import importlib
import json
from collections.abc import Iterable, Mapping
from contextlib import ExitStack
from importlib.resources import files
from os import PathLike

import httpx
from playwright.sync_api import APIRequestContext
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from .http_response import decoded_response
from .runtime_profile import AUTHENTICATION_REQUIRED, LOGIN_REQUIRED_MESSAGE, ProfileStore, service_origin

REQUEST_TIMEOUT_MILLISECONDS = 30_000
MAX_RESPONSE_BYTES = 8 * 1024 * 1024


class OperationError(RuntimeError):
    """A bounded failure with no credentials or response body."""

    def __init__(self, code: str, status: int | None = None) -> None:
        """Attach an optional HTTP status to a credential-free error code.

        Args:
            code: Fixed error code safe to display.
            status: HTTP response status when the server returned one.
        """
        self.code = code
        self.diagnostic = code + (f" (HTTP {status})" if status is not None else "")
        super().__init__(f"{self.diagnostic}: {LOGIN_REQUIRED_MESSAGE}" if code == AUTHENTICATION_REQUIRED else self.diagnostic)
        self.http_status = status


class ProfileTransport(httpx.BaseTransport):
    """Let Playwright manage the cookie jar without starting a browser."""

    def __init__(self, context: APIRequestContext, endpoint: str, *, allowed_methods: Iterable[str] = ("GET",)) -> None:
        """Use an existing Playwright request context for one validated HTTPS origin.

        Args:
            context: Playwright HTTP request context holding the private cookie jar.
            endpoint: HTTPS address whose origin may receive requests.
            allowed_methods: HTTP methods the transport is allowed to send.
        """
        self.context = context
        self.origin = service_origin(endpoint)
        self.allowed_methods = frozenset(allowed_methods)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        """Forward one same-origin request without redirects and return a size-bounded HTTPX response.

        Args:
            request: HTTPX request to validate and send through the cookie jar.
        """
        if request.method not in self.allowed_methods or service_origin(str(request.url)) != self.origin:
            raise OperationError("request_outside_supported_scope")
        headers = {
            name: value
            for name, value in request.headers.items()
            if name.lower() not in {"host", "cookie", "content-length", "connection", "accept-encoding", "transfer-encoding"}
        }
        body = request.read()
        try:
            response = self.context.fetch(
                str(request.url),
                method=request.method,
                headers=headers or None,
                data=body or None,
                max_redirects=0,
                timeout=REQUEST_TIMEOUT_MILLISECONDS,
            )
            try:
                length = response.headers.get("content-length")
                if length and int(length) > MAX_RESPONSE_BYTES:
                    raise OperationError("response_too_large")
                content = response.body()
                if len(content) > MAX_RESPONSE_BYTES:
                    raise OperationError("response_too_large")
                return decoded_response(request, response.status, response.headers_array, content)
            finally:
                response.dispose()
        except PlaywrightError:
            # Playwright's call log can include private request headers.
            pass
        raise OperationError("request_failed") from None


class OpenAPIProfileTransport(ProfileTransport):
    """Keep saved-session REST requests inside the selected API base path."""

    def __init__(self, context: APIRequestContext, endpoint: str) -> None:
        """Keep the base path with a trailing slash to check complete path segments.

        Args:
            context: Playwright HTTP request context holding the private cookie jar.
            endpoint: HTTPS API base address, including the allowed path prefix.
        """
        super().__init__(context, endpoint)
        path = httpx.URL(endpoint).raw_path
        self.base_path = path if path.endswith(b"/") else path + b"/"

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        """Reject paths that leave the recorded API before Playwright sends cookies.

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

    def _execute(self, name: str, arguments: Mapping[str, object]) -> object:
        """Call a recorded SDK read under the profile lock and save refreshed state on success.

        Args:
            name: Recorded public Python method name.
            arguments: Keyword values to pass to the upstream OpenAPI request method.
        """
        metadata = json.loads(files(__package__).joinpath("_public.json").read_text())
        website = metadata["website"]
        endpoint = metadata.get("apiBaseUrl", website)
        operation = metadata["operations"][name]
        module = importlib.import_module(operation["module"])
        upstream = importlib.import_module(__package__ + ".client").Client
        store = ProfileStore(website, self._profile, api_endpoint=endpoint)
        with store.locked(), ExitStack() as stack:
            state = store.load()
            playwright = stack.enter_context(sync_playwright())
            context = playwright.request.new_context(storage_state=state, ignore_https_errors=False)
            stack.callback(context.dispose)
            http = stack.enter_context(
                httpx.Client(
                    base_url=endpoint,
                    transport=OpenAPIProfileTransport(context, endpoint),
                    follow_redirects=False,
                )
            )
            client = upstream(base_url=endpoint, follow_redirects=False)
            client.set_httpx_client(http)
            response = module.sync_detailed(client=client, **arguments)
            status_code = int(response.status_code)
            if status_code in {401, 403} or 300 <= status_code < 400:
                raise OperationError(AUTHENTICATION_REQUIRED, status_code)
            if status_code == 404:
                raise OperationError("not_found", status_code)
            if not 200 <= status_code < 300:
                raise OperationError("http_error", status_code)
            if response.parsed is None:
                raise OperationError("unsupported_response", status_code)

            store.save(context.storage_state())
            return response.parsed
