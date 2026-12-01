"""Standalone HTTPX client runtime for captured operation documents."""

import json
import re
from contextlib import ExitStack, closing
from dataclasses import dataclass
from functools import cache
from importlib.resources import files
from types import MappingProxyType
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit

import httpx

from .operation_contracts import MAX_DOCUMENT_BYTES, Operation, compile_operations, validate_variables

REQUEST_TIMEOUT_SECONDS = 30
DEFAULT_POST_FIELDS = ("operationName", "query", "variables")

UNSET = object()


class OperationError(RuntimeError):
    """Safe diagnostics without server messages, bodies or credential values."""

    def __init__(self, message, *, http_status=None, code=None):
        """Keep the supplied safe message and optional HTTP status for caller inspection."""
        super().__init__(message)
        self.http_status = http_status
        self.code = code
        self.diagnostic = code or message


@dataclass(frozen=True, slots=True)
class BoundOperation:
    """Pair a compiled GraphQL document with its observed HTTP conventions."""

    operation: Operation
    method: str
    operation_name_in_url: bool
    download: "DownloadContract | None" = None
    post_fields: tuple[str, ...] = DEFAULT_POST_FIELDS

    def __post_init__(self):
        """Validate packaged metadata before any transport activity or mutation."""
        if (
            type(self.operation) is not Operation
            or type(self.method) is not str
            or self.method not in {"GET", "POST"}
            or type(self.operation_name_in_url) is not bool
        ):
            raise ValueError("Invalid operation request metadata.")
        validate_post_fields(self.post_fields)
        if self.download is not None and (
            type(self.download) is not DownloadContract
            or self.operation.write
            or len(self.operation.variables) != 1
            or self.operation.variables[0].name != self.download.variable
            or self.operation.variables[0].type != "ID!"
        ):
            raise ValueError("Downloads require a query and a valid route contract.")
        if self.operation.write and self.method != "POST":
            raise ValueError("Mutation requests cannot use GET.")


def supports_browser_handoff(operation: Operation, method: str, *, downloads_file: bool) -> bool:
    """Return whether the explicit attachment can match one complete browser request."""
    return operation.kind == "query" and method == "POST" and not operation.variables and not downloads_file


def validate_post_fields(fields):
    """Require a unique standard-field tuple containing the query before any request."""
    if (
        type(fields) is not tuple
        or any(type(field) is not str for field in fields)
        or "query" not in fields
        or len(set(fields)) != len(fields)
        or not set(fields) <= set(DEFAULT_POST_FIELDS)
    ):
        raise ValueError("POST fields must be unique standard GraphQL names containing query.")


