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

SECRET = "private-value-never-persist"


def entry(
    url: str | None = None,
    payload: dict[str, Any] | None = None,
    response: dict[str, Any] | None = None,
    *,
    synthetic_secret: str = SECRET,
) -> dict[str, Any]:
    """Build a fake exchange with known values the recorder must remove.

    Args:
        url: Request URL. Omit for a sample item URL with a private query value.
        payload: JSON object sent as POST, or None for a GET with no body.
        response: JSON object to return, or None for the sample item.
        synthetic_secret: Marker to place in private fields and headers.

    Returns:
        One HAR entry with an HTTP request and a successful JSON response.
    """
    if url is None:
        url = "https://example.test/api/items/123?search=" + synthetic_secret
    request = {
        "url": url,
        "method": "GET" if payload is None else "POST",
        "headers": [{"name": "Authorization", "value": synthetic_secret}],
        "cookies": [{"name": "session", "value": synthetic_secret}],
    }
    if payload is not None:
        request["postData"] = {"text": json.dumps(payload)}
    return {
        "request": request,
        "time": 12,
        "response": {
            "status": 200,
            "headers": [{"name": "Set-Cookie", "value": synthetic_secret}],
            "content": {
                "mimeType": "application/json",
                "text": json.dumps(response if response is not None else {"id": synthetic_secret, "price": 23.81, "active": True}),
            },
        },
    }


def test_har_redaction_and_inferred_openapi(*, synthetic_secret: str = SECRET) -> None:
    """Two REST exchanges retain a reusable route and omit their private values.

    Args:
        synthetic_secret: Marker used for both URLs and checked against exported files.
    """
    discovery = Discovery()
    discovery.add(entry(synthetic_secret=synthetic_secret))
    discovery.add(entry("https://example.test/api/items/456?search=" + synthetic_secret, synthetic_secret=synthetic_secret))

    files = discovery.files("har")

    assert synthetic_secret not in json.dumps(files)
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


def test_distinct_graphql_operations_and_comments_not_collapsed(*, synthetic_secret: str = SECRET) -> None:
    """Export keeps both GraphQL names and drops private comments and argument values.

    Args:
        synthetic_secret: Marker to place in a comment and argument value.
    """
    discovery = Discovery()
    for name in ("Items", "People"):
        discovery.add(
            entry(
                "https://graphql.example.test/graphql?operationName=" + name,
                {
                    "operationName": name,
                    "query": f"# {synthetic_secret}\nquery {name}($first: Int) {{ items(first: $first) {{ id }} }}",
                    "variables": {"first": 10, "private": synthetic_secret},
                },
                synthetic_secret=synthetic_secret,
            )
        )

    files = discovery.files("har")

    assert len(discovery.endpoints) == 2
    assert len([name for name in files if name.startswith("operations-")]) == 2
    exported_operations = files["operations.graphql"]

    assert "query Items" in exported_operations
    assert "query People" in exported_operations
    assert not any(name.startswith("openapi-inferred") for name in files)
    assert synthetic_secret not in json.dumps(files)
    assert {item["graphql"]["name"] for item in discovery.endpoints.values()} == {
        "Items",
        "People",
    }


@pytest.mark.parametrize("literal", ['"' + SECRET + '"', "123", "PRIVATE_ENUM", "true"])
def test_graphql_literal_values_are_not_exported(literal: str, *, synthetic_secret: str = SECRET) -> None:
    """GraphQL documents with literal arguments remain absent from the export.

    Args:
        literal: GraphQL string, integer, enum or boolean literal to include in the request.
        synthetic_secret: Private test marker to check for in the export.
    """
    discovery = Discovery()
    discovery.add(
        entry(
            "https://example.test/graphql",
            {
                "operationName": "Items",
                "query": f"query Items {{ items(value: {literal}) {{ id }} }}",
            },
        )
    )

    files = discovery.files("har")

    assert not any(name.startswith("operations-") for name in files)
    assert synthetic_secret not in json.dumps(files)
    assert next(iter(discovery.endpoints.values()))["graphql"]["document"] is None


def test_real_introspection_becomes_full_schema() -> None:
    """A captured introspection result exports a valid schema with its query and item types."""
    schema = build_schema("type Query { items: [Item!]! } type Item { id: ID! }")
    introspection = graphql_sync(schema, get_introspection_query()).formatted
    discovery = Discovery()
    discovery.add(
        entry(
            "https://example.test/graphql",
            {"operationName": "IntrospectionQuery", "query": get_introspection_query()},
            introspection,
        )
    )

    files = discovery.files("har")
    actual = next(text for name, text in files.items() if name.startswith("graphql-schema-downloaded"))

    assert "type Query" in actual
    assert "type Item" in actual
    assert graphql_schema(actual) == actual


