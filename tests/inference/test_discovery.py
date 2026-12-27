"""Check redaction and inferred API definitions for synthetic HAR entries."""

import base64
import json
import os
from http import HTTPStatus
from pathlib import Path
from stat import S_IRUSR, S_IRWXG, S_IRWXO, S_IRWXU, S_IWUSR, S_IXUSR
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


def synthetic_har_entry(
    url: str | None = None,
    payload: dict[str, Any] | None = None,
    response: dict[str, Any] | None = None,
    *,
    private_marker: str = "private-har-value",
) -> dict[str, Any]:
    """Build a synthetic HAR entry with the caller's private marker.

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
            "status": HTTPStatus.OK,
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
        private_value: Test value that must be removed from both HAR entries.
    """
    discovery = Discovery()
    second_item_url = f"https://example.test/api/items/456?search={private_value}"
    discovery.add(synthetic_har_entry(private_marker=private_value))
    discovery.add(synthetic_har_entry(second_item_url, private_marker=private_value))

    files = discovery.files("har")

    exported_text = json.dumps(files)
    assert private_value not in exported_text, "Discovery output must omit the private marker."
    assert "Authorization" not in exported_text, "Discovery output must omit authorization headers."
    assert len(discovery.endpoints) == 1, "Both item URLs must map to one endpoint."
    spec = json.loads(files["openapi-inferred-0001.json"])
    openapi_document(spec)
    operation = spec["paths"]["/api/items/{id_3}"]["get"]

    assert operation["x-discovery-inferred"] is True, "The operation must identify its observed definition as inferred."
    item_path_parameter = operation["parameters"][0]
    assert item_path_parameter["required"] is True, "The item path argument must be marked required."
    schema = operation["responses"]["200"]["content"]["application/json"]["schema"]

    assert schema["properties"]["price"] == {"type": "number"}, "The inferred price field must be numeric."
    assert "required" not in schema, "A sample response must leave field requirements unspecified."
    har = json.loads(files["capture.har"])

    assert len(har["log"]["entries"]) == 2, "The HAR must retain both sanitized item reads."
    first_request = har["log"]["entries"][0]["request"]

    assert first_request["headers"] == [], "The saved request must omit authorization headers."
    assert "{" not in first_request["url"], "The HAR URL must remain concrete so it can be imported."

    reimported = Discovery()
    for captured in har["log"]["entries"]:
        reimported.add(captured)

    reimported_paths = [endpoint["path"] for endpoint in reimported.endpoints.values()]
    assert reimported_paths == ["/api/items/{id_3}"], "Reimporting the HAR must recover the inferred item path."


