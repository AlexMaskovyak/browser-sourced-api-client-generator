"""Check exchange counts and HAR references through discovery and manifest merge."""

import json
from typing import Any

import pytest

from website_client.discovery import Discovery
from website_client.discovery_manifest import merge_manifests
from website_client.discovery_manifest.records import Confidence, Kind, Manifest
from website_client.manifest_capture import capture_manifest, captured_website


def test_reordered_copies_keep_both_sources_for_each_distinct_capture_time() -> None:
    """Two reads at different times count twice across reordered copies and retain both HAR IDs."""
    origin = "https://api.example.test"
    original = _capture_reads("first.har", origin, (1, 2))
    reordered = _capture_reads("copy.har", origin, (2, 1))
    original_ids = _har_ids(original)
    reordered_ids = _har_ids(reordered)
    expected_sources = original_ids | reordered_ids

    merged = merge_manifests((original, reordered))

    # Both copies must remain traceable even though they contain the same reads.
    source_count = len(expected_sources)
    assert source_count == 2, f"Expected two distinct HAR files, got {expected_sources}"
    (service,) = merged.services
    assert service.observation_count == 2, f"Expected two timed reads across both files, got {service.observation_count}"
    assert service.exchanges is not None, "The merged service must expose its observed exchanges"
    exchange_ids = {exchange.id for exchange in service.exchanges}
    distinct_count = len(exchange_ids)
    assert distinct_count == 2, f"Expected distinct IDs for both capture times, got {exchange_ids}"
    for exchange in service.exchanges:
        observed_sources = set(exchange.source_artifacts)
        assert observed_sources == expected_sources, f"Expected both HAR files for {exchange.id}, got {observed_sources}"


def _capture_reads(filename: str, origin: str, seconds: tuple[int, ...]) -> Manifest:
    """Return a manifest with one synthetic message read per supplied capture time.

    Args:
        filename: Name of the sanitized HAR file in the manifest.
        origin: HTTPS server that handles every read.
        seconds: Seconds within the same minute, in capture order.
    """
    # Vary only the capture time, keeping the request and response identical.
    discovery = Discovery()
    for second in seconds:
        entry = {
            "startedDateTime": f"2026-01-01T12:00:{second:02d}Z",
            "request": {"method": "GET", "url": f"{origin}/messages"},
            "response": {"status": 200, "content": {"mimeType": "application/json", "text": '{"count": 1}'}},
        }
        discovery.add(entry)

    files = discovery.files("har")
    # Retain distinct filenames for the reordered copies.
    files[filename] = files.pop("capture.har")
    return capture_manifest(discovery, files)


def _har_ids(manifest: Manifest) -> set[str]:
    """Return the IDs of the saved HAR files, or an empty set if none were saved.

    Args:
        manifest: Captured service definitions and their source files.
    """
    har_files = (document for document in manifest.artifacts if document.kind is Kind.HAR)
    return {document.id for document in har_files}


def test_matching_reads_at_different_origins_keep_separate_sources() -> None:
    """Identical paths and times on two hosts produce distinct IDs with only their own HAR references."""
    east_origin = "https://east.example.test"
    west_origin = "https://west.example.test"
    east = _capture_reads("east.har", east_origin, (1,))
    west = _capture_reads("west.har", west_origin, (1,))
    expected_sources = {east_origin: _har_ids(east), west_origin: _har_ids(west)}

    merged = merge_manifests((east, west))

    # Each origin must refer exclusively to its own HAR.
    observed_sources = {}
    exchange_ids = set()
    for service in merged.services:
        origin = service.endpoint.rstrip("/")
        assert service.observation_count == 1, f"Expected one read at {origin}, got {service.observation_count}"
        assert service.exchanges is not None, f"Missing evidence at {origin}"
        (exchange,) = service.exchanges
        exchange_ids.add(exchange.id)
        observed_sources[origin] = set(exchange.source_artifacts)

    assert observed_sources == expected_sources, f"Expected one HAR per origin, got {observed_sources}"
    distinct_count = len(exchange_ids)
    assert distinct_count == 2, f"Expected distinct IDs across origins, got {exchange_ids}"