def test_actual_openapi_stays_separate_from_inference() -> None:
    """Published OpenAPI response content is retained separately from inferred traffic."""
    spec = {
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
    discovery.add(entry("https://example.test/openapi.json", response=spec))

    files = discovery.files("har")
    actual = json.loads(next(text for name, text in files.items() if name.startswith("openapi-downloaded")))

    assert actual == spec
    assert "openapi-inferred-0001.json" in files


def test_no_external_reference_resolution() -> None:
    """External OpenAPI references and operation-only GraphQL definitions are rejected."""
    spec = {
        "openapi": "3.1.0",
        "info": {"title": "Example", "version": "1"},
        "paths": {},
        "components": {"schemas": {"A": {"$ref": "https://example.test/private"}}},
    }

    with pytest.raises(BrowserError, match="Bundle external"):
        openapi_document(spec)
    with pytest.raises(BrowserError, match="Operations alone"):
        graphql_schema("query Items { items { id } }")


def test_auth_routes_are_omitted_and_bounds_are_reported() -> None:
    """Auth routes and excess captures are omitted with explicit incomplete coverage flags."""
    discovery = Discovery(1)
    discovery.add(entry("https://example.test/oauth/token"))
    discovery.add(entry())
    discovery.add(entry())

    report = json.loads(discovery.files("har")["discovery.json"])

    assert report["omitted"] == 2
    assert report["bounded"] is True
    assert report["completeServiceCoverage"] is False
    assert report["liveVerified"] is False


def test_offline_har_import_and_exclusive_private_output(tmp_path: Path, *, synthetic_secret: str = SECRET) -> None:
    """Offline HAR import preserves its source and writes a new private export.

    Args:
        tmp_path: Directory for the original HAR and the generated report files.
        synthetic_secret: Marker that must be absent from the export.
    """
    source = tmp_path / "source.har"
    document = {"log": {"version": "1.2", "entries": [entry(synthetic_secret=synthetic_secret)]}}
    source.write_text(json.dumps(document))
    original = source.read_bytes()
    output = tmp_path / "result"

    exit_code = main(["discover", "--har", str(source), "--output", str(output)])

    assert exit_code == 0
    assert source.read_bytes() == original
    output_files = list(output.iterdir())
    exported_text = "".join(item.read_text() for item in output_files)

    assert synthetic_secret not in exported_text
    if os.name != "nt":
        output_permissions = output.stat().st_mode & 0o777
        assert output_permissions == 0o700
        for item in output_files:
            file_permissions = item.stat().st_mode & 0o777
            assert file_permissions == 0o600, item.name
    with pytest.raises(BrowserError, match="already exists"):
        publish(output, {"capture.har": "replace"})


def test_base64_json_response_and_malformed_har(tmp_path: Path, *, synthetic_secret: str = SECRET) -> None:
    """Base64 responses are redacted and malformed HAR errors omit the source text.

    Args:
        tmp_path: Directory for the malformed HAR file.
        synthetic_secret: Private response and source text to protect.
    """
    captured = entry(synthetic_secret=synthetic_secret)
    content = captured["response"]["content"]
    content["text"] = base64.b64encode(content["text"].encode()).decode()
    content["encoding"] = "base64"
    discovery = Discovery()
    discovery.add(captured)

    assert synthetic_secret not in json.dumps(discovery.files("har"))

    source = tmp_path / "invalid.har"
    source.write_text(synthetic_secret)

    with pytest.raises(BrowserError) as error:
        import_har(source)
    assert synthetic_secret not in str(error.value)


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
    source.write_text(json.dumps({"log": {"entries": [entry()]}}))
    output = tmp_path / "out"

    exit_code = main(["discover", "--har", str(source), "--output", str(output)])

    assert exit_code == 0


def test_unknown_graphql_is_not_folded_into_rest() -> None:
    """Unmodeled GraphQL stays marked as GraphQL without inferred REST output."""
    discovery = Discovery()
    discovery.add(entry("https://example.test/graphql", {"query": "{ items { id } }"}))

    assert not any(name.startswith("openapi-inferred") for name in discovery.files("har"))

    assert next(iter(discovery.endpoints.values()))["graphqlUnmodeled"] is True


def test_graphql_definition_conflicts_are_explicit() -> None:
    """Different definitions sharing a GraphQL name suppress export and report the conflict."""
    discovery = Discovery()
    for field in ("id", "name"):
        discovery.add(
            entry(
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


def test_actual_sdl_response_and_non_json_request_coverage() -> None:
    """SDL responses export schemas while unsupported request bodies stay redacted and flagged."""
    discovery = Discovery()
    captured = entry("https://example.test/schema.graphql")
    captured["response"]["content"] = {
        "mimeType": "application/graphql",
        "text": "type Query { hello: String! }",
    }
    discovery.add(captured)

    files = discovery.files("har")

    assert any(name.startswith("graphql-schema-downloaded") for name in files)

    captured = entry("https://example.test/custom")
    captured["request"].update(method="POST", postData={"text": "private-unmodeled-form"})
    discovery.add(captured)

    files = discovery.files("har")

    assert "private-unmodeled-form" not in json.dumps(files)
    assert any(item.get("requestBodyUnmodeled") for item in discovery.endpoints.values())
