"""Saved GraphQL headers persist only within the recorded application and API scope."""

import json
import stat
import traceback
from pathlib import Path
from types import SimpleNamespace
from typing import NoReturn

import httpx
import pytest
from playwright.sync_api import StorageState

from website_client.public_runtime import OperationError, ProfileTransport, SavedSessionCookies
from website_client.runtime_profile import (
    MAX_SAVED_HEADER_VALUE_BYTES,
    EndpointHeaderObserver,
    EndpointProfileHeaders,
    ProfileError,
    ProfileStore,
    save_browser_profile,
)

WEBSITE = "https://app.example.test/home"
ENDPOINT = "https://api.example.test/graphql"
STATE: StorageState = {"cookies": [], "origins": []}
HEADERS = {"apollographql-client-name": "fixture-client", "x-role-id": "fixture-role"}


def test_observer_accepts_only_supported_headers_at_the_recorded_api_path(
    *, api_endpoint: str = ENDPOINT, application_headers: dict[str, str] = HEADERS, website_url: str = WEBSITE
) -> None:
    """A different GraphQL query from the application can supply only the two selected headers.

    Args:
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
        application_headers: Synthetic application headers supplied by the fixture.
        website_url: Recorded sign-in URL of the synthetic website.
    """
    observer = EndpointHeaderObserver(website_url, api_endpoint)
    observer.observe(
        request(
            document="https://app.example.test:443/landing",
            destination=api_endpoint + "?operationName=Landing",
            headers={
                "ApolloGraphQL-Client-Name": application_headers["apollographql-client-name"],
                "X-Role-Id": application_headers["x-role-id"],
                "Authorization": "ignored",
                "Cookie": "ignored",
            },
        )
    )

    saved = observer.saved()

    assert saved.values == application_headers
    assert all(value not in repr(saved) for value in application_headers.values())


def test_observer_never_combines_headers_from_separate_requests(
    *, api_endpoint: str = ENDPOINT, application_headers: dict[str, str] = HEADERS, website_url: str = WEBSITE
) -> None:
    """A later request with a different app identity cannot inherit an earlier request's role.

    Args:
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
        application_headers: Synthetic application headers supplied by the fixture.
        website_url: Recorded sign-in URL of the synthetic website.
    """
    observer = EndpointHeaderObserver(website_url, api_endpoint)
    for headers in (application_headers, {"Apollographql-Client-Name": "next-client"}):
        observer.observe(request(headers=headers))

    assert observer.saved().values == {"apollographql-client-name": "next-client"}


@pytest.mark.parametrize(
    ("document", "destination", "resource", "method"),
    [
        ("http://app.example.test/landing", ENDPOINT, "fetch", "POST"),
        ("https://app.example.test:444/landing", ENDPOINT, "fetch", "POST"),
        ("https://other.example.test/landing", ENDPOINT, "fetch", "POST"),
        (WEBSITE, "http://api.example.test/graphql", "fetch", "POST"),
        (WEBSITE, "https://api.example.test:444/graphql", "fetch", "POST"),
        (WEBSITE, "https://other.example.test/graphql", "fetch", "POST"),
        (WEBSITE, ENDPOINT + "/", "fetch", "POST"),
        (WEBSITE, "https://api.example.test/other?operationName=Landing", "fetch", "POST"),
        (WEBSITE, ENDPOINT, "document", "POST"),
        (WEBSITE, ENDPOINT, "fetch", "OPTIONS"),
    ],
)
def test_observer_ignores_requests_outside_the_recorded_scope(
    document: str, destination: str, resource: str, method: str, *, api_endpoint: str = ENDPOINT, website_url: str = WEBSITE
) -> None:
    """A similar URL, different source, navigation or preflight cannot supply login headers.

    Args:
        document: URL of the page originating the request.
        destination: URL the request is sent to.
        resource: Browser resource type, such as fetch or document.
        method: Simulated HTTP request method.
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
        website_url: Recorded sign-in URL of the synthetic website.
    """
    observer = EndpointHeaderObserver(website_url, api_endpoint)
    observer.observe(request(document=document, destination=destination, resource=resource, method=method))

    assert observer.saved() is None