def test_shared_origin_keeps_graphql_and_rest_observations_separate() -> None:
    """A REST read and a GraphQL request sharing a host each count only their own exchange."""
    discovery = Discovery()
    rest_request = {"method": "GET", "url": "https://example.test/orders"}
    graphql_request = {
        "method": "POST",
        "url": "https://example.test/graphql",
        "postData": {"text": '{"query":"query Orders { orders { id } }"}'},
    }
    discovery.add({"request": rest_request, "response": {"status": 200}})
    discovery.add({"request": graphql_request, "response": {"status": 200}})

    files = discovery.files("har")
    manifest = capture_manifest(discovery, files)

    # A shared host must not duplicate evidence across protocols.
    counts = {service.protocol.value: service.observation_count for service in manifest.services}
    assert counts == {"openapi": 1, "graphql": 1}, f"Expected one exchange per protocol, got {counts}"
    exchange_ids = set()
    for service in manifest.services:
        assert service.exchanges is not None, f"Missing observations for {service.protocol}"
        (exchange,) = service.exchanges
        exchange_ids.add(exchange.id)
    distinct_count = len(exchange_ids)
    assert distinct_count == 2, f"Expected two distinct protocol-specific IDs, got {exchange_ids}"


def test_reversing_merge_preserves_sorted_exchange_inventory() -> None:
    """Overlapping HAR sets preserve independent reads and shared sources in either merge order."""
    first = _capture_reads("first.har", "https://example.test", (1, 2))
    second = _capture_reads("second.har", "https://example.test", (2, 3))

    forward_merge = merge_manifests((first, second))
    reverse_merge = merge_manifests((second, first))

    # Compare both the sorted inventory and the number of sources per read.
    (forward,) = forward_merge.services
    (reverse,) = reverse_merge.services
    assert forward.observation_count == 3, f"Expected three reads after counting the shared read once, got {forward.observation_count}"
    assert forward.exchanges is not None, "The merged service must retain exchange references"
    assert forward.exchanges == reverse.exchanges, "Changing the merge order must preserve the ordered exchanges and sources"
    source_counts = (len(exchange.source_artifacts) for exchange in forward.exchanges)
    observed_counts = sorted(source_counts)
    assert observed_counts == [1, 1, 2], f"Only the overlapping read should have two sources, got {observed_counts}"


def test_default_port_copies_merge_but_nondefault_port_stays_separate() -> None:
    """Default HTTPS spellings share a definition and exchange; other ports remain distinct."""
    plain = _capture_reads("plain.har", "https://api.example.test", (1,))
    explicit = _capture_reads("default.har", "https://api.example.test:443", (1,))
    alternate = _capture_reads("alternate.har", "https://api.example.test:8443", (1,))

    merged = merge_manifests((plain, explicit, alternate))

    # Compare both counts and source attribution across the two actual services.
    by_endpoint = {service.endpoint: service for service in merged.services}
    primary = by_endpoint["https://api.example.test/"]
    secondary = by_endpoint["https://api.example.test:8443/"]
    assert len(by_endpoint) == 2, "The nondefault port must remain a separate service"
    assert primary.observation_count == 1, "The explicit default port must count as the same exchange"
    assert secondary.observation_count == 1, "The other port must retain its independent exchange"
    assert primary.exchanges, "The default-port service must retain HAR provenance"
    assert secondary.exchanges, "The nondefault-port service must retain HAR provenance"
    (primary_exchange,) = primary.exchanges
    (secondary_exchange,) = secondary.exchanges
    expected_sources = _har_ids(plain) | _har_ids(explicit)
    assert set(primary_exchange.source_artifacts) == expected_sources, "The shared exchange needs both source files"
    assert set(secondary_exchange.source_artifacts) == _har_ids(alternate), "The nondefault exchange must reference only its own HAR"


