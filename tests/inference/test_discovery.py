"""Check redaction and inferred API definitions for synthetic network exchanges."""

import base64
import json
import os
from dataclasses import dataclass
from itertools import permutations
from pathlib import Path
from typing import Any

import pytest
from graphql import build_schema, get_introspection_query, graphql_sync

from website_client.browser import BrowserError
from website_client.cli import main
from website_client.definitions import graphql_schema, openapi_document
from website_client.discovery import Discovery, import_har, publish
from website_client.discovery_manifest import merge_manifests
from website_client.manifest_capture import capture_manifest


@pytest.fixture
def private_value() -> str:
    """Supply a marker for checking discovery redaction.

    Returns:
        The synthetic string tests put in private inputs and expect to be
        absent from saved files.
    """
    return "private-value-never-persist"


def synthetic_exchange(
    url: str | None = None,
    payload: dict[str, Any] | None = None,
    response: dict[str, Any] | None = None,
    *,
    private_marker: str = "private-exchange-value",
) -> dict[str, Any]:
    """Build a synthetic HTTP exchange with the caller's private marker.

    Args:
        url: Request URL. Omit for a sample item URL with a private query value.
        payload: JSON object sent as POST, or None for a GET with no body.
        response: JSON object to return, or None for the sample item.
        private_marker: Test value to place in headers, cookies and any default body.

    Returns:
        One HAR entry with a request and a successful JSON response. Both
        include synthetic authentication headers for redaction tests.
    """
    if url is None:
        url = "https://example.test/api/items/123?search=" + private_marker
    request = {
        "url": url,
        "method": "GET" if payload is None else "POST",
        "headers": [{"name": "Authorization", "value": private_marker}],
        "cookies": [{"name": "session", "value": private_marker}],
    }
    if payload is not None:
        request["postData"] = {"text": json.dumps(payload)}
    return {
        "request": request,
        "time": 12,
        "response": {
            "status": 200,
            "headers": [{"name": "Set-Cookie", "value": private_marker}],
            "content": {
                "mimeType": "application/json",
                "text": json.dumps(response if response is not None else {"id": private_marker, "price": 23.81, "active": True}),
            },
        },
    }


def test_infers_one_rest_route_from_two_item_requests_and_redacts_the_har(private_value: str) -> None:
    """Require one parameterized REST route and two sanitized HAR entries.

    Args:
        private_value: Test value that must be removed from both captured exchanges.
    """
    discovery = Discovery()
    second_item_url = f"https://example.test/api/items/456?search={private_value}"
    discovery.add(synthetic_exchange(private_marker=private_value))
    discovery.add(synthetic_exchange(second_item_url, private_marker=private_value))

    files = discovery.files("har")

    assert private_value not in json.dumps(files)
    assert "Authorization" not in json.dumps(files)
    assert len(discovery.endpoints) == 1
    spec = json.loads(files["openapi-inferred-0001.json"])
    openapi_document(spec)
    operation = spec["paths"]["/api/items/{id_3}"]["get"]

    assert operation["x-discovery-inferred"] is True
    assert operation["parameters"][0]["required"] is True
    schema = operation["responses"]["200"]["content"]["application/json"]["schema"]

    assert schema["properties"]["price"] == {"type": "number"}
    assert "required" not in schema
    har = json.loads(files["capture.har"])

    assert len(har["log"]["entries"]) == 2
    first_request = har["log"]["entries"][0]["request"]

    assert first_request["headers"] == []
    assert "{" not in first_request["url"]

    reimported = Discovery()
    for captured in har["log"]["entries"]:
        reimported.add(captured)

    assert next(iter(reimported.endpoints.values()))["path"] == "/api/items/{id_3}"


def test_exports_both_graphql_operations_without_private_comments_or_values(private_value: str) -> None:
    """Require two named operations with no private comments or captured variables.

    Args:
        private_value: Test value in a query comment and an argument value.
    """
    discovery = Discovery()
    for name in ("Items", "People"):
        discovery.add(
            synthetic_exchange(
                "https://graphql.example.test/graphql?operationName=" + name,
                {
                    "operationName": name,
                    "query": f"# {private_value}\nquery {name}($first: Int) {{ items(first: $first) {{ id }} }}",
                    "variables": {"first": 10, "private": private_value},
                },
                private_marker=private_value,
            )
        )

    files = discovery.files("har")

    assert len(discovery.endpoints) == 2
    assert len([name for name in files if name.startswith("operations-")]) == 2
    exported_operations = files["operations.graphql"]

    assert "query Items" in exported_operations
    assert "query People" in exported_operations
    assert not any(name.startswith("openapi-inferred") for name in files)
    assert private_value not in json.dumps(files)
    assert {item["graphql"]["name"] for item in discovery.endpoints.values()} == {
        "Items",
        "People",
    }