def test_exports_both_graphql_operations_without_private_comments_or_values(private_value: str) -> None:
    """Require two named operations with no private comments or captured variables.

    Args:
        private_value: Test value in a query comment and an argument value.
    """
    discovery = Discovery()
    for name in ("Items", "People"):
        discovery.add(
            synthetic_har_entry(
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

    assert len(discovery.endpoints) == 2, "Discovery must distinguish both observed GraphQL operations."
    individual_operation_files = [name for name in files if name.startswith("operations-")]
    assert len(individual_operation_files) == 2, "The export must contain one document per observed operation."
    exported_operations = files["operations.graphql"]

    assert "query Items" in exported_operations, "The export must include the Items query."
    assert "query People" in exported_operations, "The export must include the People query."
    inferred_openapi_files = (name for name in files if name.startswith("openapi-inferred"))
    has_inferred_openapi = next(inferred_openapi_files, None) is not None
    assert not has_inferred_openapi, "GraphQL requests must produce no inferred OpenAPI file."
    assert private_value not in json.dumps(files), "The export must omit private comments and values."
    observed_operation_names = {item["graphql"]["name"] for item in discovery.endpoints.values()}
    assert observed_operation_names == {"Items", "People"}, "The endpoint records must retain both observed operation names."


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
        synthetic_har_entry(
            "https://example.test/graphql",
            {
                "operationName": "Items",
                "query": f"query Items {{ items(value: {literal}) {{ id }} }}",
            },
        )
    )

    files = discovery.files("har")

    exported_operation_documents = [name for name in files if name.endswith(".graphql")]
    assert exported_operation_documents == [], "An operation with private literals must not be written to disk."
    observed_endpoints = discovery.endpoints.values()
    assert len(observed_endpoints) == 1, "The captured GraphQL request must identify one endpoint."
    [observed_endpoint] = observed_endpoints
    assert observed_endpoint["graphql"]["document"] is None, "The endpoint record must omit the unsafe GraphQL document."
    if private_marker is not None:
        assert private_marker not in json.dumps(files), "Discovery output must omit the synthetic private literal."


def test_exports_a_schema_from_a_successful_introspection_response() -> None:
    """Require the exported schema to contain the query and item types."""
    schema = build_schema("type Query { items: [Item!]! } type Item { id: ID! }")
    introspection = graphql_sync(schema, get_introspection_query()).formatted
    discovery = Discovery()
    discovery.add(
        synthetic_har_entry(
            "https://example.test/graphql",
            {"operationName": "IntrospectionQuery", "query": get_introspection_query()},
            introspection,
        )
    )

    files = discovery.files("har")
    exported_schema = next(text for name, text in files.items() if name.startswith("graphql-schema-downloaded"))

    assert "type Query" in exported_schema, "The converted schema must contain the Query type."
    assert "type Item" in exported_schema, "The converted schema must contain the Item type."
    assert graphql_schema(exported_schema) == exported_schema, "The exported schema must parse and print without changing."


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
    discovery.add(synthetic_har_entry("https://example.test/openapi.json", response=published_spec))

    files = discovery.files("har")
    downloaded_openapi = next(text for name, text in files.items() if name.startswith("openapi-downloaded"))

    assert json.loads(downloaded_openapi) == published_spec, "The downloaded definition must match the published OpenAPI."
    assert "openapi-inferred-0001.json" in files, "The export must also include the definition inferred from traffic."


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
    auth_entry = synthetic_har_entry("https://example.test/oauth/token")
    item_entry = synthetic_har_entry("https://example.test/items")
    extra_entry = synthetic_har_entry("https://example.test/extra")

    discovery.add(auth_entry)
    discovery.add(item_entry)
    discovery.add(extra_entry)
    files = discovery.files("har")

    saved_har = json.loads(files["capture.har"])
    saved_entries = saved_har["log"]["entries"]
    assert len(saved_entries) == 1, "The capture limit must retain exactly one HAR entry."
    [saved_entry] = saved_entries
    report = json.loads(files["discovery.json"])
    assert saved_entry["request"]["url"] == "https://example.test/items", "Only the eligible item URL may survive the capture limit."
    assert report["omitted"] == 2, "The report must count the authentication request and excess read as omissions."
    assert report["bounded"] is True, "The report must say the capture reached a limit."
    assert report["completeServiceCoverage"] is False, "The bounded capture must leave service coverage unconfirmed."
    assert report["liveVerified"] is False, "Offline discovery must leave live verification unconfirmed."


def test_offline_har_import_preserves_source_and_writes_private_files(tmp_path: Path, private_value: str) -> None:
    """Require an unchanged source and a private export that cannot be overwritten.

    Args:
        tmp_path: Directory for the original HAR and the generated report files.
        private_value: Captured value that must be absent from the export.
    """
    source = tmp_path / "source.har"
    document = {"log": {"version": "1.2", "entries": [synthetic_har_entry(private_marker=private_value)]}}
    source.write_text(json.dumps(document))
    original = source.read_bytes()
    output = tmp_path / "result"

    exit_code = main(["discover", "--har", str(source), "--output", str(output)])

    assert exit_code == 0, "The CLI must accept the saved HAR."
    assert source.read_bytes() == original, "Offline discovery must preserve the source file bytes."
    output_files = list(output.iterdir())
    exported_text = "".join(item.read_text() for item in output_files)

    assert private_value not in exported_text, "The saved files must omit the private marker."
    if os.name != "nt":
        owner_read_write = S_IRUSR | S_IWUSR
        owner_directory_access = owner_read_write | S_IXUSR
        access_permissions_mask = S_IRWXU | S_IRWXG | S_IRWXO
        output_permissions = output.stat().st_mode & access_permissions_mask
        assert output_permissions == owner_directory_access, "Only the owner may access the output directory."
        for item in output_files:
            file_permissions = item.stat().st_mode & access_permissions_mask
            assert file_permissions == owner_read_write, f"Only the owner may read or write {item.name}."
    with pytest.raises(BrowserError, match="already exists"):
        publish(output, {"capture.har": "replace"})


def test_decodes_base64_json_and_exports_only_redacted_values(private_value: str) -> None:
    """Expect the decoded response to keep its fields with redacted values.

    Args:
        private_value: Input value encoded in the original HTTP response body.
    """
    captured = synthetic_har_entry(private_marker=private_value)
    original_response_body = captured["response"]["content"]
    original_response_body["text"] = base64.b64encode(original_response_body["text"].encode()).decode()
    original_response_body["encoding"] = "base64"
    expected_redacted_body = {"id": "[REDACTED]", "price": 0.0, "active": False}
    discovery = Discovery()

    discovery.add(captured)
    saved_files = discovery.files("har")
    saved_har = json.loads(saved_files["capture.har"])

    saved_entries = saved_har["log"]["entries"]
    assert len(saved_entries) == 1, "The archive must retain the one request with a base64 response."
    [saved_entry] = saved_entries
    saved_response_body = saved_entry["response"]["content"]
    observed_redacted_body = json.loads(saved_response_body["text"])
    assert observed_redacted_body == expected_redacted_body, "The decoded response body must retain fields with sanitized values."
    assert "encoding" not in saved_response_body, "The saved response must omit the original base64 encoding flag."
    assert private_value not in json.dumps(saved_files), "The saved files must omit the decoded private value."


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
    source.write_text(json.dumps({"log": {"entries": [synthetic_har_entry()]}}))
    output = tmp_path / "out"

    exit_code = main(["discover", "--har", str(source), "--output", str(output)])

    assert exit_code == 0, "The offline import must succeed without opening a browser."


def test_unknown_graphql_is_not_folded_into_rest() -> None:
    """Unmodeled GraphQL stays marked as GraphQL without inferred REST output."""
    discovery = Discovery()
    discovery.add(synthetic_har_entry("https://example.test/graphql", {"query": "{ items { id } }"}))

    exported_files = discovery.files("har")
    has_inferred_openapi = any(name.startswith("openapi-inferred") for name in exported_files)
    assert not has_inferred_openapi, "Even an unmodeled GraphQL request must produce no inferred OpenAPI."

    observed_endpoints = discovery.endpoints.values()
    assert len(observed_endpoints) == 1, "The captured GraphQL request must identify one endpoint."
    [observed_endpoint] = observed_endpoints
    assert observed_endpoint["graphqlUnmodeled"] is True, "The endpoint must record that GraphQL could not be modeled."


def test_graphql_definition_conflicts_are_explicit() -> None:
    """Different definitions sharing a GraphQL name suppress export and report the conflict."""
    discovery = Discovery()
    for field in ("id", "name"):
        discovery.add(
            synthetic_har_entry(
                "https://example.test/graphql",
                {
                    "operationName": "Items",
                    "query": f"query Items {{ items {{ {field} }} }}",
                },
            )
        )

    files = discovery.files("har")

    assert "operations.graphql" not in files, "Conflicting operation documents must produce no combined GraphQL file."
    discovery_report = json.loads(files["discovery.json"])
    assert discovery_report["graphqlDefinitionConflicts"] == ["Items"], "The report must identify the Items definition conflict."


def test_exports_graphql_schema_text_from_a_schema_response() -> None:
    """Require a schema served as GraphQL text to appear in the export."""
    discovery = Discovery()
    captured = synthetic_har_entry("https://example.test/schema.graphql")
    captured["response"]["content"] = {
        "mimeType": "application/graphql",
        "text": "type Query { hello: String! }",
    }
    discovery.add(captured)

    files = discovery.files("har")

    has_exported_schema = any(name.startswith("graphql-schema-downloaded") for name in files)
    assert has_exported_schema, "The export must retain a schema returned as GraphQL text."


def test_flags_an_unsupported_request_body_and_omits_its_value() -> None:
    """Require an unmodeled body flag without the form text in saved files."""
    discovery = Discovery()
    form_text = "private-unmodeled-form"
    captured = synthetic_har_entry("https://example.test/custom")
    captured["request"].update(method="POST", postData={"text": form_text})

    discovery.add(captured)

    files = discovery.files("har")

    assert form_text not in json.dumps(files), "The export must omit the raw unsupported form body."
    has_unmodeled_body = any(item.get("requestBodyUnmodeled") for item in discovery.endpoints.values())
    assert has_unmodeled_body, "The endpoint must report that its request body was not modeled."