@pytest.mark.parametrize("path_location", ("inline", "component", "array"))
def test_concrete_rest_and_unmodeled_graphql_at_one_path_keep_separate_evidence(path_location: str) -> None:
    """Count matching exchanges in either arrival order without granting website eligibility.

    Args:
        path_location: Inline declaration, local component, or item inside a local array.
    """
    url = "https://example.test/api/items/abc"
    rest = _json_exchange(url, {"action": "read"})
    graphql = _json_exchange(url, {"query": "{ me { id } }"})
    nested = _json_exchange(f"{url}/extra", {"action": "read"})
    other_origin = _json_exchange("https://other.example.test/api/items/abc", {"action": "read"})
    wrong_method = _json_exchange(url, {"action": "read"}, method="GET")
    item_parameter = {"name": "item_id", "in": "path", "required": True, "schema": {"type": "string"}}
    read_item = {"parameters": [item_parameter], "responses": {"200": {"description": "OK"}}}
    declared_path = "/items/{item_id}"
    path_item = {"post": read_item}
    extension = {"post": {"responses": {"200": {"description": "OK"}}}}
    paths = {declared_path: path_item, "x-preview": extension}
    extension_lookalike = _json_exchange("https://example.test/apix-preview", {"action": "read"})
    specification: dict[str, Any] = {
        "openapi": "3.1.0",
        "info": {"title": "Test", "version": "1"},
        "servers": [{"url": "https://example.test/api"}],
        "paths": paths,
    }

    if path_location == "component":
        specification["components"] = {"pathItems": {"ReadItem": path_item}}
        paths[declared_path] = {"$ref": "#/components/pathItems/ReadItem"}
    elif path_location == "array":
        specification["x-path-items"] = [path_item]
        paths[declared_path] = {"$ref": "#/x-path-items/0"}

    for candidates in ((rest, graphql), (graphql, rest)):
        discovery = Discovery()
        for entry in (*candidates, nested, other_origin, wrong_method, extension_lookalike):
            discovery.add(entry)
        files = discovery.files("browser", sign_in_url="https://example.test/home")
        files["openapi-published.json"] = json.dumps(specification)
        manifest = capture_manifest(discovery, files)

        # Inspect the published service and the exact GraphQL endpoint.
        by_endpoint = {service.endpoint: service for service in manifest.services}
        rest_service = by_endpoint["https://example.test/api"]
        graphql_service = by_endpoint[url]
        assert rest_service.observation_count == 1, "Only the concrete POST on the declared origin and segment should count"
        assert graphql_service.observation_count == 1, "Unmodeled GraphQL on the exact route should count once"
        assert rest_service.exchanges, "The REST exchange must retain its ID"
        assert graphql_service.exchanges, "The GraphQL exchange must retain its ID"
        rest_index = candidates.index(rest)
        graphql_index = candidates.index(graphql)
        rest_id = discovery.entries[rest_index]["_exchangeId"]
        graphql_id = discovery.entries[graphql_index]["_exchangeId"]
        (rest_evidence,) = rest_service.exchanges
        (graphql_evidence,) = graphql_service.exchanges
        assert rest_evidence.id == rest_id, "The REST inventory must select the matching POST"
        assert graphql_evidence.id == graphql_id, "The GraphQL inventory must select the unmodeled query"
        rest_website = captured_website(manifest, rest_service, openapi_paths=paths)
        graphql_website = captured_website(manifest, graphql_service)
        assert rest_website is None, "A template evidence match must not grant REST website eligibility"
        assert graphql_website is None, "Unmodeled traffic must not grant GraphQL website eligibility"


def _json_exchange(url: str, payload: dict[str, str], *, method: str = "POST") -> dict[str, object]:
    """Return a synthetic successful JSON exchange.

    Args:
        url: HTTPS request address.
        payload: Synthetic JSON fields for the request.
        method: HTTP method, default POST.
    """
    return {
        "request": {"url": url, "method": method, "postData": {"text": json.dumps(payload)}},
        "response": {"status": 200, "content": {"mimeType": "application/json", "text": "{}"}},
    }


def test_unmodeled_graphql_root_retains_evidence() -> None:
    """A GraphQL request to an address without a path belongs to the canonical root service."""
    discovery = Discovery()
    discovery.add(_json_exchange("https://example.test:443", {"query": "{ me { id } }"}))

    files = discovery.files("browser", sign_in_url="https://example.test/home")
    manifest = capture_manifest(discovery, files)

    (service,) = manifest.services
    assert service.endpoint == "https://example.test/", "An empty URL path must become the canonical root"
    assert service.observation_count == 1, "The unmodeled GraphQL exchange must count at the root"
    website = captured_website(manifest, service)
    assert website is None, "The observation must not make the website eligible"


def test_saved_unmodeled_graphql_keeps_its_exchange_id_on_recapture() -> None:
    """Deduplicate a timed GraphQL read against its pre-classification sanitized HAR."""
    url = "https://api.example.test/graphql"
    raw = _json_exchange(url, {"query": "{ me { id } }"})
    raw["startedDateTime"] = "2026-01-01T12:00:01Z"
    # Version one hashed anonymous operations with an empty operation name.
    legacy_id = "392f7eb6bac306c77c62242da83870798541523bfc4d561962813888f4b5747f"
    original = Discovery()
    original.add(raw)
    (saved_entry,) = original.entries
    legacy = Discovery()
    legacy.add(dict(saved_entry, _exchangeId=legacy_id))

    fresh_files = original.files("har")
    legacy_files = legacy.files("har")
    fresh_manifest = capture_manifest(original, fresh_files)
    legacy_manifest = capture_manifest(legacy, legacy_files)
    merged = merge_manifests((fresh_manifest, legacy_manifest))

    (service,) = merged.services
    assert service.observation_count == 1, "An older sanitized copy must share its fresh capture identity"