@pytest.mark.parametrize(
    ("literal", "private_marker"),
    [('"private-inline-value"', "private-inline-value"), ("123", None), ("PRIVATE_ENUM", "PRIVATE_ENUM"), ("true", None)],
)
def test_graphql_literal_values_are_not_exported(literal: str, private_marker: str | None) -> None:
    """Require documents with literal arguments to be excluded from exported operations.

    Args:
        literal: GraphQL string, integer, enum or boolean literal to include in the request.
        private_marker: Distinct literal value to check for across every saved file.
    """
    discovery = Discovery()
    discovery.add(
        synthetic_exchange(
            "https://example.test/graphql",
            {
                "operationName": "Items",
                "query": f"query Items {{ items(value: {literal}) {{ id }} }}",
            },
        )
    )

    files = discovery.files("har")

    exported_operation_documents = [name for name in files if name.endswith(".graphql")]
    assert exported_operation_documents == []
    assert next(iter(discovery.endpoints.values()))["graphql"]["document"] is None
    if private_marker is not None:
        assert private_marker not in json.dumps(files)


def test_exports_a_schema_from_a_successful_introspection_response() -> None:
    """Require the exported schema to contain the query and item types."""
    schema = build_schema("type Query { items: [Item!]! } type Item { id: ID! }")
    introspection = graphql_sync(schema, get_introspection_query()).formatted
    discovery = Discovery()
    discovery.add(
        synthetic_exchange(
            "https://example.test/graphql",
            {"operationName": "IntrospectionQuery", "query": get_introspection_query()},
            introspection,
        )
    )

    files = discovery.files("har")
    exported_schema = next(text for name, text in files.items() if name.startswith("graphql-schema-downloaded"))

    assert "type Query" in exported_schema
    assert "type Item" in exported_schema
    assert graphql_schema(exported_schema) == exported_schema