@pytest.mark.parametrize("origin", ["null", "https://other.example.test", "https://app.example.test:444", None])
def test_observer_requires_the_browser_origin_on_cross_origin_requests(origin: str | None, *, api_endpoint: str = ENDPOINT, website_url: str = WEBSITE) -> None:
    """An opaque, wrong or unavailable browser Origin cannot supply cross-origin API headers.

    Args:
        origin: Origin request header, or None if the browser omitted it.
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
        website_url: Recorded sign-in URL of the synthetic website.
    """
    observer = EndpointHeaderObserver(website_url, api_endpoint)
    observer.observe(request(origin=origin))

    assert observer.saved() is None


@pytest.mark.parametrize(("origin", "retained"), [(None, True), ("null", False), ("https://other.example.test", False)])
def test_observer_accepts_missing_browser_origin_only_for_same_origin_requests(origin: str | None, retained: bool, *, website_url: str = WEBSITE) -> None:
    """An ordinary same-origin GET may omit Origin, while an opaque or mismatched Origin is rejected.

    Args:
        origin: Origin request header, or None if the browser omitted it.
        retained: Whether the observer should retain the request headers.
        website_url: Recorded sign-in URL of the synthetic website.
    """
    same_origin_endpoint = "https://app.example.test/graphql"
    observer = EndpointHeaderObserver(website_url, same_origin_endpoint)
    observer.observe(request(destination=same_origin_endpoint, origin=origin, method="GET"))

    assert (observer.saved() is not None) is retained


def test_observer_ignores_child_frames_and_redirected_requests(*, api_endpoint: str = ENDPOINT, website_url: str = WEBSITE) -> None:
    """A same-URL child frame or redirect cannot supply the approved main document's headers.

    Args:
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
        website_url: Recorded sign-in URL of the synthetic website.
    """
    observer = EndpointHeaderObserver(website_url, api_endpoint)
    observer.observe(request(main_frame=False))
    observer.observe(request(redirected=True))

    assert observer.saved() is None


@pytest.mark.parametrize("value", ["", " padded ", "role\nother", "role\x00", "münchen", "a" * (MAX_SAVED_HEADER_VALUE_BYTES + 1), 42])
def test_profile_discards_invalid_header_values_without_dropping_cookies(
    tmp_path: Path, value: str | int, *, api_endpoint: str = ENDPOINT, storage_state: StorageState = STATE, website_url: str = WEBSITE
) -> None:
    """A malformed stored value cannot be replayed while valid cookies remain loadable.

    Args:
        tmp_path: Temporary directory for the private profile under test.
        value: Intentionally invalid stored header value.
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
        storage_state: Browser storage left by synthetic sign-in.
        website_url: Recorded sign-in URL of the synthetic website.
    """
    with ProfileStore(website_url, tmp_path / "profile").locked() as store:
        store.save(storage_state)
        profile = json.loads(store.path.read_text())
        profile["graphql_session"] = {"endpoint": api_endpoint, "headers": {"x-role-id": value, "authorization": "ignored"}}
        store.path.write_text(json.dumps(profile))

        assert store.load_endpoint(api_endpoint) == (storage_state, {})


def test_profile_refresh_preserves_exact_scope_and_explicit_login_discards_old_headers(
    tmp_path: Path,
    *,
    api_endpoint: str = ENDPOINT,
    application_headers: dict[str, str] = HEADERS,
    storage_state: StorageState = STATE,
    website_url: str = WEBSITE,
) -> None:
    """Cookie refresh preserves an exact endpoint's headers and a fresh login replaces them.

    Args:
        tmp_path: Temporary directory for the private profile under test.
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
        application_headers: Synthetic application headers supplied by the fixture.
        storage_state: Browser storage left by synthetic sign-in.
        website_url: Recorded sign-in URL of the synthetic website.
    """

    class BrowserContext:
        """Supply an empty storage state for a different confirmed browser session."""

        def storage_state(self, *, storage_state: StorageState = STATE) -> StorageState:
            """Return this confirmed browser session's scoped storage state.

            Args:
                storage_state: Browser storage left by synthetic sign-in.
            """
            return storage_state

    root = tmp_path / "profile"
    with ProfileStore(website_url, root).locked() as store:
        store.save(storage_state)
        assert store.load_endpoint(api_endpoint) == (storage_state, {})

        store.save(storage_state, endpoint_headers=EndpointProfileHeaders(api_endpoint, application_headers))
        store.save(storage_state)
        assert store.load_endpoint(api_endpoint + "?operationName=ReadRecords") == (storage_state, application_headers)
        assert store.load_endpoint(api_endpoint + "/alternate") == (storage_state, {})
        assert store.load_endpoint("https://another.example.test/graphql") == (storage_state, {})
        assert stat.S_IMODE(store.path.stat().st_mode) == 0o600

    save_browser_profile(BrowserContext(), root, website_url)

    with ProfileStore(website_url, root).locked() as store:
        assert store.load_endpoint(api_endpoint) == (storage_state, {})