@pytest.mark.parametrize("suffix", (":read", "%3Aread"), ids=("literal-colon", "encoded-colon"))
def test_template_suffix_matches_both_url_spellings_within_one_segment(suffix: str) -> None:
    """Count requests with a declared suffix while rejecting extra path segments.

    Args:
        suffix: Literal or percent-encoded spelling of the declared suffix.
    """
    origin = "https://example.test"
    path = f"/items/{{item_id}}{suffix}"
    parameter = {"name": "item_id", "in": "path", "required": True, "schema": {"type": "string"}}
    operation = {"parameters": [parameter], "responses": {"200": {"description": "OK"}}}
    spec = {"openapi": "3.1.0", "info": {"title": "Test", "version": "1"}, "servers": [{"url": origin}], "paths": {path: {"post": operation}}}
    discovery = Discovery()
    request_paths = ("/items/abc:read", "/items/def%3Aread", "/items/abc/def:read", "/items/abc:edit", "/items/:read")
    for request_path in request_paths:
        discovery.add(_json_exchange(origin + request_path, {"action": "read"}))

    files = discovery.files("har")
    files["openapi-published.json"] = json.dumps(spec)
    manifest = capture_manifest(discovery, files)

    # A parameter needs a nonempty value within the same segment as the suffix.
    (service,) = manifest.services
    assert service.observation_count == 2, "Both suffix spellings must count without accepting empty values, extra segments or wrong suffixes"


@pytest.mark.parametrize(
    ("template", "expected_count"),
    [("/items/{item_id}", 2), ("/items/{item_id}:read", 0), ("/items/%7Bid_{item_id}%7D", 0)],
    ids=("whole-segment", "unproven-suffix", "placeholder-shaped-literal"),
)
def test_masked_uuid_paths_only_prove_whole_segment_parameters(template: str, expected_count: int) -> None:
    """Keep UUIDs private and count only path requirements supported by the retained segments.

    Args:
        template: Published REST operation path.
        expected_count: Number of exchanges the sanitized paths can substantiate.
    """
    origin = "https://example.test"
    identifier = "00000000-0000-4000-8000-000000000001"
    tails = (":read", ":edit", "/other")
    discovery = Discovery()
    for index, tail in enumerate(tails):
        entry = _json_exchange(f"{origin}/items/{identifier}{tail}", {"action": "read"})
        entry["startedDateTime"] = f"2026-01-01T00:00:0{index}Z"
        discovery.add(entry)

    parameter = {"name": "item_id", "in": "path", "required": True, "schema": {"type": "string"}}
    operation = {"parameters": [parameter], "responses": {"200": {"description": "OK"}}}
    spec = {"openapi": "3.1.0", "info": {"title": "Test", "version": "1"}, "servers": [{"url": origin}], "paths": {template: {"post": operation}}}
    files = discovery.files("har")
    files["openapi-published.json"] = json.dumps(spec)
    manifest = capture_manifest(discovery, files)

    (service,) = manifest.services
    serialized_files = json.dumps(files)
    assert identifier not in serialized_files, "The UUID must not appear in exported files"
    assert service.observation_count == expected_count, f"Expected {expected_count} proven exchanges for {template}"


@pytest.mark.parametrize(
    ("scope", "override", "declared_override", "hits"),
    [
        ("path", "https://override.example.test/v2", False, {"https://example.test/api": 0}),
        ("operation", "https://example.test/other", True, {"https://example.test/api": 0, "https://example.test/other": 1}),
        ("operation", "https://example.test:443/%61pi/", False, {"https://example.test/api": 1}),
        ("operation", "https://example.test:8443/api", False, {"https://example.test/api": 0}),
    ],
    ids=("different-path-server", "different-operation-prefix", "canonical-same-prefix", "different-port"),
)
def test_exchange_counts_follow_effective_servers_for_published_operations(
    scope: str,
    override: str,
    declared_override: bool,
    hits: dict[str, int],
) -> None:
    """Attribute a matching request only to a published service that owns the operation.

    Args:
        scope: OpenAPI level declaring the server override, path or operation.
        override: Server URL that supersedes the top-level default.
        declared_override: Also publish the override as a top-level service when true.
        hits: Expected exchange count by published service endpoint.
    """
    primary = "https://example.test/api"
    operation = {"responses": {"200": {"description": "OK"}}}
    path_item: dict[str, Any] = {"post": operation}
    owner = path_item if scope == "path" else operation
    owner["servers"] = [{"url": override}, {"url": override}]
    servers = [{"url": primary}]
    if declared_override:
        servers.append({"url": override})
    spec = {"openapi": "3.1.0", "info": {"title": "Inventory", "version": "1"}, "servers": servers, "paths": {"/items": path_item}}

    # Replay the same request at both prefixes and at an unrelated nondefault port.
    discovery = Discovery()
    for address in (primary, override, "https://example.test:8443/api"):
        base = address.rstrip("/")
        entry = _json_exchange(f"{base}/items", {"action": "read"})
        entry["startedDateTime"] = "2026-01-01T00:00:00Z"
        discovery.add(entry)

    files = discovery.files("har")
    files["openapi-published.json"] = json.dumps(spec)
    manifest = capture_manifest(discovery, files)

    published_services = (service for service in manifest.services if service.confidence is Confidence.PUBLISHED)
    counts = {service.endpoint: service.observation_count for service in published_services}
    assert counts == hits, f"Expected evidence only at effective published servers, got {counts}"
    saved_har = json.loads(files["capture.har"])
    entry_count = len(saved_har["log"]["entries"])
    assert entry_count == 3, "Evidence selection must preserve all requests in the HAR"