def test_exports_published_openapi_beside_inferred_openapi() -> None:
    """Require the published definition to survive unchanged beside the inferred one."""
    published_spec = {
        "openapi": "3.1.0",
        "info": {"title": "Example", "version": "1"},
        "paths": {
            "/items": {
                "get": {
                    "operationId": "list_items",
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
    }
    discovery = Discovery()
    discovery.add(synthetic_exchange("https://example.test/openapi.json", response=published_spec))

    files = discovery.files("har")
    downloaded_openapi = next(text for name, text in files.items() if name.startswith("openapi-downloaded"))

    assert json.loads(downloaded_openapi) == published_spec
    assert "openapi-inferred-0001.json" in files


def test_openapi_with_an_external_reference_explains_how_to_import_it() -> None:
    """Require an error that tells the caller to bundle the external reference."""
    spec = {
        "openapi": "3.1.0",
        "info": {"title": "Example", "version": "1"},
        "paths": {},
        "components": {"schemas": {"A": {"$ref": "https://example.test/private"}}},
    }

    with pytest.raises(BrowserError, match="Bundle external"):
        openapi_document(spec)


def test_graphql_schema_import_rejects_an_operations_document() -> None:
    """Require a schema import to report when the input contains operations only."""
    with pytest.raises(BrowserError, match="Operations alone"):
        graphql_schema("query Items { items { id } }")


def test_auth_routes_are_omitted_and_bounds_are_reported() -> None:
    """Require only the first item read to survive the auth and count filters."""
    discovery = Discovery(1)
    auth_request = synthetic_exchange("https://example.test/oauth/token")
    item_request = synthetic_exchange("https://example.test/items")
    extra_request = synthetic_exchange("https://example.test/extra")

    discovery.add(auth_request)
    discovery.add(item_request)
    discovery.add(extra_request)
    files = discovery.files("har")

    saved_har = json.loads(files["capture.har"])
    [saved_exchange] = saved_har["log"]["entries"]
    report = json.loads(files["discovery.json"])
    assert saved_exchange["request"]["url"] == "https://example.test/items"
    assert report["omitted"] == 2
    assert report["bounded"] is True
    assert report["completeServiceCoverage"] is False
    assert report["liveVerified"] is False


def test_offline_har_import_preserves_source_and_writes_private_files(tmp_path: Path, private_value: str) -> None:
    """Require an unchanged source and a private export that cannot be overwritten.

    Args:
        tmp_path: Directory for the original HAR and the generated report files.
        private_value: Captured value that must be absent from the export.
    """
    source = tmp_path / "source.har"
    document = {"log": {"version": "1.2", "entries": [synthetic_exchange(private_marker=private_value)]}}
    source.write_text(json.dumps(document))
    original = source.read_bytes()
    output = tmp_path / "result"

    exit_code = main(["discover", "--har", str(source), "--output", str(output)])

    assert exit_code == 0
    assert source.read_bytes() == original
    output_files = list(output.iterdir())
    exported_text = "".join(item.read_text() for item in output_files)

    assert private_value not in exported_text
    if os.name != "nt":
        output_permissions = output.stat().st_mode & 0o777
        assert output_permissions == 0o700
        for item in output_files:
            file_permissions = item.stat().st_mode & 0o777
            assert file_permissions == 0o600, item.name
    with pytest.raises(BrowserError, match="already exists"):
        publish(output, {"capture.har": "replace"})


def test_decodes_base64_json_and_exports_only_redacted_values(private_value: str) -> None:
    """Expect the decoded response to keep its fields with redacted values.

    Args:
        private_value: Input value encoded in the original HTTP response body.
    """
    captured = synthetic_exchange(private_marker=private_value)
    original_response_body = captured["response"]["content"]
    original_response_body["text"] = base64.b64encode(original_response_body["text"].encode()).decode()
    original_response_body["encoding"] = "base64"
    expected_redacted_body = {"id": "[REDACTED]", "price": 0.0, "active": False}
    discovery = Discovery()

    discovery.add(captured)
    saved_files = discovery.files("har")
    saved_har = json.loads(saved_files["capture.har"])

    [saved_exchange] = saved_har["log"]["entries"]
    saved_response_body = saved_exchange["response"]["content"]
    assert json.loads(saved_response_body["text"]) == expected_redacted_body
    assert "encoding" not in saved_response_body
    assert private_value not in json.dumps(saved_files)


def test_malformed_har_reports_the_format_error_without_echoing_input(tmp_path: Path, private_value: str) -> None:
    """Expect an invalid-HAR diagnostic that leaves the original file content private.

    Args:
        tmp_path: Directory for the malformed HAR file.
        private_value: Text to put in the file and check for in the error.
    """
    source = tmp_path / "invalid.har"
    source.write_text(private_value)

    with pytest.raises(BrowserError, match="Supply a valid HAR") as error:
        import_har(source)

    assert private_value not in str(error.value)


def test_offline_har_never_opens_browser(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Offline discovery succeeds without constructing a browser session.

    Args:
        tmp_path: Directory for the source HAR and discovery output.
        monkeypatch: Fixture used to fail the test if browser construction starts.
    """
    monkeypatch.setattr(
        "website_client.cli.BrowserSession",
        lambda *_a, **_k: pytest.fail("Offline import opened a browser"),
    )
    source = tmp_path / "source.har"
    source.write_text(json.dumps({"log": {"entries": [synthetic_exchange()]}}))
    output = tmp_path / "out"

    exit_code = main(["discover", "--har", str(source), "--output", str(output)])

    assert exit_code == 0


def test_unknown_graphql_is_not_folded_into_rest() -> None:
    """Unmodeled GraphQL stays marked as GraphQL without inferred REST output."""
    discovery = Discovery()
    discovery.add(synthetic_exchange("https://example.test/graphql", {"query": "{ items { id } }"}))

    assert not any(name.startswith("openapi-inferred") for name in discovery.files("har"))

    assert next(iter(discovery.endpoints.values()))["graphqlUnmodeled"] is True


def test_graphql_definition_conflicts_are_explicit() -> None:
    """Different definitions sharing a GraphQL name suppress export and report the conflict."""
    discovery = Discovery()
    for field in ("id", "name"):
        discovery.add(
            synthetic_exchange(
                "https://example.test/graphql",
                {
                    "operationName": "Items",
                    "query": f"query Items {{ items {{ {field} }} }}",
                },
            )
        )

    files = discovery.files("har")

    assert "operations.graphql" not in files
    assert json.loads(files["discovery.json"])["graphqlDefinitionConflicts"] == ["Items"]


def test_exports_graphql_schema_text_from_a_schema_response() -> None:
    """Require a schema served as GraphQL text to appear in the export."""
    discovery = Discovery()
    captured = synthetic_exchange("https://example.test/schema.graphql")
    captured["response"]["content"] = {
        "mimeType": "application/graphql",
        "text": "type Query { hello: String! }",
    }
    discovery.add(captured)

    files = discovery.files("har")

    assert any(name.startswith("graphql-schema-downloaded") for name in files)


def test_flags_an_unsupported_request_body_and_omits_its_value() -> None:
    """Require an unmodeled body flag without the form text in saved files."""
    discovery = Discovery()
    form_text = "private-unmodeled-form"
    captured = synthetic_exchange("https://example.test/custom")
    captured["request"].update(method="POST", postData={"text": form_text})

    discovery.add(captured)

    files = discovery.files("har")

    assert form_text not in json.dumps(files)
    assert any(item.get("requestBodyUnmodeled") for item in discovery.endpoints.values())


def test_repeated_samples_keep_unique_counts_and_stable_response_shapes() -> None:
    """A timed copy counts once while a second request preserves its different shape."""
    # A copy and a second read share a timestamp but differ in structure.
    total_read = synthetic_exchange(response={"total": 1})
    total_read.update(startedDateTime="2026-02-01T00:00:00Z", _requestId="one")
    currency_read = synthetic_exchange(response={"currency": "USD"})
    currency_read.update(startedDateTime=total_read["startedDateTime"], _requestId="two")

    # Change arrival order without changing the inputs.
    original = _discover_entries(total_read, total_read, currency_read)
    reordered = _discover_entries(currency_read, total_read, total_read)

    # Counts and inferred fields must agree across both captures.
    for files in (original.files, reordered.files):
        report = json.loads(files["discovery.json"])
        (endpoint,) = report["endpoints"]
        assert report["observations"] == 2, f"Expected two distinct reads in the report, got {report['observations']}"
        assert endpoint["observations"] == 2, f"Expected two reads for the route, got {endpoint['observations']}"

    definition = original.definition
    assert definition == reordered.definition, "Reordering samples must preserve the inferred schema"
    assert '"total"' in definition, "The first sample's total field must survive"
    assert '"currency"' in definition, "The second sample's currency field must survive"


@dataclass
class _Capture:
    """Pair finalized observations with their exported files."""

    discovery: Discovery
    files: dict[str, str]

    @property
    def definition(self) -> str:
        """Return the first inferred OpenAPI document or fail if none was exported."""
        return self.files["openapi-inferred-0001.json"]


def _discover_entries(*entries: dict[str, Any]) -> _Capture:
    """Return finalized observations and exported file contents keyed by filename.

    Args:
        entries: Synthetic HAR entries to process in the supplied order.
    """
    # Finalize once after the entire ordered stream has been seen.
    discovery = Discovery()
    for entry in entries:
        discovery.add(entry)
    files = discovery.files("har")
    return _Capture(discovery, files)


def test_script_urls_remain_unresolved_without_copying_values(private_value: str) -> None:
    """A dynamic fetch retains a script reference and pattern without becoming an API route.

    Args:
        private_value: Synthetic value placed in the script and source query.
    """
    # Put the marker in both the script location and the fetch argument.
    script_url = "https://example.test/app.js"
    entry = synthetic_exchange(f"{script_url}?key={private_value}")
    script = f'fetch("/api/{private_value}?token={private_value}"); fetch(dynamicUrl)'
    entry["response"]["content"] = {"mimeType": "application/javascript", "text": script}

    capture = _discover_entries(entry)
    files = capture.files

    # Only the observed script is traffic. Both calls remain unverified.
    report = json.loads(files["discovery.json"])
    references = report["unresolvedUrls"]
    patterns = [reference["pattern"] for reference in references]
    sources = {reference["source"] for reference in references}
    serialized_files = json.dumps(files)
    assert private_value not in serialized_files, "Source text and query values must stay private"
    assert patterns == ["/api/{segment}", "{expression}"], f"Expected a masked path and an unresolved expression, got {patterns}"
    assert sources == {script_url}, f"Expected only the query-free script location, got {sources}"
    endpoint_count = len(report["endpoints"])
    assert endpoint_count == 1, "Only the observed script request can count as traffic"


def test_late_collection_and_sanitized_reimport_preserve_exchange_identity() -> None:
    """Collection order and HAR sanitization preserve distinct reads with equal timestamps."""
    collection = synthetic_exchange("https://example.test/orders", response={"items": [{"id": "abc"}]})
    detail = synthetic_exchange("https://example.test/orders/abc", response={"id": "abc"})
    detail.update(startedDateTime="2026-02-01T00:00:00Z", _requestId="first")
    other_detail = dict(detail, _requestId="second")

    # Finalize each order before replaying its sanitized HAR.
    early = _discover_entries(collection, detail, other_detail)
    late = _discover_entries(detail, other_detail, collection)
    for capture in (early, late):
        saved_har = json.loads(capture.files["capture.har"])
        entries = saved_har["log"]["entries"]
        saved_ids = {entry["_exchangeId"] for entry in entries}
        distinct_count = len(saved_ids)

        # Verify the original IDs independently of the replay.
        assert distinct_count == 3, f"Expected three distinct exchanges despite identical detail timestamps, got {distinct_count}"
        replay = _discover_entries(*entries)
        assert replay.discovery.exchange_ids == capture.discovery.exchange_ids, "Reimport must retain the original exchange identities"

    # Collection order must not change either exported representation.
    assert early.definition == late.definition, "A late collection must yield the same route template"
    assert early.discovery.exchange_ids == late.discovery.exchange_ids, "A late collection must preserve exchange IDs by route"


def test_invalid_duration_cannot_create_an_observation() -> None:
    """A discarded entry leaves no endpoint inventory referencing an empty HAR."""
    entry = synthetic_exchange()
    entry["time"] = "invalid"
    discovery = Discovery()

    discovery.add(entry)

    assert discovery.omitted == 1, f"Expected one omitted exchange, got {discovery.omitted}"
    assert not discovery.entries, "An invalid duration must exclude the HAR entry"
    assert not discovery.exchange_ids, "An omitted entry must not contribute an exchange ID"
    assert not discovery.endpoints, "An omitted entry must not create a route"


def test_failed_reads_share_proven_template_in_both_capture_orders() -> None:
    """A failed read at a proven detail path keeps its status and hides the record ID in either order."""
    origin = "https://example.test"
    collection_url = f"{origin}/orders"
    collection = synthetic_exchange(collection_url, response={"items": [{"id": "abc"}, {"id": "def"}]})
    first = synthetic_exchange(f"{collection_url}/abc", response={"id": "abc"})
    second = synthetic_exchange(f"{collection_url}/def", response={"id": "def"})
    failure = synthetic_exchange(f"{collection_url}/abc", response={})
    failure["response"]["status"] = 404

    # Vary when the collection proves the shared route.
    early = _discover_entries(collection, first, failure, second)
    late = _discover_entries(first, failure, second, collection)

    # Both successful and failed reads must be masked.
    for files in (early.files, late.files):
        serialized_files = json.dumps(files)
        assert "/orders/abc" not in serialized_files, "The failed read must also hide the identified record"
        assert "/orders/def" not in serialized_files, "The second detail read must hide its identifier"

    assert early.definition == late.definition, "Collection order must preserve the inferred definition"
    assert early.discovery.exchange_ids == late.discovery.exchange_ids, "Collection order must preserve exchange IDs by route"
    detail_path = "/orders/{id_2}"
    detail_route = (origin, detail_path, "GET", "")
    detail_ids = early.discovery.exchange_ids.get(detail_route, set())
    detail_count = len(detail_ids)
    assert detail_count == 2, f"Expected one success and one failure after deduplication, got {detail_count} IDs"
    specification = json.loads(early.definition)
    detail_operation = specification["paths"][detail_path]["get"]
    statuses = set(detail_operation["responses"])
    assert statuses == {"200", "404"}, f"Expected both status codes on the shared detail route, got {statuses}"


def test_fractional_capture_times_distinguish_reads_across_time_zones() -> None:
    """Count distinct submicrosecond instants once each, including an offset copy."""
    # Only the final fractional digit distinguishes the two original reads.
    first = synthetic_exchange()
    first["startedDateTime"] = "2026-02-01T00:00:00.1234561Z"
    second = dict(first, startedDateTime="2026-02-01T00:00:00.1234562Z")
    copy = dict(first, startedDateTime="2026-02-01T01:00:00.12345610+01:00")

    # Compare the saved identities directly so a collision cannot hide a duplicate.
    capture = _discover_entries(first, second, copy)
    identities = (entry["_exchangeId"] for entry in capture.discovery.entries)
    first_id, second_id, copy_id = identities

    assert first_id != second_id, "Distinct fractional seconds must produce separate exchanges"
    assert first_id == copy_id, "Equivalent offsets and trailing zeros must preserve the exchange"


def test_utc_underflow_rejects_the_read_before_discovery_changes() -> None:
    """Reject a timestamp before UTC year one without recording even collection evidence."""
    # This local time is representable until the offset is applied.
    entry = synthetic_exchange(response={"items": [{"id": "example"}]})
    entry["startedDateTime"] = "0001-01-01T00:00:00+01:00"
    discovery = Discovery()

    discovery.add(entry)

    # No later request can use evidence from the rejected read.
    assert discovery.omitted == 1, "A UTC underflow must count as one omission"
    assert not discovery.entries, "The rejected read must leave no HAR entry"
    assert not discovery.endpoints, "The rejected read must leave no endpoint"
    assert not discovery.definitions, "The rejected read must leave no definition"
    assert not discovery.collection_ids, "The rejected read must leave no collection IDs"
    assert not discovery.exchange_ids, "The rejected read must leave no exchange identity"

    # A later valid read still gets the first slot.
    discovery.add(synthetic_exchange())
    retained_count = len(discovery.entries)
    assert retained_count == 1, "A valid read after underflow must still be retained"


def test_utc_underflow_cannot_register_a_graphql_endpoint() -> None:
    """Reject an out-of-range timestamp before observing a GraphQL operation."""
    entry = synthetic_exchange(payload={"query": "query Read { items { id } }"})
    entry["startedDateTime"] = "0001-01-01T00:00:00+01:00"
    discovery = Discovery()

    discovery.add(entry)

    # Operation discovery runs earlier than REST endpoint creation.
    assert discovery.omitted == 1, "The invalid GraphQL exchange must be omitted"
    assert not discovery.graphql_endpoints, "A rejected request cannot establish a GraphQL endpoint"
    assert not discovery.documents, "A rejected query cannot supply a document"


def test_created_detail_is_masked_only_with_collection_evidence_in_either_order() -> None:
    """Hide created IDs even when the collection arrives last without assuming every POST creates a collection."""
    # The collection proves the route but does not contain the new record yet.
    url = "https://example.test/orders"
    collection = synthetic_exchange(url, response={"items": [{"id": "other"}]})
    creation = synthetic_exchange(url, response={"id": "created-record"})
    creation["request"]["method"] = "POST"
    creation["response"]["status"] = 201
    detail = synthetic_exchange(f"{url}/created-record", response={"id": "created-record"})

    # The control has matching IDs but no independent collection read.
    orders = permutations((collection, creation, detail))
    captures = [_discover_entries(*order) for order in orders]
    unproven = _discover_entries(creation, detail)
    manifests = (capture_manifest(capture.discovery, capture.files) for capture in captures)
    merged = merge_manifests(tuple(manifests))

    # Check the saved evidence as well as the route used for merging.
    for capture in captures:
        serialized = json.dumps(capture.files)
        assert "created-record" not in serialized, "A confirmed detail path must never expose the created ID"
    (service,) = merged.services
    assert service.observation_count == 3, "All six orders must agree on the same three exchanges"
    assert not unproven.discovery.collection_ids, "Creation alone must not establish a collection"
    assert "/orders/created-record" in unproven.definition, "Without collection evidence a public route must stay literal"


def test_body_shape_indexes_scale_and_keep_all_variants_in_any_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """Count shape serialization work and preserve every retained alternative in sorted order.

    Args:
        monkeypatch: Restores the JSON serializer after counting canonical keys.
    """
    # Use over a hundred distinct shapes so repeated work and accidental truncation are visible.
    distinct_shapes = 160
    indices = range(distinct_shapes)
    entries = [synthetic_exchange(payload={f"input_{index}": index}, response={f"field_{index}": index}) for index in indices]
    serializer = json.dumps
    shape_serializations = 0

    def count_serialization(value: object, **options: Any) -> str:
        """Count canonical serializations of individual inferred request and response shapes.

        Args:
            value: Object passed to the JSON serializer.
            options: Keyword options forwarded to the original serializer.
        """
        nonlocal shape_serializations
        canonical_shape = options.get("sort_keys") and isinstance(value, dict) and "properties" in value
        if canonical_shape:
            shape_serializations += 1
        return serializer(value, **options)

    monkeypatch.setattr(json, "dumps", count_serialization)
    first = _discover_entries(*entries)
    second = _discover_entries(*reversed(entries))

    # Each sample contributes at most one canonical key to the index.
    samples = len(entries)
    capture_orders = (first, second)
    bodies_per_sample = 2
    expected_keys = len(capture_orders) * samples * bodies_per_sample
    assert shape_serializations == expected_keys, f"Expected one canonical key per body in each capture, got {shape_serializations}"
    definition = json.loads(first.definition)
    (operation,) = definition["paths"].values()
    post = operation["post"]
    response = post["responses"]["200"]["content"]["application/json"]
    variants = response["schema"]["anyOf"]
    variant_count = len(variants)
    assert variant_count == samples, f"Expected all {samples} distinct shapes, got {variant_count}"
    request_body = post["requestBody"]["content"]["application/json"]
    request_variant_count = len(request_body["schema"]["anyOf"])
    assert request_variant_count == samples, f"Expected all {samples} request shapes, got {request_variant_count}"
    assert first.definition == second.definition, "Reversing samples must preserve the complete ordered union"
    observation_count = len(first.discovery.entries)
    assert observation_count == samples, "Indexing schema details must retain all HAR observations"


@pytest.mark.parametrize("media_type", ["application/json", "application/pdf"])
def test_nested_collection_routes_and_har_replay_agree_in_every_order(media_type: str) -> None:
    """Mask parent and child IDs across JSON and binary reads in all six capture orders.

    Args:
        media_type: JSON detail or binary download returned by the nested request.
    """
    root = "https://example.test/folders"
    parent = "private-team"
    child = "private-report"
    collection = synthetic_exchange(root, response={"items": [{"id": parent}]})
    nested_collection = synthetic_exchange(f"{root}/{parent}", response={"id": parent, "children": [{"id": child}]})
    detail = synthetic_exchange(f"{root}/{parent}/{child}", response={"id": child})
    if media_type == "application/pdf":
        detail["response"]["content"] = {"mimeType": media_type, "text": ""}

    orders = permutations((collection, nested_collection, detail))
    captures = [_discover_entries(*order) for order in orders]
    expected_paths = {"/folders", "/folders/{id_2}", "/folders/{id_2}/{id_3}"}
    expected_exchange_ids = captures[0].discovery.exchange_ids
    expected_definition = captures[0].definition

    # Check the emitted HAR and definition before verifying a sanitized reimport.
    for capture in captures:
        serialized_files = json.dumps(capture.files)
        assert parent not in serialized_files, "Parent IDs must stay out of every exported file"
        assert child not in serialized_files, "Child IDs must stay out of every exported file"
        definition = json.loads(capture.definition)
        observed_paths = set(definition["paths"])
        assert observed_paths == expected_paths, f"Expected all three sanitized routes, got {observed_paths}"
        assert capture.definition == expected_definition, "Reordering the nested reads must preserve the inferred definition"
        assert capture.discovery.exchange_ids == expected_exchange_ids, "Reordering the nested reads must preserve exchange IDs"

        saved_har = json.loads(capture.files["capture.har"])
        replay = _discover_entries(*saved_har["log"]["entries"])
        assert replay.discovery.exchange_ids == expected_exchange_ids, "Reimport must preserve the sanitized route inventory"


def test_late_parent_redacts_already_exported_partial_download_and_collection() -> None:
    """A later collection can mask an ancestor of a previously exported download."""
    root = "https://example.test/orders"
    parent = "private-parent"
    child = "private-invoice"
    collection = synthetic_exchange(root, response={"items": [{"id": parent}]})
    invoices = synthetic_exchange(f"{root}/{parent}/invoices", response={"items": [{"id": child}]})
    download = synthetic_exchange(f"{root}/{parent}/invoices/{child}")
    download["response"]["content"] = {"mimeType": "application/pdf", "text": ""}

    expected = _discover_entries(collection, invoices, download)
    orders = permutations((collection, invoices, download))
    for first, second, last in orders:
        discovery = Discovery()
        discovery.add(first)
        discovery.add(second)
        discovery.files("har")
        discovery.add(last)
        files = discovery.files("har")

        # Both the collection and its download must lose the proven parent identifier.
        serialized_files = json.dumps(files)
        assert parent not in serialized_files, "Late ancestor proof must also redact the collection URL"
        assert child not in serialized_files, "The nested download must keep its child mask"
        assert discovery.exchange_ids == expected.discovery.exchange_ids, "A previous export must not affect final exchange IDs"
        saved_har = json.loads(files["capture.har"])
        replay = _discover_entries(*saved_har["log"]["entries"])
        assert replay.discovery.exchange_ids == expected.discovery.exchange_ids, "Replaying the final HAR must keep exchange IDs"


def test_child_ids_do_not_cross_concrete_parents_with_the_same_masked_route() -> None:
    """A child seen under one order does not redact the same literal under another order."""
    root = "https://example.test/orders"
    first_parent = "100"
    second_parent = "200"
    nested_literal = "report"
    known_children = synthetic_exchange(f"{root}/{first_parent}/invoices", response={"items": [{"id": nested_literal}]})
    proven = synthetic_exchange(f"{root}/{first_parent}/invoices/{nested_literal}", response={"id": nested_literal})
    unrelated = synthetic_exchange(f"{root}/{second_parent}/invoices/{nested_literal}", response={"id": nested_literal})

    capture = _discover_entries(known_children, proven, unrelated)

    definition = json.loads(capture.definition)
    paths = definition["paths"]
    assert "/orders/{id_2}/invoices/{id_4}" in paths, "The proven child should be masked"
    assert "/orders/{id_2}/invoices/report" in paths, "The other parent has no evidence that report is an identifier"


def test_nested_terminal_masks_require_a_successful_rest_detail() -> None:
    """Keep an unproven terminal literal while masking its confirmed REST ancestor."""
    root = "https://example.test/orders"
    collection = synthetic_exchange(root, response={"items": [{"id": "parent"}]})
    invoices = synthetic_exchange(f"{root}/parent/invoices", response={"items": [{"id": "summary"}]})
    details_url = f"{root}/parent/invoices/summary"
    failed_pdf = synthetic_exchange(details_url)
    failed_pdf["response"].update(status=404, content={"mimeType": "application/pdf", "text": ""})
    unmatched_json = synthetic_exchange(details_url, response={"id": "different"})
    graphql_url = f"{root}/parent/invoices/summary"
    graphql = synthetic_exchange(graphql_url, payload={"query": "query View { status }"}, response={"data": {"status": "ok"}})

    capture = _discover_entries(failed_pdf, graphql, unmatched_json, invoices, collection)

    # Neither the failed PDF nor the mismatched JSON proves the terminal segment.
    definition = json.loads(capture.definition)
    paths = definition["paths"]
    rest_path = "/orders/{id_2}/invoices/summary"
    assert rest_path in paths, "A known ancestor must not make an unproven terminal segment private"
    assert "/orders/{id_2}/invoices/{id_4}" not in paths, "Nonqualifying responses cannot prove a terminal ID"
    report = json.loads(capture.files["discovery.json"])
    graphql_routes = (endpoint["path"] for endpoint in report["endpoints"] if endpoint.get("graphql"))
    assert list(graphql_routes) == ["/orders/parent/invoices/summary"], "REST collection matching must stay out of GraphQL routes"


def test_late_collection_masks_script_source_without_changing_fetch_hint() -> None:
    """Script hints use the same final ancestor mask as the saved HAR."""
    root = "https://example.test/orders"
    private_parent = "private-parent"
    script = synthetic_exchange(f"{root}/{private_parent}/app.js")
    source = 'fetch("/api/private-fetch-value")'
    script["response"]["content"] = {"mimeType": "application/javascript", "text": source}
    collection = synthetic_exchange(root, response={"items": [{"id": private_parent}]})

    capture = _discover_entries(script, collection)

    report = json.loads(capture.files["discovery.json"])
    (reference,) = report["unresolvedUrls"]
    expected_url = f"{root}/{{id_2}}/app.js"
    expected_offset = source.index('"')
    assert reference["source"] == expected_url, "The source URL must use the same late ancestor mask as the HAR"
    assert reference["offset"] == expected_offset, "Masking a source URL must preserve the fetch offset"
    assert reference["pattern"] == "/api/{segment}", "Masking a source URL must preserve the masked fetch pattern"
    serialized = json.dumps(capture.files)
    assert private_parent not in serialized, "The proven identifier must stay out of every exported file"


def test_nested_rest_writes_hide_confirmed_ancestors_without_proving_a_terminal() -> None:
    """Apply a proven ancestor mask to writes while keeping their unproven terminal literal."""
    root = "https://example.test/folders"
    parent = "private-parent"
    collection = synthetic_exchange(root, response={"items": [{"id": parent}]})
    items_url = f"{root}/{parent}/items"
    items = synthetic_exchange(items_url, response={"items": [{"id": "summary"}]})
    creation = synthetic_exchange(items_url, response={"id": "new-record"})
    creation["request"]["method"] = "POST"
    creation["response"]["status"] = 201
    write = synthetic_exchange(f"{items_url}/summary", response={"id": "summary"})
    write["request"]["method"] = "POST"

    capture = _discover_entries(creation, write, items, collection)

    serialized = json.dumps(capture.files)
    assert parent not in serialized, "A proven REST ancestor must stay private in write routes too"
    definition = json.loads(capture.definition)
    route = "/folders/{id_2}/items/summary"
    assert route in definition["paths"], "A write response must not establish a terminal record template"


def test_script_hint_uses_terminal_mask_proven_by_a_matching_rest_read() -> None:
    """A standalone script cannot confirm a terminal ID, but a matching detail can."""
    root = "https://example.test/folders"
    record_id = "private-record"
    detail_url = f"{root}/{record_id}"
    script = synthetic_exchange(detail_url)
    script["response"]["content"] = {"mimeType": "application/javascript", "text": 'fetch("/api/data")'}
    detail = synthetic_exchange(detail_url, response={"id": record_id})
    collection = synthetic_exchange(root, response={"items": [{"id": record_id}]})

    capture = _discover_entries(script, detail, collection)

    report = json.loads(capture.files["discovery.json"])
    (reference,) = report["unresolvedUrls"]
    expected_source = f"{root}/{{id_2}}"
    assert reference["source"] == expected_source, "The script hint must reuse the terminal mask proven by the matching read"
    serialized = json.dumps(capture.files)
    assert record_id not in serialized, "The proven record ID must stay out of all exported files"


def test_rest_write_at_confirmed_detail_path_reuses_the_terminal_mask() -> None:
    """An exact successful detail read proves the same concrete path for a REST write."""
    root = "https://example.test/folders"
    record_id = "private-record"
    detail_url = f"{root}/{record_id}"
    collection = synthetic_exchange(root, response={"items": [{"id": record_id}]})
    detail = synthetic_exchange(detail_url, response={"id": record_id})
    write = synthetic_exchange(detail_url, response={"id": record_id})
    write["request"]["method"] = "PATCH"

    capture = _discover_entries(write, detail, collection)

    definition = json.loads(capture.definition)
    operations = definition["paths"]["/folders/{id_2}"]
    assert "patch" in operations, "The exact detail mask must also protect the write path"
    serialized = json.dumps(capture.files)
    assert record_id not in serialized, "The confirmed record ID must stay out of exports for both methods"


def test_nested_collection_url_reuses_proven_ancestor_from_child_detail() -> None:
    """A child list can omit the parent ID while the matching child read proves the ancestor."""
    root = "https://example.test/folders"
    parent = "private-parent"
    child = "private-child"
    collection = synthetic_exchange(root, response={"items": [{"id": parent}]})
    child_list = synthetic_exchange(f"{root}/{parent}", response={"children": [{"id": child}]})
    detail = synthetic_exchange(f"{root}/{parent}/{child}", response={"id": child})

    capture = _discover_entries(child_list, detail, collection)

    definition = json.loads(capture.definition)
    observed_paths = set(definition["paths"])
    expected_paths = {"/folders", "/folders/{id_2}", "/folders/{id_2}/{id_3}"}
    assert observed_paths == expected_paths, f"Expected both the collection and detail routes to use the same mask, got {observed_paths}"
    serialized = json.dumps(capture.files)
    assert parent not in serialized, "An ancestor proven by the child read must also be masked in its list URL"


def test_discovery_report_counts_a_literal_graphql_replay_once_across_route_buckets() -> None:
    """A sanitized copy retains its exchange ID even when it loses its modeled operation."""
    address = "https://example.test/graphql"
    marker = "synthetic-private-filter"
    payload = {"query": f'query Read {{ item(filter: "{marker}") {{ id }} }}'}
    original = synthetic_exchange(address, payload=payload, response={"data": {"item": {"id": 1}}})
    original["startedDateTime"] = "2026-01-01T00:00:00Z"
    distinct = dict(original, startedDateTime="2026-01-01T00:00:01Z")
    captured = _discover_entries(original)
    saved_har = json.loads(captured.files["capture.har"])
    (saved_entry,) = saved_har["log"]["entries"]

    # In either order the same saved identity can appear in two buckets.
    for copies in ((original, saved_entry), (saved_entry, original)):
        combined = _discover_entries(*copies, distinct)
        report = json.loads(combined.files["discovery.json"])
        assert report["observations"] == 2, "The copy should count once and the separately timed read should still count"
        assert report["harEntries"] == 3, "The HAR must retain every occurrence"
        endpoint_count = len(report["endpoints"])
        assert endpoint_count == 2, "The modeled and unmodeled route evidence must remain visible"
        serialized = json.dumps(combined.files)
        assert marker not in serialized, "The GraphQL literal must not appear in exported files"
