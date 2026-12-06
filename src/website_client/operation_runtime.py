"""Standalone HTTPX client runtime for captured operation documents."""

import json
import re
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from functools import cache
from importlib.resources import files
from os import PathLike
from types import MappingProxyType, TracebackType
from typing import Any, Self
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit

import httpx

from .http_response import AUTHENTICATION_REQUIRED, LOGIN_REQUIRED_MESSAGE, read_decoded_response_body
from .operation_contracts import Operation, compile_operations, validate_variables

REQUEST_TIMEOUT_SECONDS = 30
DEFAULT_POST_FIELDS = ("operationName", "query", "variables")


class Unset:
    """Represent an omitted variable separately from an explicit null."""


UNSET = Unset()


class OperationError(RuntimeError):
    """Safe diagnostics without server messages, bodies or credential values."""

    def __init__(self, message: str, *, http_status: int | None = None, code: str | None = None) -> None:
        """Keep the supplied safe message and optional HTTP status for caller inspection.

        Args:
            message: Safe error text to display.
            http_status: Status from the API response, if received.
            code: Stable error code for callers, if available.
        """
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

    def __post_init__(self) -> None:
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


def validate_post_fields(fields: object, *, standard_fields: tuple[str, ...] = DEFAULT_POST_FIELDS) -> None:
    """Require a unique standard-field tuple containing the query before any request.

    Args:
        fields: Observed field names before validation.
        standard_fields: Allowed standard GraphQL POST body names.
    """
    if (
        type(fields) is not tuple
        or any(type(field) is not str for field in fields)
        or "query" not in fields
        or len(set(fields)) != len(fields)
        or not set(fields) <= set(standard_fields)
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
def contracts(package: str, *, default_post_fields: tuple[str, ...] = DEFAULT_POST_FIELDS) -> Mapping[str, BoundOperation]:
    """Load and compile packaged documents once, exposing a read-only mapping.

    Args:
        package: Import name of the generated client package.
        default_post_fields: Standard field order for older generated metadata without observations.
    """
    metadata = json.loads(files(package).joinpath("_operations.json").read_text())
    result = {}
    for name, item in metadata.items():
        operations = compile_operations((item["document"],))
        if len(operations) != 1 or operations[0].name != name:
            raise ValueError("Operation metadata does not match its document.")
        fields = item.get("postFields", list(default_post_fields))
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


@dataclass(frozen=True)
class _SavedSession:
    """Recorded sign-in website, API endpoint and optional profile directory."""

    website: str
    endpoint: str
    profile: str | PathLike[str] | None


class OperationClient:
    """Send captured operations with HTTPX, optionally using an injected transport.

    Use as a context manager or call close(). This class owns no accounting state
    and never retries automatically. An injected HTTP client must also disable
    retries in its transport when uncertain writes must not be repeated.
    """

    def __init__(
        self,
        url: str | None = None,
        headers: httpx.Headers | dict[str, str] | None = None,
        http_client: httpx.Client | None = None,
        *,
        allow_writes: bool = False,
        profile: str | PathLike[str] | None = None,
        request_timeout_seconds: float = REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        """Use the recorded API and saved session or explicitly configure the connection.

        Args:
            url: API endpoint override. Omit to use the recorded endpoint.
            headers: Headers supplied by the caller for the API request.
            http_client: Existing HTTPX client. Its caller retains ownership.
            allow_writes: Permit mutation methods when explicitly set to True.
            profile: Private saved-session directory. Used only when no explicit connection settings are supplied.
            request_timeout_seconds: Timeout for an HTTP request in seconds.
        """
        if type(allow_writes) is not bool:
            raise ValueError("Input must use a boolean write permission.")
        package = type(self).__module__.rpartition(".")[0]
        recorded_session = None
        if url is None:
            recorded_session = _recorded_session(package, profile)
            url = recorded_session.endpoint

        # The recorded address is a default. Explicit connection settings
        # bypass the private credentials, even when they use that address.
        self._saved_session = recorded_session if headers is None and http_client is None else None

        parsed = urlsplit(url)
        local = parsed.scheme == "http" and parsed.hostname in {
            "localhost",
            "127.0.0.1",
            "::1",
        }
        if not parsed.hostname or parsed.username or parsed.password or parsed.fragment or (parsed.scheme != "https" and not local):
            raise ValueError("Use HTTPS without URL credentials or a fragment.")
        self.url = url
        self.headers = dict(headers or {})
        self.allow_writes = allow_writes
        self._request_timeout_seconds = request_timeout_seconds
        self._operations = contracts(package)
        self.http_client = http_client or httpx.Client(headers=self.headers, follow_redirects=False, timeout=request_timeout_seconds)
        self._owns_client = http_client is None

    def __enter__(self) -> Self:
        """Return this client for use inside a context that closes owned connections."""
        return self

    def __exit__(self, *exception_info: type[BaseException] | BaseException | TracebackType | None) -> None:
        """Close owned connections when leaving the context.

        Args:
            *exception_info: Exception type, value, and traceback from the context manager.
        """
        self.close()

    def close(self) -> None:
        """Close an internally created connection; leave injected clients open."""
        if self._owns_client:
            self.http_client.close()

    def _execute(self, name: str, arguments: dict[str, Any]) -> dict[str, Any] | bytes:
        """Validate one operation, send it once and reject partial GraphQL results.

        Args:
            name: Captured operation name.
            arguments: Python argument names and values supplied by the caller.
        """
        request_contract = self._operations[name]
        operation = request_contract.operation
        variables = validate_variables(operation, arguments)
        if request_contract.download is not None:
            request_contract.download.expected_url(self.url, variables)
        # Validate before any transport or browser activity. Missing values have
        # already been omitted by generated methods; explicit None stays null.
        if operation.write and not self.allow_writes:
            raise ValueError("This write requires allow_writes=True on the Python client.")
        operation_payload = {
            "operationName": name,
            "query": operation.document,
            "variables": variables,
        }
        url = self.url
        if request_contract.operation_name_in_url:
            parts = urlsplit(url)
            query_parameters = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key != "operationName"]
            query_parameters.append(("operationName", name))
            url = urlunsplit(parts._replace(query=urlencode(query_parameters)))

        request_options = {"headers": self.headers, "extensions": {"website_client_operation_kind": operation.kind}}
        if request_contract.method == "GET":
            request_options["params"] = {
                **operation_payload,
                "variables": json.dumps(variables, allow_nan=False),
            }
        else:
            body = {field: operation_payload[field] for field in request_contract.post_fields}
            if variables and "variables" not in body:
                body["variables"] = variables
            request_options["json"] = body

        request = self.http_client.build_request(request_contract.method, url, **request_options)
        response_payload = self._send_request(request, operation.kind)

        if not isinstance(response_payload, dict) or response_payload.get("errors") or not isinstance(response_payload.get("data"), dict):
            raise RuntimeError("GraphQL response failed; partial results were not marked successful.")
        data = response_payload["data"]
        if request_contract.download is None:
            return data
        return self._download(request_contract.download.response_url(self.url, data, variables))

    def _send_request(self, request: httpx.Request, operation_kind: str) -> object:
        """Send through the selected connection and renew private cookies when used.

        Args:
            request: Fully serialized operation request.
            operation_kind: Declared GraphQL operation kind used to scope saved headers.
        """
        session = self._saved_session
        if session is None:
            return read_graphql_response(self.http_client, request)

        from .public_runtime import ProfileTransport, SavedSessionCookies
        from .runtime_profile import ProfileStore, endpoint_route

        if self.url != session.endpoint:
            raise OperationError("request_outside_supported_scope")

        store = ProfileStore(session.website, session.profile, api_endpoint=session.endpoint)
        with store.locked():
            request_route = endpoint_route(str(request.url))
            recorded_route = endpoint_route(session.endpoint)
            if operation_kind == "query" and request_route == recorded_route:
                browser_storage, saved_headers = store.load_endpoint(session.endpoint)
                request.headers.update(saved_headers)
            else:
                browser_storage = store.load()

            cookies = SavedSessionCookies(browser_storage, session.endpoint)
            transport = ProfileTransport(cookies, session.endpoint, allowed_methods=("GET", "POST"))
            with httpx.Client(cookies=cookies.jar, transport=transport, follow_redirects=False, timeout=self._request_timeout_seconds) as client:
                response_payload = read_graphql_response(client, request, uses_saved_session=True)
            store.save(cookies.storage_state())

        return response_payload

    def _download(self, destination: str) -> bytes:
        """Fetch one validated selected-record PDF without redirects or retries.

        Args:
            destination: Validated URL for the selected document.
        """
        with self.http_client.stream("GET", destination, headers=self.headers, follow_redirects=False) as response:
            if not 200 <= response.status_code < 300:
                raise OperationError("Download returned a non-success status; no automatic retry occurred.", http_status=response.status_code)
            if response.status_code != 200 or "content-range" in response.headers:
                raise RuntimeError("Download did not return a complete PDF.")
            if response.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/pdf":
                raise RuntimeError("Download did not return a PDF.")
            return read_decoded_response_body(response)


def _recorded_session(package: str, profile: str | PathLike[str] | None) -> _SavedSession:
    """Read the connection recorded in a generated package.

    Args:
        package: Import name of the package that owns the operation metadata.
        profile: Optional private session directory supplied by the caller.
    """
    public_file = files(package).joinpath("_public.json")
    if not public_file.is_file():
        raise ValueError("Supply the service URL when this package has no recorded website profile.")
    connection = json.loads(public_file.read_text())
    return _SavedSession(connection["website"], connection["endpoint"], profile)


def read_graphql_response(
    client: httpx.Client,
    request: httpx.Request,
    *,
    uses_saved_session: bool = False,
    authentication_required_code: str = AUTHENTICATION_REQUIRED,
    login_required_message: str = LOGIN_REQUIRED_MESSAGE,
) -> object:
    """Read one GraphQL response and translate its HTTP or JSON failure.

    Args:
        client: HTTPX client that sends the request.
        request: Fully serialized operation request.
        uses_saved_session: Report a rejected private profile as a request to sign in.
        authentication_required_code: Diagnostic code for a missing or expired private session.
        login_required_message: Recovery text that tells the caller how to renew sign-in.
    """
    with closing(client.send(request, stream=True, follow_redirects=False)) as response:
        status = response.status_code
        if uses_saved_session and (status in {401, 403} or 300 <= status < 400):
            raise OperationError(f"{authentication_required_code}: {login_required_message}", http_status=status, code=authentication_required_code)
        if not 200 <= status < 300:
            raise OperationError("Endpoint returned a non-success status; no automatic retry occurred.", http_status=status)

        # The saved-session transport has already bounded and buffered the body.
        response_bytes = response.content if uses_saved_session else read_decoded_response_body(response)
    try:
        return json.loads(response_bytes)
    except (ValueError, RecursionError):
        raise RuntimeError("Endpoint returned invalid JSON.") from None