def test_referenced_path_server_is_inherited_unless_an_operation_overrides_it() -> None:
    """Resolve relative servers for a bundled Path Item and honor operation precedence."""
    origin = "https://example.test"
    definitions = f"{origin}/docs/openapi.json"
    path_item = {
        "servers": [{"url": "../other"}],
        "get": {"responses": {"200": {"description": "OK"}}},
        "post": {"servers": [{"url": "../api"}], "responses": {"200": {"description": "OK"}}},
    }
    specification = {
        "openapi": "3.1.0",
        "info": {"title": "Inventory", "version": "1"},
        "servers": [{"url": "../api"}, {"url": "../other"}],
        "paths": {"/items": {"$ref": "#/components/pathItems/Items"}},
        "components": {"pathItems": {"Items": path_item}},
    }
    content = json.dumps(specification, indent=2) + "\n"
    discovery = Discovery()
    discovery.record_definition("openapi", content, definitions)
    for prefix in ("/api", "/other"):
        for method in ("GET", "POST"):
            entry = _json_exchange(f"{origin}{prefix}/items", {"action": "read"}, method=method)
            discovery.add(entry)

    files = discovery.files("har")
    manifest = capture_manifest(discovery, files)

    # Only the POST at /api and the GET at /other belong to the published services.
    _api_get, api_post, other_get, _other_post = discovery.entries
    expected_exchanges = {
        f"{origin}/api": {api_post["_exchangeId"]},
        f"{origin}/other": {other_get["_exchangeId"]},
    }
    published_services = (service for service in manifest.services if service.confidence is Confidence.PUBLISHED)
    observed_exchanges = {service.endpoint: {exchange.id for exchange in service.exchanges or ()} for service in published_services}
    assert observed_exchanges == expected_exchanges, "The operation list must override the inherited path server for that method"


@pytest.mark.parametrize("include_alternate", [False, True], ids=("one-published-base", "collapsed-published-bases"))
def test_masked_server_prefix_cannot_prove_a_published_literal(include_alternate: bool) -> None:
    """Keep the HAR even when masking erases the published server prefix.

    Args:
        include_alternate: Add a second literal top-level server that masks to the same endpoint.
    """
    origin = "https://example.test"
    primary = f"{origin}/123"
    alternate = f"{origin}/456"
    published_servers = [{"url": primary}]
    if include_alternate:
        published_servers.append({"url": alternate})
    effective_server = alternate if include_alternate else primary
    operation = {"servers": [{"url": effective_server}], "responses": {"200": {"description": "OK"}}}
    specification = {
        "openapi": "3.1.0",
        "info": {"title": "Inventory", "version": "1"},
        "servers": published_servers,
        "paths": {"/items": {"post": operation}},
    }
    discovery = Discovery()
    for index, address in enumerate((primary, alternate)):
        entry = _json_exchange(f"{address}/items", {"action": "read"})
        entry["startedDateTime"] = f"2026-01-01T00:00:0{index}Z"
        discovery.add(entry)

    files = discovery.files("har")
    files["openapi-published.json"] = json.dumps(specification)
    manifest = capture_manifest(discovery, files)

    published = (service for service in manifest.services if service.confidence is Confidence.PUBLISHED)
    (service,) = published
    assert service.observation_count == 0, "A masked prefix cannot prove either original server path"
    har = files["capture.har"]
    assert "/123/items" not in har, "The first server segment must remain masked in the HAR"
    assert "/456/items" not in har, "The second server segment must remain masked in the HAR"
    saved_har = json.loads(har)
    entry_count = len(saved_har["log"]["entries"])
    assert entry_count == 2, "The HAR must retain both requests"