def test_profile_keeps_cookies_for_the_recorded_api_host_only(tmp_path: Path) -> None:
    """A separate selected API can issue host-only cookies without admitting an unrelated host.

    Args:
        tmp_path: Temporary directory for the private profile under test.
    """
    login = "https://app.example.test/dashboard"
    api = "https://records.example.test/api"
    allowed = [{"domain": "app.example.test"}, {"domain": "records.example.test"}]
    with ProfileStore(login, tmp_path / "profile", api_endpoint=api).locked() as store:
        store.save({"cookies": [*allowed, {"domain": "elsewhere.example.test"}], "origins": []})
        assert store.load()["cookies"] == allowed


def test_missing_profile_directs_the_caller_to_explicit_login(tmp_path: Path, *, api_endpoint: str = ENDPOINT, website_url: str = WEBSITE) -> None:
    """A missing saved profile names the installed login command before any read.

    Args:
        tmp_path: Temporary directory for the private profile under test.
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
        website_url: Recorded sign-in URL of the synthetic website.
    """
    with ProfileStore(website_url, tmp_path / "profile").locked() as store:
        with pytest.raises(ProfileError, match="authentication_required: Run the installed client's login command") as failure:
            store.load_endpoint(api_endpoint)
    assert failure.value.code == "authentication_required"


@pytest.mark.parametrize("error_type", [httpx.ConnectError, httpx.ReadTimeout])
def test_profile_request_failure_hides_private_headers(
    error_type: type[httpx.HTTPError], monkeypatch: pytest.MonkeyPatch, *, api_endpoint: str = ENDPOINT
) -> None:
    """Even if an HTTP transport error contains a header value, the caller sees a fixed diagnostic.

    Args:
        error_type: HTTPX exception class raised by the simulated request.
        monkeypatch: Installs the simulated failure at the HTTPX transport boundary.
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
    """
    private_role = "synthetic-private-role"

    def fail_request(_transport: httpx.HTTPTransport, request: httpx.Request) -> NoReturn:
        """Raise an HTTP client error that includes the API's header value.

        Args:
            _transport: HTTPX transport bypassed by the simulated failure.
            request: Outgoing request whose header must not reach the caller.
        """
        raise error_type(f"x-role-id: {request.headers['x-role-id']}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", fail_request)
    cookies = SavedSessionCookies({"cookies": [], "origins": []}, api_endpoint)
    request_to_api = httpx.Request("POST", api_endpoint, headers={"x-role-id": private_role})

    with ProfileTransport(cookies, api_endpoint, allowed_methods=("POST",)) as transport:
        with pytest.raises(OperationError, match="^request_failed$") as failure:
            transport.handle_request(request_to_api)

    assert private_role not in "".join(traceback.format_exception(failure.value))
    assert failure.value.__context__ is None
    assert failure.value.__cause__ is None


def request(
    *,
    document: str = WEBSITE,
    destination: str = ENDPOINT,
    resource: str = "fetch",
    method: str = "POST",
    headers: dict[str, str] = HEADERS,
    origin: str | None = "https://app.example.test",
    main_frame: bool = True,
    redirected: bool = False,
) -> SimpleNamespace:
    """Model only the Playwright request attributes used by the passive observer.

    Args:
        document: URL of the page originating the request.
        destination: URL the request is sent to.
        resource: Browser resource type, such as fetch or document.
        method: Simulated HTTP request method.
        headers: Outgoing application headers before browser Origin is added.
        origin: Origin request header, or None if the browser omitted it.
        main_frame: Whether the request came from the page's main frame.
        redirected: Whether a prior request redirected to this URL.
    """
    frame = SimpleNamespace(url=document)
    frame.page = SimpleNamespace(main_frame=frame if main_frame else object())
    outgoing = dict(headers)
    if origin is not None:
        outgoing["origin"] = origin

    def all_headers() -> dict[str, str]:
        """Return the outgoing request headers, including browser-managed Origin."""
        return outgoing

    return SimpleNamespace(
        resource_type=resource,
        method=method,
        url=destination,
        frame=frame,
        redirected_from=object() if redirected else None,
        all_headers=all_headers,
    )