@dataclass(frozen=True, slots=True)
class DownloadContract:
    """Describe one evidenced response URL field and its selected-record PDF route."""

    response_path: tuple[str, str]
    variable: str
    path_prefix: str
    path_suffix: str

    @classmethod
    def from_dict(cls, value):
        """Reject unsafe or malformed route metadata before sending any request."""
        if type(value) is not dict or set(value) != {"responsePath", "variable", "pathPrefix", "pathSuffix"}:
            raise ValueError("Invalid download metadata.")
        fields = value["responsePath"]
        if (
            not isinstance(fields, list)
            or len(fields) != 2
            or any(type(field) is not str or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", field) for field in fields)
        ):
            raise ValueError("Invalid download response fields.")
        variable, prefix, suffix = value["variable"], value["pathPrefix"], value["pathSuffix"]
        if type(variable) is not str or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", variable):
            raise ValueError("Invalid download variable.")
        if type(prefix) is not str or not re.fullmatch(r"/(?:[A-Za-z][A-Za-z_-]{0,31}/)*", prefix):
            raise ValueError("Invalid download path prefix.")
        if type(suffix) is not str or not re.fullmatch(r"(?:/[A-Za-z][A-Za-z_-]{0,31})*", suffix):
            raise ValueError("Invalid download path suffix.")
        return cls(tuple(fields), variable, prefix, suffix)

    def expected_url(self, endpoint, variables):
        """Return the only destination allowed for this call's selected record."""
        record = variables.get(self.variable)
        if type(record) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", record):
            raise ValueError("Download record ID must be a plain nonempty identifier.")
        parts = urlsplit(endpoint)
        return urlunsplit((parts.scheme, parts.netloc, self.path_prefix + quote(record, safe="") + self.path_suffix, "", ""))

    def response_url(self, endpoint, data, variables):
        """Require the fresh response URL to match the selected record's exact safe route."""
        value = data
        for field in self.response_path:
            value = value.get(field) if isinstance(value, dict) else None
        expected = self.expected_url(endpoint, variables)
        if type(value) is not str or any(character in value for character in "\\\r\n\t"):
            raise RuntimeError("Download response has no safe URL.")
        destination = urljoin(endpoint, value)
        if destination != expected or urlsplit(value).fragment or any(segment in {".", ".."} for segment in value.split("/")):
            raise RuntimeError("Download URL does not match the selected record's observed route.")
        return destination


@cache
def contracts(package):
    """Load and compile packaged documents once, exposing a read-only mapping."""
    metadata = json.loads(files(package).joinpath("_operations.json").read_text())
    result = {}
    for name, item in metadata.items():
        operations = compile_operations((item["document"],))
        if len(operations) != 1 or operations[0].name != name:
            raise ValueError("Operation metadata does not match its document.")
        fields = item.get("postFields", list(DEFAULT_POST_FIELDS))
        if type(fields) is not list:
            raise ValueError("Packaged POST field names must be a list.")
        result[name] = BoundOperation(
            operations[0],
            item["httpMethod"],
            item["operationNameInUrl"],
            DownloadContract.from_dict(item["download"]) if "download" in item else None,
            tuple(fields),
        )
    return MappingProxyType(result)


def validate_arguments(package, name, arguments):
    """Check declared variables without contacting the service or opening a browser."""
    return validate_variables(contracts(package)[name].operation, arguments)


class OperationClient:
    """Send captured operations with HTTPX, optionally using an injected transport.

    Args:
        url: Exact GraphQL endpoint. HTTPS is required except on localhost.
        headers: Temporary request headers. Callers supply authentication at runtime.
        http_client: An existing HTTPX client, optionally backed by browser login.
            The caller owns and closes this client. If omitted, this class creates
            and owns an HTTPX client with redirects disabled and a 30-second timeout.
        allow_writes: Explicit permission to execute mutation methods. Defaults false.
        browser_handoff: Use an existing signed-in Chrome tab to prepare each read.
            Supports parameterless GraphQL POST queries. Python sends the API request.
        login_url: HTTPS application URL for the signed-in tab used by browser_handoff.
        profile_directory: Absolute Chrome user-data directory for browser_handoff.

    Use as a context manager or call close(). This class owns no accounting state
    and never retries automatically. An injected HTTP client must also disable
    retries in its transport when uncertain writes must not be repeated.
    """

    def __init__(
        self,
        url: str | None = None,
        headers=None,
        http_client=None,
        *,
        allow_writes=False,
        browser_handoff=False,
        login_url=None,
        profile_directory=None,
        profile=None,
    ):
        """Validate endpoint and write permission, then load contracts and select the HTTP client."""
        if type(allow_writes) is not bool:
            raise ValueError("Input must use a boolean write permission.")
        package = type(self).__module__.rpartition(".")[0]
        self._website = None
        self._recorded_endpoint = None
        self._profile = profile
        self._use_profile = False
        if url is None:
            public_file = files(package).joinpath("_public.json")
            if not public_file.is_file():
                raise ValueError("Supply the service URL when this package has no recorded website profile.")
            public_metadata = json.loads(public_file.read_text())
            url = public_metadata["endpoint"]
            self._recorded_endpoint = url
            self._website = public_metadata["website"]
            self._use_profile = headers is None and http_client is None and not browser_handoff
        parsed = urlsplit(url)
        local = parsed.scheme == "http" and parsed.hostname in {
            "localhost",
            "127.0.0.1",
            "::1",
        }
        if not parsed.hostname or parsed.username or parsed.password or parsed.fragment or (parsed.scheme != "https" and not local):
            raise ValueError("Use HTTPS without URL credentials or a fragment.")
        if type(browser_handoff) is not bool:
            raise ValueError("Browser handoff requires a boolean option.")
        if browser_handoff:
            if not login_url or not profile_directory:
                raise ValueError("Browser handoff requires the HTTPS application URL and Chrome user-data directory.")
            if headers or http_client is not None:
                raise ValueError("Browser handoff supplies its own session. Remove custom headers and the custom HTTP client.")
        elif login_url is not None or profile_directory is not None:
            raise ValueError("Browser handoff requires browser_handoff=True when supplying Chrome options.")
        self.url = url
        self.headers = dict(headers or {})
        self.allow_writes = allow_writes
        self._handoff = (login_url, profile_directory) if browser_handoff else None
        self._operations = contracts(package)
        self.http_client = http_client or httpx.Client(headers=self.headers, follow_redirects=False, timeout=REQUEST_TIMEOUT_SECONDS)
        self._owns_client = http_client is None

    def __enter__(self):
        """Return this client for use inside a context that closes owned connections."""
        return self

    def __exit__(self, *_args):
        """Close owned connections when leaving the context, allowing errors to propagate."""
        self.close()

    def close(self):
        """Close an internally created connection; leave injected clients open."""
        if self._owns_client:
            self.http_client.close()

    def _execute(self, name: str, arguments: dict[str, Any]):
        """Validate one operation, send it once and reject partial GraphQL results."""
        bound = self._operations[name]
        operation = bound.operation
        if self._handoff is not None and not supports_browser_handoff(operation, bound.method, downloads_file=bound.download is not None):
            raise ValueError("Browser handoff is read-only and requires a GraphQL POST query without variables or a download.")
        variables = validate_variables(operation, arguments)
        if bound.download is not None:
            bound.download.expected_url(self.url, variables)
        # Validate before any transport or browser activity. Missing values have
        # already been omitted by generated methods; explicit None stays null.
        if operation.write and not self.allow_writes:
            raise ValueError("This write requires allow_writes=True on the Python client.")
        payload = {
            "operationName": name,
            "query": operation.document,
            "variables": variables,
        }
        url = self.url
        if bound.operation_name_in_url:
            parts = urlsplit(url)
            params = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key != "operationName"]
            params.append(("operationName", name))
            url = urlunsplit(parts._replace(query=urlencode(params)))
        options = {"headers": self.headers, "extensions": {"website_client_operation_kind": operation.kind}}
        if bound.method == "GET":
            options["params"] = {
                **payload,
                "variables": json.dumps(variables, allow_nan=False),
            }
        else:
            body = {field: payload[field] for field in bound.post_fields}
            if variables and "variables" not in body:
                body["variables"] = variables
            options["json"] = body
        request = self.http_client.build_request(bound.method, url, **options)
        with ExitStack() as stack:
            client = self.http_client
            store = None
            request_context = None
            if self._use_profile:
                from playwright.sync_api import sync_playwright

                from .public_runtime import ProfileTransport
                from .runtime_profile import AUTHENTICATION_REQUIRED, LOGIN_REQUIRED_MESSAGE, ProfileStore, endpoint_route

                store = ProfileStore(self._website, self._profile)
                stack.enter_context(store.locked())
                if operation.kind == "query" and endpoint_route(str(request.url)) == endpoint_route(self._recorded_endpoint):
                    state, saved_headers = store.load_endpoint(self._recorded_endpoint)
                    request.headers.update(saved_headers)
                else:
                    state = store.load()
                playwright = stack.enter_context(sync_playwright())
                request_context = playwright.request.new_context(storage_state=state, ignore_https_errors=False)
                stack.callback(request_context.dispose)
                transport = ProfileTransport(request_context, self.url, allowed_methods=("GET", "POST"))
                client = stack.enter_context(httpx.Client(transport=transport, follow_redirects=False))
            elif self._handoff is not None:
                if client.is_closed:
                    raise RuntimeError("Cannot send a request, as the client has been closed.")
                from .session_handoff import BrowserSessionHandoff

                login_url, profile_directory = self._handoff
                transport = stack.enter_context(
                    BrowserSessionHandoff.capture(endpoint=str(request.url), login_url=login_url, profile_directory=profile_directory, body=request.content)
                )
                client = stack.enter_context(httpx.Client(transport=transport, follow_redirects=False))
            response = stack.enter_context(closing(client.send(request, stream=True, follow_redirects=False)))
            if self._use_profile and (response.status_code in {401, 403} or 300 <= response.status_code < 400):
                raise OperationError(
                    f"{AUTHENTICATION_REQUIRED}: {LOGIN_REQUIRED_MESSAGE}",
                    http_status=response.status_code,
                    code=AUTHENTICATION_REQUIRED,
                )
            if not 200 <= response.status_code < 300:
                raise OperationError(
                    "Endpoint returned a non-success status; no automatic retry occurred.",
                    http_status=response.status_code,
                )

            response_bytes = read_response_bytes(response)
            try:
                response_payload = json.loads(response_bytes)
            except Exception:
                raise RuntimeError("Endpoint returned invalid JSON.") from None
            if store is not None and request_context is not None:
                store.save(request_context.storage_state())
        if not isinstance(response_payload, dict) or response_payload.get("errors") or not isinstance(response_payload.get("data"), dict):
            raise RuntimeError("GraphQL response failed; partial results were not marked successful.")
        data = response_payload["data"]
        if bound.download is None:
            return data
        return self._download(bound.download.response_url(self.url, data, variables))

    def _download(self, destination):
        """Fetch one validated selected-record PDF without redirects or retries."""
        with self.http_client.stream("GET", destination, headers=self.headers, follow_redirects=False) as response:
            if not 200 <= response.status_code < 300:
                raise OperationError("Download returned a non-success status; no automatic retry occurred.", http_status=response.status_code)
            if response.status_code != 200 or "content-range" in response.headers:
                raise RuntimeError("Download did not return a complete PDF.")
            if response.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/pdf":
                raise RuntimeError("Download did not return a PDF.")
            return read_response_bytes(response)


def read_response_bytes(response):
    """Read decoded response bytes once within the shared 8 MiB memory limit."""
    chunks, size_bytes = [], 0
    for chunk in response.iter_bytes():
        size_bytes += len(chunk)
        if size_bytes > MAX_DOCUMENT_BYTES:
            raise RuntimeError("Endpoint response exceeds the 8 MiB limit.")
        chunks.append(chunk)
    return b"".join(chunks)
