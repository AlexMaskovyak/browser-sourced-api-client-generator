"""Check redaction and inferred API definitions for synthetic network exchanges."""

import base64
import json
import os
from pathlib import Path
from typing import Any

import pytest
from graphql import build_schema, get_introspection_query, graphql_sync

from website_client.browser import BrowserError
from website_client.cli import main
from website_client.definitions import graphql_schema, openapi_document
from website_client.discovery import Discovery, import_har, publish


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
    total_read = synthetic_exchange(response={"total": 1})
    total_read.update(startedDateTime="2026-02-01T00:00:00Z", _requestId="one")
    currency_read = synthetic_exchange(response={"currency": "USD"})
    currency_read.update(startedDateTime=total_read["startedDateTime"], _requestId="two")

    _, original = _discover_entries(total_read, total_read, currency_read)
    _, reordered = _discover_entries(currency_read, total_read, total_read)

    for files in (original, reordered):
        report = json.loads(files["discovery.json"])
        (endpoint,) = report["endpoints"]
        assert report["observations"] == 2, f"Expected two distinct reads in the report, got {report['observations']}"
        assert endpoint["observations"] == 2, f"Expected two reads for the route, got {endpoint['observations']}"

    definition = original["openapi-inferred-0001.json"]
    assert definition == reordered["openapi-inferred-0001.json"], "Reordering samples must preserve the inferred schema"
    assert '"total"' in definition, "The first sample's total field must survive"
    assert '"currency"' in definition, "The second sample's currency field must survive"


def _discover_entries(*entries: dict[str, Any]) -> tuple[Discovery, dict[str, str]]:
    """Return finalized observations and exported file contents keyed by filename.

    Args:
        entries: Synthetic HAR entries to process in the supplied order.
    """
    discovery = Discovery()
    for entry in entries:
        discovery.add(entry)
    files = discovery.files("har")
    return discovery, files


def test_script_urls_remain_unresolved_without_copying_values(private_value: str) -> None:
    """A dynamic fetch retains a script reference and pattern without becoming an API route.

    Args:
        private_value: Synthetic value placed in the script and source query.
    """
    script_url = "https://example.test/app.js"
    entry = synthetic_exchange(f"{script_url}?key={private_value}")
    script = f'fetch("/api/{private_value}?token={private_value}"); fetch(dynamicUrl)'
    entry["response"]["content"] = {"mimeType": "application/javascript", "text": script}

    _, files = _discover_entries(entry)

    report = json.loads(files["discovery.json"])
    references = report["unresolvedUrls"]
    patterns = [reference["pattern"] for reference in references]
    sources = {reference["source"] for reference in references}
    serialized_files = json.dumps(files)
    assert private_value not in serialized_files, "Source text and query values must stay private"
    assert patterns == ["/api/{segment}", "{expression}"], f"Expected a masked path and an unresolved expression, got {patterns}"
    assert sources == {script_url}, f"Expected only the query-free script location, got {sources}"
    assert len(report["endpoints"]) == 1, "Only the observed script request can count as traffic"


def test_late_collection_and_sanitized_reimport_preserve_exchange_identity() -> None:
    """Collection order and HAR sanitization preserve distinct reads with equal timestamps."""
    collection = synthetic_exchange("https://example.test/orders", response={"items": [{"id": "abc"}]})
    detail = synthetic_exchange("https://example.test/orders/abc", response={"id": "abc"})
    detail.update(startedDateTime="2026-02-01T00:00:00Z", _requestId="first")
    other_detail = dict(detail, _requestId="second")

    early, early_files = _discover_entries(collection, detail, other_detail)
    late, late_files = _discover_entries(detail, other_detail, collection)

    for discovery, files in ((early, early_files), (late, late_files)):
        saved_har = json.loads(files["capture.har"])
        entries = saved_har["log"]["entries"]
        replay, _ = _discover_entries(*entries)
        saved_ids = {entry["_exchangeId"] for entry in entries}
        assert replay.exchange_ids == discovery.exchange_ids, "Reimport must retain the original exchange identities"
        assert len(saved_ids) == 3, f"Expected three distinct exchanges despite identical detail timestamps, got {len(saved_ids)}"

    definition = "openapi-inferred-0001.json"
    assert early_files[definition] == late_files[definition], "A late collection must yield the same route template"
    assert early.exchange_ids == late.exchange_ids, "A late collection must preserve exchange IDs by route"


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

    early, early_files = _discover_entries(collection, first, failure, second)
    late, late_files = _discover_entries(first, failure, second, collection)

    for files in (early_files, late_files):
        serialized_files = json.dumps(files)
        assert "/orders/abc" not in serialized_files, "The failed read must also hide the identified record"
        assert "/orders/def" not in serialized_files, "The second detail read must hide its identifier"

    definition = "openapi-inferred-0001.json"
    assert early_files[definition] == late_files[definition], "Collection order must preserve the inferred definition"
    assert early.exchange_ids == late.exchange_ids, "Collection order must preserve exchange IDs by route"
    detail_path = "/orders/{id_2}"
    detail_route = (origin, detail_path, "GET", "")
    detail_ids = early.exchange_ids.get(detail_route, set())
    assert len(detail_ids) == 2, f"Expected one success and one failure after deduplication, got {len(detail_ids)} IDs"
    specification = json.loads(early_files[definition])
    detail_operation = specification["paths"][detail_path]["get"]
    statuses = set(detail_operation["responses"])
    assert statuses == {"200", "404"}, f"Expected both status codes on the shared detail route, got {statuses}"
