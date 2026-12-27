"""Check OpenAPI privacy rules where a keyword's meaning depends on its surrounding object."""

import importlib
import json
import re
import subprocess
import sys
from collections.abc import Callable
from functools import partial
from pathlib import Path

import pytest

from tests.support.package_privacy import assert_excludes_samples, assert_project_excludes_samples, record_definition
from website_client import package_privacy
from website_client.browser import BrowserError
from website_client.discovery_manifest.wire_format import JSONValue
from website_client.generation import generate_openapi_client
from website_client.package_privacy import package_openapi


def test_openapi_definitions_import_without_loading_the_manifest() -> None:
    """Import the OpenAPI reader in a fresh process without initializing discovery."""
    # A fresh interpreter exposes import-order dependencies that pytest can otherwise mask.
    probe = "import sys; from website_client.definitions import openapi_document; " "print('website_client.discovery_manifest' in sys.modules)"

    result = subprocess.run([sys.executable, "-c", probe], text=True, capture_output=True, check=False)

    assert result.returncode == 0, "A fresh interpreter must be able to import the OpenAPI definitions module."
    assert result.stdout == "False\n", "OpenAPI definition validation must not import the discovery manifest at runtime."


@pytest.mark.parametrize("composition", ["allOf", "anyOf", "reference"])
def test_inherited_password_format_blocks_an_outer_default(tmp_path: Path, composition: str) -> None:
    """Reject a credential default even when another schema supplies the password format.

    Args:
        tmp_path: Temporary parent for the requested project.
        composition: Use allOf, anyOf or a local reference to supply the format.
    """
    # Keep the parameter name neutral so only the inherited format identifies the credential.
    definition = record_definition()
    definition["openapi"] = "3.1.0"
    parameter = definition["paths"]["/record"]["get"]["parameters"][0]
    parameter["name"] = "credentialValue"
    password = {"type": "string", "format": "password"}
    sample = "opaque-t9Z"
    if composition == "reference":
        definition["components"] = {"schemas": {"InputValue": password}}
        parameter["schema"] = {"$ref": "#/components/schemas/InputValue", "default": sample}
    else:
        parameter["schema"] = {composition: [password], "default": sample}

    assert_private_input_rejected(tmp_path, json.dumps(definition), sample)


def assert_private_input_rejected(directory: Path, source: str, sample: str, encoded_sample: str | None = None, *, reason_fragment: str = "private") -> None:
    """Require a privacy rejection with no published project or sample in the exception.

    Args:
        directory: Temporary parent without a client subdirectory.
        source: Valid OpenAPI JSON containing private request data.
        sample: Synthetic value that must stay out of the diagnostic.
        encoded_sample: Alternate URL spelling to exclude, absent by default.
        reason_fragment: Lowercase diagnostic text identifying the expected refusal, defaulting to "private".
    """
    # Exercise the same publication boundary for all executable inputs.
    output = directory / "client"
    with pytest.raises(BrowserError) as rejection:
        generate_openapi_client(output, "record-client", source)

    # A backend error alone does not prove that the privacy check ran.
    reason = str(rejection.value)
    samples = (sample.encode(), encoded_sample.encode()) if encoded_sample else (sample.encode(),)
    assert_excludes_samples(reason.encode(), samples, "OpenAPI rejection")
    privacy_error = reason_fragment in reason.lower()
    assert privacy_error, "Expected rejection for private data before the upstream generator ran."
    assert not output.exists(), "A rejected OpenAPI input must leave the output directory absent."


@pytest.mark.parametrize("hyphenated", [False, True], ids=["hex", "uuid"])
@pytest.mark.parametrize("encoded", [False, True], ids=["literal", "percent-encoded"])
def test_private_literal_route_stops_generation(tmp_path: Path, encoded: bool, hyphenated: bool) -> None:
    """Reject a route containing a private account identifier instead of publishing or rewriting it.

    Args:
        tmp_path: Temporary parent for the requested project.
        encoded: True to escape every byte of the identifier in the URL.
        hyphenated: True for a standard UUID, False for the same identifier as plain hexadecimal.
    """
    # Embed the identifier in the path key, outside descriptions and parameter definitions.
    definition = record_definition()
    identifier = "c13dce65-efde-49fc-87c2-f9b00294fe0e"
    account = identifier if hyphenated else identifier.replace("-", "")
    escaped_bytes = (f"%{byte:02X}" for byte in account.encode())
    segment = "".join(escaped_bytes) if encoded else account
    paths = definition["paths"]
    paths[f"/records/{segment}"] = paths.pop("/record")

    assert_private_input_rejected(tmp_path, json.dumps(definition), account, segment)


@pytest.mark.parametrize(
    ("assignment", "literal", "sample"),
    [
        pytest.param("token=", "synthetic", "synthetic", id="token"),
        pytest.param("password%3D", "synthetic", "synthetic", id="encoded-password"),
        pytest.param("accountId=", "synthetic", "synthetic", id="account-id"),
        pytest.param("session_token=", "synthetic", "synthetic", id="session-token"),
        pytest.param("access_token%3D", "synthetic", "synthetic", id="encoded-access-token"),
        pytest.param("api-key=", "synthetic", "synthetic", id="api-key"),
        pytest.param("token=", "%7Btoken%7D", "{token}", id="encoded-braces"),
        pytest.param("token=", "%2Fsynthetic", "synthetic", id="encoded-slash"),
        pytest.param("token=", "%26synthetic", "synthetic", id="encoded-ampersand"),
        pytest.param("token=", "%3Bsynthetic", "synthetic", id="encoded-semicolon"),
        pytest.param("%74oken%3D", "synthetic", "synthetic", id="encoded-name-and-equals"),
        pytest.param("token%20=", "synthetic", "synthetic", id="encoded-space-before-equals"),
        pytest.param("filter=public%3Btoken=", "synthetic", "synthetic", id="encoded-semicolon-before-token"),
    ],
)
def test_private_assignment_in_route_stops_generation(tmp_path: Path, assignment: str, literal: str, sample: str) -> None:
    """Reject private assignments even when encoded values resemble placeholders or separators.

    Args:
        tmp_path: Temporary parent for the requested project.
        assignment: Private field name and equals sign, optionally percent-encoded.
        literal: Exact value stored in the route without a declared runtime parameter.
        sample: Recognizable part of the decoded value forbidden in the diagnostic.
    """
    # Encoded braces and separators are literal data in the original path segment.
    definition = record_definition()
    paths = definition["paths"]
    paths[f"/records/{assignment}{literal}"] = paths.pop("/record")

    assert_private_input_rejected(tmp_path, json.dumps(definition), sample, literal)


@pytest.mark.parametrize("separator", ["%3B", "%253B"], ids=["encoded-separator", "double-encoded-separator"])
@pytest.mark.parametrize("literal", ["%7Btoken%7D", "%257Btoken%257D"], ids=["encoded-braces", "double-encoded-braces"])
def test_declared_token_cannot_mask_an_encoded_literal_elsewhere(tmp_path: Path, separator: str, literal: str) -> None:
    """Reject a stored token even when its decoded text matches a real parameter in another segment.

    Args:
        tmp_path: Temporary parent for the requested project.
        separator: Semicolon encoded once or twice between the public filter and private assignment.
        literal: Token name with braces encoded once or twice in the stored value.
    """
    # Only the first segment with raw braces receives a value at runtime.
    route = "/records/{token}/filter=public" + separator + "token=" + literal
    source = record_with_token_parameter(route)

    assert_private_input_rejected(tmp_path, source, "{token}", literal)


def record_with_token_parameter(route: str) -> str:
    """Return OpenAPI JSON for a record route requiring a string token at runtime.

    Args:
        route: Absolute path template containing a raw {token} placeholder.
    """
    # A real parameter declaration distinguishes the template from any encoded literals.
    definition = record_definition()
    paths = definition["paths"]
    paths[route] = paths.pop("/record")
    argument = {"name": "token", "in": "path", "required": True, "schema": {"type": "string"}}
    paths[route]["get"]["parameters"].append(argument)
    return json.dumps(definition)


def test_repeated_raw_token_template_survives_preparation() -> None:
    """Keep two genuine occurrences of the same declared token in the public definition."""
    # The upstream SDK cannot generate the repeated parameter, so inspect the prepared route directly.
    route = "/records/{token}/filter=public%3Btoken={token}"
    source = record_with_token_parameter(route)

    prepared = package_openapi(source)

    # Both template positions must remain available for runtime substitution.
    assert route in prepared["paths"], "Preparation removed or changed the repeated token placeholder."


@pytest.mark.parametrize(
    "route",
    ["/records/filter=public%3Btoken={token}", "/records/{token}/filter=%7Bpublic%7D"],
    ids=["runtime-assignment", "encoded-public-value"],
)
def test_public_filter_keeps_the_original_token_template(tmp_path: Path, route: str) -> None:
    """Keep a real token placeholder and the original encoding of a public filter.

    Args:
        tmp_path: Temporary parent for the generated project.
        route: Template with a caller-supplied token and a public filter.
    """
    # Neither a literal public filter nor a genuine placeholder supplies a stored credential.
    source = record_with_token_parameter(route)

    published = published_definition(tmp_path, source)

    # Check the exact spelling because decoding the key would change the request.
    assert route in published["paths"], "Generation rewrote or removed the public filter route."


def test_token_placeholder_uses_a_required_string_path_argument(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the token placeholder and let the SDK encode its caller-supplied value in the route.

    Args:
        tmp_path: Temporary parent for the generated client.
        monkeypatch: Temporarily add the generated project to Python's import path.
    """
    # The route supplies a field name but leaves the value to the caller.
    source = record_with_token_parameter("/records/token={token}")
    output = tmp_path / "client"
    website = "https://example.test"

    # Build the saved-session interface and prepare a request without sending it.
    generate_openapi_client(output, "placeholder-client", source, website=website, api_base_url=website)
    monkeypatch.syspath_prepend(str(output))
    endpoint = importlib.import_module("placeholder_client.api.default.get_record")
    request = endpoint._get_kwargs(token="sample/value", a_first=1)

    # Check both the published argument contract and the actual SDK request path.
    inventory = json.loads((output / "placeholder_client/_public.json").read_text())
    parameters = inventory["operations"]["get_record"]["parameters"]
    path_parameters = [item for item in parameters if item["location"] == "path"]
    assert len(path_parameters) == 1, "Expected the token as the only path argument."
    token = path_parameters[0]
    assert token["wire"] == "token", "The path argument lost its wire name."
    assert token["python"] == "token", "The public method lost its token argument."
    assert token["type"] == "string", "The token must remain a string."
    assert token["required"], "The token path argument must stay required."
    assert request["url"] == "/records/token=sample%2Fvalue", "The SDK must encode the token as a single path value."


def test_double_slash_route_rejects_a_stored_password(tmp_path: Path) -> None:
    """Reject a password after two leading slashes in an OpenAPI path key.

    Args:
        tmp_path: Temporary parent for the requested project.
    """
    # Both slashes belong to the path, so the next segment cannot be a host and port.
    sample = "synthetic"
    definition = record_definition()
    paths = definition["paths"]
    paths[f"//password:{sample}"] = paths.pop("/record")

    assert_private_input_rejected(tmp_path, json.dumps(definition), sample)


@pytest.mark.parametrize(
    "path",
    ["/records/%63urrent", "/record:search", "//record:search", "/tokens", "/query/filter=active"],
    ids=["encoded-segment", "public-action", "double-slash-action", "token-collection", "public-filter"],
)
def test_public_route_preserves_a_safe_composed_default(tmp_path: Path, path: str) -> None:
    """Keep an ordinary route and filter default when allOf supplies a public string type.

    Args:
        tmp_path: Temporary parent for the generated project.
        path: Public route with an encoded letter, action, collection name or ordinary filter.
    """
    # Match the private cases except for the safe path segment and schema format.
    definition = record_definition()
    definition["openapi"] = "3.1.0"
    paths = definition["paths"]
    paths[path] = paths.pop("/record")
    parameter = paths[path]["get"]["parameters"][0]
    parameter["schema"] = {"allOf": [{"type": "string"}], "default": "active"}

    published = published_definition(tmp_path, json.dumps(definition))

    # Both the endpoint and its default affect how a client sends requests.
    published_paths = published["paths"]
    assert path in published_paths, "Generation changed the safe route."
    parameters = published_paths[path]["get"]["parameters"]
    assert parameters[0] == parameter, "Generation changed the public filter default or schema."


def published_definition(directory: Path, source: str) -> dict[str, JSONValue]:
    """Generate a record client and return the OpenAPI document published alongside its SDK.

    Args:
        directory: Temporary parent without a client subdirectory.
        source: OpenAPI JSON expected to generate successfully. Generation errors propagate.
    """
    # Inspect the file shipped to the user after the upstream SDK has accepted the input.
    output = directory / "client"
    generate_openapi_client(output, "record-client", source)
    return json.loads((output / "openapi.json").read_text())


@pytest.mark.parametrize("keyword", ["unevaluatedItems", "unevaluatedProperties"])
def test_private_container_blocks_nested_schema_defaults(tmp_path: Path, keyword: str) -> None:
    """Reject a token default in the schema for remaining array entries or object properties.

    Args:
        tmp_path: Temporary parent for the requested project.
        keyword: OpenAPI 3.1 unevaluatedItems or unevaluatedProperties.
    """
    # Supply items for the SDK while testing a separate schema for unevaluated entries.
    sample = "opaque-t9Z"
    container = "array" if keyword == "unevaluatedItems" else "object"
    schema = {"type": container, keyword: {"type": "string", "default": sample}}
    if container == "array":
        schema["items"] = {"type": "string"}
    source = response_property_source("session_token", schema)

    assert_private_input_rejected(tmp_path, source, sample)


def response_property_source(field: str, schema: dict[str, JSONValue]) -> str:
    """Return OpenAPI 3.1 JSON with an additional record property.

    Args:
        field: Wire name of the added response field.
        schema: Definition of that field, including the constraints under test.
    """
    # Keep all response cases on the same published operation.
    definition = record_definition()
    definition["openapi"] = "3.1.0"
    response = definition["paths"]["/record"]["get"]["responses"]["200"]
    record = response["content"]["application/json"]["schema"]
    record["properties"][field] = schema
    return json.dumps(definition)


@pytest.mark.parametrize("keyword", ["propertyNames", "dependentSchemas"])
def test_private_object_rejects_constraints_on_keys_and_dependencies(keyword: str) -> None:
    """Reject a private object constraint even when applied to keys or triggered by a property.

    Args:
        keyword: OpenAPI 3.1 propertyNames or dependentSchemas.
    """
    # These JSON Schema rules apply during preparation even when the SDK ignores them.
    constraint = {"default": "opaque-t9Z"}
    nested = {"enabled": constraint} if keyword == "dependentSchemas" else constraint
    source = response_property_source("session_token", {"type": "object", keyword: nested})

    # A validation error does not establish that the private name reached the nested schema.
    with pytest.raises(BrowserError, match="private defaults"):
        package_openapi(source)


def test_response_extensions_are_removed_without_deleting_named_components(tmp_path: Path) -> None:
    """Remove operation response samples but preserve an identically named response component.

    Args:
        tmp_path: Temporary parent for the generated project.
    """
    # The same key denotes an extension in one map and a component name in another.
    definition = record_definition()
    responses = definition["paths"]["/record"]["get"]["responses"]
    sample = "entry-54Xf"
    responses["x-samples"] = {"subject": sample}
    component = {"description": "No matching record."}
    definition["components"] = {"responses": {"x-samples": component}}

    published = published_definition(tmp_path, json.dumps(definition))

    # Check the entire project before examining the two maps.
    assert_project_excludes_samples(tmp_path / "client", (sample.encode(),))
    operation_responses = published["paths"]["/record"]["get"]["responses"]
    assert "x-samples" not in operation_responses, "The operation retained a private response extension."
    components = published["components"]["responses"]
    assert components.get("x-samples") == component, "Generation dropped the public response component."


def test_oauth_scope_descriptions_hide_credentials_and_keep_scope_names(tmp_path: Path) -> None:
    """Sanitize OAuth documentation without changing required scopes or safe descriptions.

    Args:
        tmp_path: Temporary parent for the generated project.
    """
    # Scope names can look like annotation keywords or vendor extensions.
    definition = record_definition()
    credential = "opaque-t9Z"
    scopes = {"example": f"Authorization: Bearer {credential}", "x-read": "Read records."}
    definition["components"] = oauth_components(scopes)
    requirements = [{"auth": list(scopes)}]
    definition["security"] = requirements

    published = published_definition(tmp_path, json.dumps(definition))

    # The credential must disappear while both scope names remain usable.
    assert_project_excludes_samples(tmp_path / "client", (credential.encode(),))
    published_scheme = published["components"]["securitySchemes"]["auth"]
    published_scopes = published_scheme["flows"]["clientCredentials"]["scopes"]
    assert published_scopes.keys() == scopes.keys(), "The names of the OAuth scopes changed."
    assert published_scopes["example"] == "API documentation omitted.", "The private scope description needs a neutral replacement."
    assert published_scopes["x-read"] == scopes["x-read"], "The public scope explanation changed."
    assert published["security"] == requirements, "The scopes required for authentication changed."


def oauth_components(scopes: dict[str, str]) -> dict[str, JSONValue]:
    """Return the OpenAPI components declaring one OAuth client credentials scheme.

    Args:
        scopes: Scope names mapped to their descriptions. An empty map declares no scopes.
    """
    # Declaring a scope does not require clients to request it.
    flow = {"tokenUrl": "https://example.test/token", "scopes": scopes}
    scheme = {"type": "oauth2", "flows": {"clientCredentials": flow}}
    return {"securitySchemes": {"auth": scheme}}


@pytest.mark.parametrize("location", ["unused-scope", "media-profile"])
def test_private_identifiers_in_scope_and_media_keys_stop_generation(tmp_path: Path, location: str) -> None:
    """Reject a private identifier present only in an OAuth scope name or media type parameter.

    Args:
        tmp_path: Temporary parent for the requested project.
        location: Use unused-scope for an unrequested OAuth scope or media-profile for a response media type.
    """
    # None of the associated values or security requirements contains the identifier.
    definition = record_definition()
    account = "c13dce65efde49fc87c2f9b00294fe0e"
    if location == "unused-scope":
        definition["components"] = oauth_components({account: "Read records."})
    else:
        response = definition["paths"]["/record"]["get"]["responses"]["200"]
        media_type = f"application/json; profile={account}"
        response["content"][media_type] = {"schema": {"type": "string"}}

    assert_private_input_rejected(tmp_path, json.dumps(definition), account)


@pytest.mark.parametrize("keyword", ["default", "const"])
@pytest.mark.parametrize("kind", ["array", "object"])
def test_empty_public_collection_constraints_survive_preparation(tmp_path: Path, keyword: str, kind: str) -> None:
    """Keep empty collection constraints that contain no record data.

    Args:
        tmp_path: Temporary parent for the generated project.
        keyword: Either default or const.
        kind: Either array or object.
    """
    # The same empty values must work with both supported constraint keywords.
    schema = collection_schema(kind, keyword, populated=False)
    source = response_property_source("labels", schema)

    # The SDK accepts collection defaults but cannot generate collection constants.
    published = published_definition(tmp_path, source) if keyword == "default" else package_openapi(source)

    # Verify the entire schema, including its type and the empty value.
    response = published["paths"]["/record"]["get"]["responses"]["200"]
    properties = response["content"]["application/json"]["schema"]["properties"]
    assert properties.get("labels") == schema, "The public collection lost its empty constraint or type."


def collection_schema(kind: str, keyword: str, *, populated: bool) -> dict[str, JSONValue]:
    """Return a collection schema with either an empty constraint or a synthetic record.

    Args:
        kind: Array or object, in lowercase.
        keyword: Either default or const.
        populated: True to embed a synthetic subject, False to use an empty collection.
    """
    # Arrays need an item type for the upstream Python generator.
    if kind == "array":
        items = ["entry-54Xf"] if populated else []
        return {"type": "array", "items": {"type": "string"}, keyword: items}
    record = {"subject": "entry-54Xf"} if populated else {}
    return {"type": "object", keyword: record}


@pytest.mark.parametrize("keyword", ["default", "const"])
@pytest.mark.parametrize("kind", ["array", "object"])
@pytest.mark.parametrize("private_field", [False, True], ids=["populated-public", "empty-private"])
def test_collection_exceptions_exclude_records_and_private_fields(keyword: str, kind: str, private_field: bool) -> None:
    """Reject populated public constraints and empty constraints on private fields.

    Args:
        keyword: Either default or const.
        kind: Either array or object.
        private_field: True for an empty token constraint, False for a public field containing data.
    """
    # Distinguish the two protections so a schema validation error cannot satisfy the test.
    field = "session_token" if private_field else "labels"
    schema = collection_schema(kind, keyword, populated=not private_field)
    source = response_property_source(field, schema)
    expected_reason = "private defaults" if private_field else "record values"

    with pytest.raises(BrowserError, match=expected_reason):
        package_openapi(source)


def test_response_content_preserves_an_extension_like_media_type(tmp_path: Path) -> None:
    """Preserve a media type beginning with x- alongside the regular JSON response.

    Args:
        tmp_path: Temporary parent for the generated project.
    """
    # The JSON response keeps the SDK usable while the other media type tests name preservation.
    definition = record_definition()
    response = definition["paths"]["/record"]["get"]["responses"]["200"]
    content = response["content"]
    content["x-records/json"] = {"schema": {"type": "string"}}

    published = published_definition(tmp_path, json.dumps(definition))

    # Check both alternatives to detect any change to the media type map.
    published_response = published["paths"]["/record"]["get"]["responses"]["200"]
    assert published_response["content"] == content, "Generation changed the supported response media types."


def test_referenced_path_item_named_example_survives_preparation() -> None:
    """Keep a local path item named example so the published reference remains valid."""
    # The upstream SDK does not emit operations for path item references.
    definition = record_definition()
    definition["openapi"] = "3.1.0"
    path_item = definition["paths"]["/record"]
    definition["components"] = {"pathItems": {"example": path_item}}
    definition["paths"]["/record"] = {"$ref": "#/components/pathItems/example"}

    prepared = package_openapi(json.dumps(definition))

    # Both the reference and its target are part of the public contract.
    assert prepared["paths"] == definition["paths"], "The path item reference changed."
    assert prepared["components"] == definition["components"], "The referenced path item named example disappeared."


@pytest.mark.parametrize("allowed", [True, False], ids=["accept-any", "reject-all"])
def test_local_boolean_schema_reference_keeps_its_original_value(allowed: bool) -> None:
    """Preserve both the reference and the Boolean rule for an optional response property.

    Args:
        allowed: True accepts any payload value. False forbids the property.
    """
    # OpenAPI 3.1 allows a Boolean schema even though the upstream SDK cannot render it.
    definition = record_definition()
    definition["openapi"] = "3.1.0"
    definition["components"] = {"schemas": {"Payload": allowed}}
    response = definition["paths"]["/record"]["get"]["responses"]["200"]
    properties = response["content"]["application/json"]["schema"]["properties"]
    reference = {"$ref": "#/components/schemas/Payload"}
    properties["payload"] = reference
    source = json.dumps(definition)

    prepared = package_openapi(source)

    # Keep the literal Boolean distinct from an empty schema or a missing component.
    schemas = prepared["components"]["schemas"]
    assert schemas.get("Payload") is allowed, "Preparation changed the Boolean payload rule."
    prepared_response = prepared["paths"]["/record"]["get"]["responses"]["200"]
    prepared_properties = prepared_response["content"]["application/json"]["schema"]["properties"]
    assert prepared_properties.get("payload") == reference, "The response lost its reference to the Boolean rule."


@pytest.mark.parametrize("location", ["callbacks", "webhooks"])
def test_private_notification_route_stops_generation(tmp_path: Path, location: str) -> None:
    """Reject a literal record identifier in a notification address before publishing the SDK.

    Args:
        tmp_path: Temporary parent for the requested project.
        location: Operation callbacks or top-level webhooks.
    """
    # Use a recognizable identifier in the key while leaving the request body empty.
    account = "c13dce65efde49fc87c2f9b00294fe0e"
    source = notification_source(location, account)

    assert_private_input_rejected(tmp_path, source, account)


def notification_source(location: str, segment: str) -> str:
    """Return OpenAPI 3.1 JSON with a notification route on the record service.

    Args:
        location: Use callbacks for a runtime URL expression or webhooks for a named webhook.
        segment: Final path segment of the notification address.
    """
    # Use the same receiving operation for both supported notification maps.
    definition = record_definition()
    definition["openapi"] = "3.1.0"
    path_item = {"post": {"responses": {"200": {"description": "Received"}}}}
    if location == "callbacks":
        operation = definition["paths"]["/record"]["get"]
        address = "{$request.query.z-last}/records/" + segment
        operation["callbacks"] = {"notify": {address: path_item}}
    else:
        definition["webhooks"] = {f"records/{segment}": path_item}
    return json.dumps(definition)


@pytest.mark.parametrize("location", ["callbacks", "webhooks"])
def test_safe_notification_route_survives_generation(tmp_path: Path, location: str) -> None:
    """Retain safe notification names, callback expressions and receiving operations.

    Args:
        tmp_path: Temporary parent for the generated project.
        location: Operation callbacks or top-level webhooks.
    """
    # The synthetic document contains no annotations that need removal.
    source = notification_source(location, "updated")
    expected = json.loads(source)

    published = published_definition(tmp_path, source)

    # Compare the full contract so silently deleting the callback or webhook also fails.
    assert published == expected, "The public notification address or receiving operation changed."


def test_callback_removes_private_extension_and_preserves_public_address(tmp_path: Path) -> None:
    """Omit callback extension data without treating the extension name as a private URL.

    Args:
        tmp_path: Temporary parent for the generated project.
    """
    # Only the extension contains a private identifier. The callback itself is public.
    definition = record_definition()
    address = "https://example.test/events"
    receiver = {"post": {"responses": {"200": {"description": "Received"}}}}
    account = "c13dce65-efde-49fc-87c2-f9b00294fe0e"
    callback = {address: receiver, f"x-{account}": {"subject": "entry-54Xf"}}
    definition["paths"]["/record"]["get"]["callbacks"] = {"notify": callback}

    published = published_definition(tmp_path, json.dumps(definition))

    # Scan names and values before comparing the remaining callback.
    assert_project_excludes_samples(tmp_path / "client", (account.encode(), b"entry-54Xf"))
    callbacks = published["paths"]["/record"]["get"]["callbacks"]
    assert callbacks["notify"] == {address: receiver}, "The safe callback address or receiving operation changed."


def test_credential_container_rejects_a_neutral_child_default(tmp_path: Path) -> None:
    """Reject a stored token inside a property whose name alone does not identify credentials.

    Args:
        tmp_path: Temporary parent for the requested project.
    """
    # Only the surrounding property identifies this value as a credential.
    sample = "opaque-t9Z"
    child = {"type": "string", "default": sample}
    source = response_property_source("session_token", {"type": "object", "properties": {"value": child}})

    assert_private_input_rejected(tmp_path, source, sample)


def test_account_container_preserves_a_public_status_default(tmp_path: Path) -> None:
    """Keep status choices and a default that describe the account model.

    Args:
        tmp_path: Temporary parent for the generated project.
    """
    # A status field has its own public meaning even when the surrounding object is an account.
    status = {"type": "string", "enum": ["active", "inactive"], "default": "active"}
    source = response_property_source("Account", {"type": "object", "properties": {"status": status}})

    published = published_definition(tmp_path, source)

    # Check the exact property contract after SDK generation.
    response = published["paths"]["/record"]["get"]["responses"]["200"]
    fields = response["content"]["application/json"]["schema"]["properties"]
    account = fields["Account"]
    assert account["properties"].get("status") == status, "The public account status choices or default changed."


@pytest.mark.parametrize("private_name", ["component", "annotation"])
@pytest.mark.parametrize("composed", [False, True], ids=["reference", "allOf-reference"])
def test_referenced_private_name_blocks_a_sibling_default(tmp_path: Path, private_name: str, composed: bool) -> None:
    """Reject a credential stored outside the schema that identifies its private name.

    Args:
        tmp_path: Temporary parent for the requested project.
        private_name: Identify a credential by the component name or its name annotation.
        composed: True to wrap the reference in allOf, False to reference the component directly.
    """
    # Only the referenced definition identifies this otherwise neutral property as private.
    sample = "opaque-t9Z"
    source = referenced_value_source(private_name, composed=composed, default=sample)

    assert_private_input_rejected(tmp_path, source, sample)


def referenced_value_source(private_name: str, *, composed: bool, default: str | None) -> str:
    """Return OpenAPI 3.1 JSON containing a referenced credential and a public status field.

    Args:
        private_name: Use component for SessionToken or annotation for a schema named session_token.
        composed: True for a reference inside allOf, False for a direct reference.
        default: Credential default on the outer schema, or None to omit it.
    """
    # Keep the credential field and the public field in the same response object.
    definition = record_definition()
    definition["openapi"] = "3.1.0"
    component = "SessionToken" if private_name == "component" else "InputValue"
    schema = {"type": "string"}
    if private_name == "annotation":
        schema["name"] = "session_token"
    definition["components"] = {"schemas": {component: schema}}

    # The outer default applies to the same value through either form of reference.
    reference = {"$ref": f"#/components/schemas/{component}"}
    outer: dict[str, JSONValue] = {"allOf": [reference]} if composed else reference
    if default is not None:
        outer["default"] = default
    response = definition["paths"]["/record"]["get"]["responses"]["200"]
    properties = response["content"]["application/json"]["schema"]["properties"]
    properties["value"] = outer
    properties["status"] = {"type": "string", "default": "active"}
    return json.dumps(definition)


@pytest.mark.parametrize("private_name", ["component", "annotation"])
def test_referenced_credential_preserves_a_public_sibling_default(tmp_path: Path, private_name: str) -> None:
    """Keep the public status default alongside a credential that has no stored value.

    Args:
        tmp_path: Temporary parent for the generated client.
        private_name: Identify the credential by the component name or its name annotation.
    """
    # The surrounding record is public even though one member refers to a credential.
    source = referenced_value_source(private_name, composed=True, default=None)
    expected = json.loads(source)

    published = published_definition(tmp_path, source)

    # The reference and its public sibling must both remain intact.
    assert published == expected, "The credential declaration or the public status default changed."


def test_credential_content_schema_blocks_a_nested_default(tmp_path: Path) -> None:
    """Reject a credential stored inside the JSON content of a string property.

    Args:
        tmp_path: Temporary parent for the requested project.
    """
    # Only the outer property identifies the inner string as a credential.
    sample = "opaque-t9Z"
    source = json_content_source("session_token", sample)

    assert_private_input_rejected(tmp_path, source, sample)


def json_content_source(field: str, default: str) -> str:
    """Return OpenAPI 3.1 JSON for a string whose decoded content is an object.

    Args:
        field: Outer response property containing JSON text.
        default: Value stored in the inner object's string property.
    """
    # The inner property deliberately has a neutral name.
    inner = {"type": "object", "properties": {"value": {"type": "string", "default": default}}}
    return response_property_source(field, {"type": "string", "contentMediaType": "application/json", "contentSchema": inner})


def test_public_content_schema_keeps_a_nested_default(tmp_path: Path) -> None:
    """Preserve a public default in the JSON content of a string property.

    Args:
        tmp_path: Temporary parent for the generated client.
    """
    # Use the same nested structure as the private credential.
    source = json_content_source("display_options", "compact")
    expected = json.loads(source)

    published = published_definition(tmp_path, source)

    # Check the encoded content type and nested value together.
    assert published == expected, "The public content schema or its nested default changed."


@pytest.mark.parametrize("identifier", ["member@example.test", "c13dce65-efde-49fc-87c2-f9b00294fe0e"], ids=["email", "uuid"])
def test_private_literal_as_a_property_name_stops_generation(tmp_path: Path, identifier: str) -> None:
    """Reject a private value used as a response property key.

    Args:
        tmp_path: Temporary parent for the requested project.
        identifier: Synthetic email address or UUID used as the wire name.
    """
    # The schema itself contains no sample value.
    source = response_property_source(identifier, {"type": "string"})

    assert_private_input_rejected(tmp_path, source, identifier)


@pytest.mark.parametrize("field", ["token", "accountId"])
def test_private_field_declarations_without_values_survive_generation(tmp_path: Path, field: str) -> None:
    """Keep wire names describing private inputs when no private value is present.

    Args:
        tmp_path: Temporary parent for the generated client.
        field: Ordinary token or accountId response property name.
    """
    # Contrast a field declaration with an actual identifier used as a key.
    source = response_property_source(field, {"type": "string"})
    expected = json.loads(source)

    published = published_definition(tmp_path, source)

    # The contract still needs the original names and types.
    assert published == expected, "Generation removed or renamed an ordinary private field declaration."


@pytest.mark.parametrize("expression", ["$url", "$method", "$statusCode", "$response.body#", "$request.body#"])
def test_runtime_link_values_survive_on_a_private_parameter(tmp_path: Path, expression: str) -> None:
    """Keep an exact OpenAPI runtime reference even when it supplies a private parameter.

    Args:
        tmp_path: Temporary parent for the generated client.
        expression: Runtime URL, method, status or whole-body reference with an empty JSON pointer.
    """
    # Runtime expressions carry no recorded account data.
    source = token_link_source(expression)
    expected = json.loads(source)

    published = published_definition(tmp_path, source)

    # The runtime reference must stay attached to the declared parameter.
    assert published == expected, "Generation altered the token parameter or its runtime expression."


def token_link_source(value: str, *, reusable: bool = False) -> str:
    """Return OpenAPI JSON with a link supplying a declared session_token parameter.

    Args:
        value: Exact link value, including any text around a runtime expression.
        reusable: True to reference components.links, False by default for an inline response link.
    """
    # Point the response link back to the same lookup with the next token.
    definition = record_definition()
    operation = definition["paths"]["/record"]["get"]
    operation["parameters"][0]["name"] = "session_token"
    link = {"operationId": "get_record", "parameters": {"session_token": value}}
    # The response may declare its own link or refer to a reusable definition.
    if reusable:
        definition["components"] = {"links": {"NextRecord": link}}
        link = {"$ref": "#/components/links/NextRecord"}
    operation["responses"]["200"]["links"] = {"next": link}
    return json.dumps(definition)


@pytest.mark.parametrize("expression", ["$url", "$method", "$statusCode", "$response.body#", "$request.body#"])
@pytest.mark.parametrize("prefix", [True, False], ids=["prefix", "suffix"])
def test_link_text_around_a_runtime_expression_stops_generation(tmp_path: Path, expression: str, prefix: bool) -> None:
    """Reject private parameter values that only partly match a runtime expression.

    Args:
        tmp_path: Temporary parent for the requested project.
        expression: Runtime URL, method, status or whole-body reference with an empty JSON pointer.
        prefix: True to prepend literal data, False to append it.
    """
    # Neither a prefix nor a suffix can be supplied by the runtime expression.
    sample = "opaque-t9Z"
    value = sample + expression if prefix else expression + sample
    source = token_link_source(value)

    assert_private_input_rejected(tmp_path, source, sample)


def test_composed_local_definition_keeps_an_unconstrained_token() -> None:
    """Preserve a reference to a private field definition that stores no credential."""
    # The upstream SDK cannot render references into $defs, so inspect the prepared definition.
    source = local_token_definition(default=None)
    expected = json.loads(source)

    prepared = package_openapi(source)

    # Both the nested definition and the reference must survive preparation.
    assert prepared == expected, "The local token definition or its reference changed."


def local_token_definition(*, default: str | None) -> str:
    """Return OpenAPI 3.1 JSON referring to a credential inside a nested $defs map.

    Args:
        default: Literal on the composed property, or None for a declaration without data.
    """
    # The last pointer segment alone identifies the credential.
    definition = record_definition()
    definition["openapi"] = "3.1.0"
    options = {"type": "object", "$defs": {"SessionToken": {"type": "string"}}}
    definition["components"] = {"schemas": {"Options": options}}

    # Keep the outer field neutral so the reference determines the constraint policy.
    reference = {"$ref": "#/components/schemas/Options/$defs/SessionToken"}
    outer: dict[str, JSONValue] = {"allOf": [reference]}
    if default is not None:
        outer["default"] = default
    response = definition["paths"]["/record"]["get"]["responses"]["200"]
    response["content"]["application/json"]["schema"]["properties"]["value"] = outer
    return json.dumps(definition)


def test_composed_local_definition_rejects_an_outer_credential_default() -> None:
    """Reject a default on a field referring to a private $defs name through allOf."""
    # The same reference without the default is a valid public declaration.
    source = local_token_definition(default="opaque-t9Z")

    with pytest.raises(BrowserError, match="private defaults"):
        package_openapi(source)


def test_nested_link_body_keeps_public_property_names(tmp_path: Path) -> None:
    """Preserve literal public field names inside a link request body.

    Args:
        tmp_path: Temporary parent for the generated client.
    """
    # A public metadata key does not identify any individual.
    source = nested_link_source("status")
    expected = json.loads(source)

    published = published_definition(tmp_path, source)

    # The link must retain the field name and the value it supplies.
    assert published == expected, "The nested public link body changed."


def nested_link_source(field: str) -> str:
    """Return OpenAPI JSON containing a nested metadata field in a response link.

    Args:
        field: Metadata key whose public value stays constant across test cases.
    """
    # The key under metadata is request data outside the operation's schema map.
    definition = record_definition()
    response = definition["paths"]["/record"]["get"]["responses"]["200"]
    body = {"metadata": {field: "active"}}
    response["links"] = {"next": {"operationId": "get_record", "requestBody": body}}
    return json.dumps(definition)


@pytest.mark.parametrize("identifier", ["member@example.test", "c13dce65-efde-49fc-87c2-f9b00294fe0e"], ids=["email", "uuid"])
def test_nested_link_body_rejects_private_property_names(tmp_path: Path, identifier: str) -> None:
    """Reject a private identifier stored in a link body key even when its value is public.

    Args:
        tmp_path: Temporary parent for the requested project.
        identifier: Synthetic email address or UUID used as a metadata key.
    """
    # The link payload must be checked even though it is not a schema.
    source = nested_link_source(identifier)

    assert_private_input_rejected(tmp_path, source, identifier)


@pytest.mark.parametrize("pattern", ["^[^@]+@[^@]+$", r"^\w+@example\.test$"], ids=["any-domain", "fixed-domain"])
def test_public_email_pattern_preserves_its_expression_and_schema(tmp_path: Path, pattern: str) -> None:
    """Keep a general email pattern without treating its syntax as an individual address.

    Args:
        tmp_path: Temporary parent for the generated client.
        pattern: Expression allowing multiple user names on any domain or one fixed domain.
    """
    # The character classes describe a family of keys without naming a particular person.
    expected = {pattern: {"type": "string"}}
    source = response_property_source("contacts", {"type": "object", "patternProperties": expected})

    published = published_definition(tmp_path, source)

    # Compare the complete pattern map to detect escaping changes and dropped type information.
    response = published["paths"]["/record"]["get"]["responses"]["200"]
    properties = response["content"]["application/json"]["schema"]["properties"]
    contacts = properties["contacts"]
    assert contacts.get("patternProperties") == expected, "Generation changed the public email pattern or its string schema."


@pytest.mark.parametrize(
    ("pattern", "marker"),
    [
        pytest.param("^(c13dce65efde49)(fc87c2f9b00294fe0e)$", "c13dce65efde49", id="grouped-hex"),
        pytest.param("token=sample-q2Z", "sample-q2Z", id="token-assignment"),
        pytest.param("^member@example[.]test$", "member@example", id="singleton-dot"),
        pytest.param("^member@localhost$", "member@localhost", id="local-domain"),
        pytest.param(r"^member@example\.test$", "member@example", id="email"),
        pytest.param("^c13dce65-efde-49fc-87c2-f9b00294fe0e$", "c13dce65-efde-49fc-87c2-f9b00294fe0e", id="uuid"),
    ],
)
def test_literal_identifier_in_property_pattern_stops_generation(tmp_path: Path, pattern: str, marker: str) -> None:
    """Reject a pattern naming one private identifier without printing it in the diagnostic.

    Args:
        tmp_path: Temporary parent for the requested project.
        pattern: Expression containing a synthetic credential assignment, email address or account identifier.
        marker: Part of the identifier unchanged by regex or JSON escaping.
    """
    # Only the pattern distinguishes this definition from the general email rule.
    patterns = {pattern: {"type": "string"}}
    source = response_property_source("contacts", {"type": "object", "patternProperties": patterns})

    assert_private_input_rejected(tmp_path, source, marker, pattern)


@pytest.mark.parametrize("identity", ["reference", "annotation"])
def test_private_dependency_blocks_an_enclosing_property_default(tmp_path: Path, identity: str) -> None:
    """Reject a stored credential when a dependency identifies the whole object as private.

    Args:
        tmp_path: Temporary parent for the requested project.
        identity: Use a SessionToken reference or a session_token name annotation.
    """
    # The default and the dependency apply to the same object through separate keywords.
    sample = "opaque-q2Z"
    source = dependent_payload_source(identity, sample)

    assert_private_input_rejected(tmp_path, source, sample)


def dependent_payload_source(identity: str, default: str) -> str:
    """Return OpenAPI JSON for an object whose trigger activates a second schema.

    Args:
        identity: Use reference or annotation for a credential, or public for display settings.
        default: Literal assigned to the outer object's neutral value property.
    """
    # The trigger activates a rule for the payload itself, independent of the trigger's type.
    definition = record_definition()
    definition["openapi"] = "3.1.0"
    if identity == "reference":
        definition["components"] = {"schemas": {"SessionToken": {"type": "object"}}}
        dependency = {"$ref": "#/components/schemas/SessionToken"}
    else:
        name = "session_token" if identity == "annotation" else "display_options"
        dependency = {"type": "object", "name": name}

    # The unconditionally declared value must be safe for every applicable dependency.
    fields = {"value": {"type": "string", "default": default}, "trigger": {"type": "boolean"}}
    payload = {"type": "object", "properties": fields, "dependentSchemas": {"trigger": dependency}}
    response = definition["paths"]["/record"]["get"]["responses"]["200"]
    response["content"]["application/json"]["schema"]["properties"]["payload"] = payload
    return json.dumps(definition)


def test_public_dependency_preserves_an_enclosing_property_default(tmp_path: Path) -> None:
    """Keep a display default when its enclosing payload has a public dependency.

    Args:
        tmp_path: Temporary parent for the generated client.
    """
    # Match the credential cases with a public name and harmless display setting.
    source = dependent_payload_source("public", "compact")
    expected = json.loads(source)

    published = published_definition(tmp_path, source)

    # Check that the trigger and its associated schema survive alongside the default.
    assert published == expected, "Generation changed the public dependency or its enclosing default."


@pytest.mark.parametrize("target", ["operationId", "operationRef"])
@pytest.mark.parametrize("location", ["operation", "path", "header", "body"])
def test_link_literal_respects_the_target_password_format(tmp_path: Path, target: str, location: str) -> None:
    """Reject a neutral link value when the destination declares a password.

    Args:
        tmp_path: Temporary parent for the requested project.
        target: Select the destination by operationId or local operationRef.
        location: Password declared in an operation parameter, path-level parameter, header or nested body.
    """
    # The target schema alone identifies the literal as a credential.
    sample = "opaque-t9Z"
    source = typed_link_source(target, location, sample, password=True)

    assert_private_input_rejected(tmp_path, source, sample)


def typed_link_source(target: str, location: str, value: str, *, password: bool) -> str:
    """Return OpenAPI JSON linking a record response to a typed input.

    Args:
        target: Use operationId for a name or operationRef for a local pointer.
        location: Supply an operation parameter, path-level parameter, header or nested body property.
        value: Stored string or runtime expression supplied by the link.
        password: True to declare a password, False for a public string.
    """
    # The lookup supplies a response link for either a follow-up query or a submission.
    definition = record_definition()
    path_item = definition["paths"]["/record"]
    operation = path_item["get"]
    response = operation["responses"]["200"]
    schema = {"type": "string"}
    if password:
        schema["format"] = "password"

    # The request body belongs to a separate POST operation with a nested input.
    if location == "body":
        definition["paths"]["/submit"] = {"post": submission_operation(schema)}
        destination = "submit_record" if target == "operationId" else "#/paths/~1submit/post"
        response["links"] = {"next": {target: destination, "requestBody": {"details": {"value": value}}}}
        return json.dumps(definition)

    # A parameter on the path applies to every operation unless explicitly overridden.
    parameters = operation["parameters"]
    parameters[0]["schema"] = schema
    if location == "path":
        path_item["parameters"] = [parameters.pop(0)]
    # A qualified header name must resolve even when its casing differs from the declaration.
    name = "z-last"
    if location == "header":
        parameters[0]["in"] = "header"
        name = "header.Z-Last"
    destination = "get_record" if target == "operationId" else "#/paths/~1record/get"
    response["links"] = {"next": {target: destination, "parameters": {name: value}}}
    return json.dumps(definition)


def submission_operation(value_schema: dict[str, JSONValue]) -> dict[str, JSONValue]:
    """Return a POST operation accepting a JSON object with a nested value.

    Args:
        value_schema: Schema for details.value, optionally constraining credentials.
    """
    # The link must follow the body structure to find the destination's actual type.
    details = {"type": "object", "properties": {"value": value_schema}}
    body = {"type": "object", "properties": {"details": details}}
    return {
        "operationId": "submit_record",
        "requestBody": {"content": {"application/json": {"schema": body}}},
        "responses": {"200": {"description": "Received"}},
    }


def test_link_array_rejects_a_password_required_by_contains(tmp_path: Path) -> None:
    """Reject a stored password even when the general array item schema accepts plain strings.

    Args:
        tmp_path: Temporary parent for the requested project.
    """
    # The only entry must satisfy contains as well as the ordinary items schema.
    sample = "opaque-t9Z"
    source = array_link_source("contains", sample, password=True)

    assert_private_input_rejected(tmp_path, source, sample)


def array_link_source(keyword: str, value: str, *, password: bool) -> str:
    """Return OpenAPI 3.1 JSON linking a lookup to a submission with a single nested array entry.

    Args:
        keyword: Use contains alongside items or unevaluatedItems without an items schema.
        value: Literal supplied by the link for the only array element.
        password: True for a password constraint, False for an ordinary string.
    """
    # Leave entries unevaluated only when testing the fallback schema.
    constraint = {"type": "string"}
    if password:
        constraint["format"] = "password"
    schema: dict[str, JSONValue] = {"type": "array", keyword: constraint}
    if keyword == "contains":
        schema["items"] = {"type": "string"}

    # Use neutral property names so only the destination schema can identify private data.
    definition = record_definition()
    definition["openapi"] = "3.1.0"
    definition["paths"]["/submit"] = {"post": submission_operation(schema)}
    response = definition["paths"]["/record"]["get"]["responses"]["200"]
    body = {"details": {"value": [value]}}
    response["links"] = {"next": {"operationId": "submit_record", "requestBody": body}}
    return json.dumps(definition)


def test_link_array_rejects_a_password_in_unevaluated_items() -> None:
    """Reject a stored credential when only unevaluatedItems declares its format."""
    # The SDK requires items, so verify the privacy failure during definition preparation.
    sample = "opaque-t9Z"
    source = array_link_source("unevaluatedItems", sample, password=True)

    with pytest.raises(BrowserError) as rejection:
        package_openapi(source)

    # The failure must identify private data without including its value.
    reason = str(rejection.value)
    assert_excludes_samples(reason.encode(), (sample.encode(),), "OpenAPI array link diagnostic")
    privacy_error = "private" in reason.lower()
    assert privacy_error, "The fallback item schema must trigger a privacy rejection."


@pytest.mark.parametrize("keyword", ["contains", "unevaluatedItems"])
def test_public_link_array_preserves_the_value_and_constraint(tmp_path: Path, keyword: str) -> None:
    """Keep ordinary array values when the destination declares public strings.

    Args:
        tmp_path: Temporary parent for the generated project when the SDK supports the array.
        keyword: Check contains with items or unevaluatedItems without items.
    """
    # Use the private cases' request shape with an ordinary status value.
    source = array_link_source(keyword, "active", password=False)
    expected = json.loads(source)

    # The SDK cannot render an array that relies exclusively on unevaluatedItems.
    published = published_definition(tmp_path, source) if keyword == "contains" else package_openapi(source)

    # Silent removal of either the link value or the destination schema changes the contract.
    assert published == expected, "Generation changed the public link array or its item constraint."


@pytest.mark.parametrize("location", ["operation", "path", "header", "body"])
@pytest.mark.parametrize("runtime", [True, False], ids=["runtime-password", "public-literal"])
def test_typed_link_preserves_runtime_and_public_values(tmp_path: Path, location: str, runtime: bool) -> None:
    """Preserve a future password reference and a public string literal at the same destination.

    Args:
        tmp_path: Temporary parent for the generated client.
        location: Supply an operation parameter, path-level parameter, header or nested body property.
        runtime: True for a runtime password expression, False for a public filter.
    """
    # Neither case contains a stored credential.
    value = "$response.body#/subject" if runtime else "active"
    source = typed_link_source("operationRef", location, value, password=runtime)
    expected = json.loads(source)

    published = published_definition(tmp_path, source)

    # Both the link and the corresponding target schema must stay unchanged.
    assert published == expected, "Generation changed the link expression or its destination."


@pytest.mark.parametrize("following_query", ["", "&mode=active"], ids=["token-only", "separate-public-parameter"])
def test_callback_token_from_a_runtime_expression_preserves_the_address(tmp_path: Path, following_query: str) -> None:
    """Keep the callback URL when a future request supplies its token.

    Args:
        tmp_path: Temporary parent for the generated client.
        following_query: Empty string or a separate public mode parameter beginning with an ampersand.
    """
    # The expression references an existing query parameter in the triggering operation.
    source = callback_token_source("{$request.query.z-last}" + following_query)
    expected = json.loads(source)

    published = published_definition(tmp_path, source)

    # Rewriting the callback URL would change the request.
    assert published == expected, "The runtime token expression or callback operation changed."


def callback_token_source(value: str) -> str:
    """Return OpenAPI JSON declaring a callback with a token query argument.

    Args:
        value: Exact text after token=, including escapes or any following query parameters.
    """
    # Keep the receiving operation and host fixed across all callback cases.
    definition = record_definition()
    address = "https://example.test/notify?token=" + value
    receiver = {"post": {"responses": {"200": {"description": "Received"}}}}
    definition["paths"]["/record"]["get"]["callbacks"] = {"notify": {address: receiver}}
    return json.dumps(definition)


@pytest.mark.parametrize(
    ("value", "marker"),
    [
        pytest.param("opaque-t9Z", "opaque-t9Z", id="literal"),
        pytest.param("%7B$request.query.z-last%7D", "z-last", id="encoded-braces"),
        pytest.param("{%24request.query.z-last}", "z-last", id="encoded-dollar"),
        pytest.param("{$request.query.z-last}opaque-t9Z", "opaque-t9Z", id="literal-suffix"),
        pytest.param("{$request.query.z-last}/opaque-t9Z", "opaque-t9Z", id="slash-suffix"),
        pytest.param("{$request.query.z-last}?opaque-t9Z", "opaque-t9Z", id="question-mark-suffix"),
        pytest.param("opaque-t9Z{$request.query.z-last}", "opaque-t9Z", id="literal-prefix"),
    ],
)
def test_callback_runtime_syntax_cannot_hide_a_literal_token(tmp_path: Path, value: str, marker: str) -> None:
    """Reject stored token text even when it resembles or surrounds a runtime expression.

    Args:
        tmp_path: Temporary parent for the requested project.
        value: Token argument with literal data or encoded expression syntax.
        marker: Part of the argument that must not appear in the diagnostic.
    """
    # Use the same receiving operation as the valid runtime expression.
    source = callback_token_source(value)

    assert_private_input_rejected(tmp_path, source, marker, value)


@pytest.mark.parametrize("owner", ["document", "operation"])
def test_oauth_requirement_keeps_public_scope_identifiers(tmp_path: Path, owner: str) -> None:
    """Keep colon-separated public scope names in both declarations and requirements.

    Args:
        tmp_path: Temporary parent for the generated client.
        owner: Require the scopes on the whole document or the record operation.
    """
    # These names look like labels in prose but identify OAuth permissions.
    definition = record_definition()
    scopes = {"user:read": "Read users.", "record:read": "Read records."}
    definition["components"] = oauth_components(scopes)
    requirement_owner = definition if owner == "document" else definition["paths"]["/record"]["get"]
    requirement_owner["security"] = [{"auth": list(scopes)}]
    source = json.dumps(definition)

    published = published_definition(tmp_path, source)

    # The required names must still match the declarations in the security scheme.
    assert published == definition, "Generation changed the public OAuth scopes or their requirements."


def test_private_identifier_in_a_scope_requirement_stops_generation(tmp_path: Path) -> None:
    """Reject a private identifier found only in the list of required scopes.

    Args:
        tmp_path: Temporary parent for the requested project.
    """
    # Keep the scheme's descriptions and scope map free of the private identifier.
    definition = record_definition()
    definition["components"] = oauth_components({"read": "Read records."})
    sample = "c13dce65efde49fc87c2f9b00294fe0e"
    definition["security"] = [{"auth": [sample]}]

    assert_private_input_rejected(tmp_path, json.dumps(definition), sample)


@pytest.mark.parametrize("location", ["pattern", "propertyNames"])
def test_generic_email_rule_preserves_the_published_schema(tmp_path: Path, location: str) -> None:
    """Keep a validation rule that accepts multiple addresses at the same domain.

    Args:
        tmp_path: Temporary parent for the generated client.
        location: Apply the pattern to a string or to an object's propertyNames.
    """
    # A variable local part permits a family of addresses.
    source = email_pattern_source(location, r"^\w+@example\.test$")
    expected = json.loads(source)

    published = published_definition(tmp_path, source)

    # The complete rule must survive, including its escaping and placement.
    assert published == expected, "Generation altered a public email validation rule."


def email_pattern_source(location: str, expression: str) -> str:
    """Return OpenAPI 3.1 JSON with a regular expression on values or property names.

    Args:
        location: Use pattern for a string or propertyNames for the keys of an object.
        expression: Exact regular expression to place in the string schema.
    """
    # Apply the same string rule in both supported positions.
    rule = {"type": "string", "pattern": expression}
    schema = rule if location == "pattern" else {"type": "object", "propertyNames": rule}
    return response_property_source("contacts", schema)


@pytest.mark.parametrize("location", ["pattern", "propertyNames"])
@pytest.mark.parametrize(
    ("pattern", "sample"),
    [(r"^member@example\.test$", "member@example"), ("^(c13dce65efde49)(fc87c2f9b00294fe0e)$", "c13dce65efde49")],
)
def test_literal_private_rule_stops_generation(tmp_path: Path, location: str, pattern: str, sample: str) -> None:
    """Reject a validation rule embedding an individual address or identifier.

    Args:
        tmp_path: Temporary parent for the requested project.
        location: Apply the pattern to a string or to an object's propertyNames.
        pattern: Literal regex rule, possibly grouping parts of the identifier.
        sample: Synthetic private text that must stay out of diagnostics.
    """
    # The stored identifier distinguishes this pattern from a public validation rule.
    source = email_pattern_source(location, pattern)

    assert_private_input_rejected(tmp_path, source, sample)


@pytest.mark.parametrize("prefix", ["public=ok;", "next=https://example.test/other?"], ids=["semicolon", "nested-url"])
def test_callback_rejects_a_literal_token_after_a_public_query_value(tmp_path: Path, prefix: str) -> None:
    """Reject a credential following a public query argument or inside a nested callback URL.

    Args:
        tmp_path: Temporary parent for the requested project.
        prefix: Public query argument ending with a semicolon or the start of a nested URL query.
    """
    # A public argument before the private assignment must not hide the credential.
    sample = "opaque-t9Z"
    source = callback_query_source(f"{prefix}token={sample}")

    assert_private_input_rejected(tmp_path, source, sample)


def callback_query_source(query: str) -> str:
    """Return OpenAPI JSON with the supplied query on a public callback address.

    Args:
        query: Complete query string without the leading question mark.
    """
    # Keep the receiving operation fixed across public and private nested URLs.
    definition = record_definition()
    address = "https://example.test/notify?" + query
    receiver = {"post": {"responses": {"200": {"description": "Received"}}}}
    definition["paths"]["/record"]["get"]["callbacks"] = {"notify": {address: receiver}}
    return json.dumps(definition)


def test_callback_preserves_a_nested_url_with_a_public_filter(tmp_path: Path) -> None:
    """Keep a nested callback URL when it contains only a public filter.

    Args:
        tmp_path: Temporary parent for the generated client.
    """
    # The nested query has the same structure as the rejected token assignment.
    source = callback_query_source("next=https://example.test/other?filter=active")
    expected = json.loads(source)

    published = published_definition(tmp_path, source)

    # The callback must retain both URLs and the original filter.
    assert published == expected, "Generation changed the nested public callback URL."


def test_link_body_uses_ecmascript_digit_rules_for_password_properties(tmp_path: Path) -> None:
    """Reject a password under a non-ASCII digit key matched by an ECMAScript non-digit rule.

    Args:
        tmp_path: Temporary parent for the requested project.
    """
    # ECMAScript counts only ASCII digits for this pattern, so Arabic-Indic one matches.
    definition = record_definition()
    definition["openapi"] = "3.1.0"
    password = {"type": "string", "format": "password"}
    schema = {"type": "object", "patternProperties": {r"^\D+$": password}}
    definition["paths"]["/submit"] = {"post": submission_operation(schema)}

    # The link key alone determines whether the destination schema treats the value as private.
    sample = "opaque-t9Z"
    body = {"details": {"value": {"١": sample}}}
    response = definition["paths"]["/record"]["get"]["responses"]["200"]
    response["links"] = {"next": {"operationId": "submit_record", "requestBody": body}}

    assert_private_input_rejected(tmp_path, json.dumps(definition), sample)


@pytest.mark.parametrize(
    ("pattern", "key"),
    [
        pytest.param(r"^\d+$", "١", id="non-ascii-digit"),
        pytest.param("^.$", "\r", id="carriage-return"),
        pytest.param("^.$", "🦊", id="emoji"),
        pytest.param("^active$", "active\n", id="trailing-newline"),
    ],
)
def test_link_body_applies_password_fallback_outside_the_public_pattern(tmp_path: Path, pattern: str, key: str) -> None:
    """Reject stored passwords for keys that only match under Python's regular expression rules.

    Args:
        tmp_path: Temporary parent for the requested project.
        pattern: ECMAScript expression selecting public property names.
        key: Non-ASCII digit, emoji or key containing a line terminator outside the public pattern.
    """
    # ECMAScript leaves these keys to the additionalProperties schema.
    sample = "opaque-t9Z"
    source = password_fallback_link_source(pattern, key, sample)

    assert_private_input_rejected(tmp_path, source, sample)


def password_fallback_link_source(pattern: str, key: str, value: str) -> str:
    """Return OpenAPI JSON for a link whose destination treats unmatched properties as passwords.

    Args:
        pattern: ECMAScript expression selecting public property names.
        key: Nested property name in the link request body.
        value: String stored under that property name.
    """
    # The password fallback applies only to keys outside the public pattern.
    definition = record_definition()
    definition["openapi"] = "3.1.0"
    patterns = {pattern: {"type": "string"}}
    fallback = {"type": "string", "format": "password"}
    schema = {"type": "object", "patternProperties": patterns, "additionalProperties": fallback}
    definition["paths"]["/submit"] = {"post": submission_operation(schema)}

    # The destination's pattern decides which schema governs the linked value.
    body = {"details": {"value": {key: value}}}
    response = definition["paths"]["/record"]["get"]["responses"]["200"]
    response["links"] = {"next": {"operationId": "submit_record", "requestBody": body}}
    # Keep non-BMP characters intact because the YAML reader treats escaped surrogate pairs as two characters.
    return json.dumps(definition, ensure_ascii=False)


@pytest.mark.parametrize(
    ("pattern", "key"),
    [
        pytest.param(r"^\d+$", "1", id="ascii-digit"),
        pytest.param("^.$", "a", id="single-character"),
        pytest.param("^active$", "active", id="exact-word"),
        pytest.param("^(?:active|closed)$", "active", id="noncapturing-alternatives"),
    ],
)
def test_link_body_preserves_a_public_value_matching_the_pattern(tmp_path: Path, pattern: str, key: str) -> None:
    """Keep a link value when its key matches the public pattern under ECMAScript rules.

    Args:
        tmp_path: Temporary parent for the generated client.
        pattern: ECMAScript expression selecting public property names.
        key: Ordinary ASCII name matching the pattern.
    """
    # A direct match excludes this field from the password fallback.
    source = password_fallback_link_source(pattern, key, "active")
    expected = json.loads(source)

    published = published_definition(tmp_path, source)

    # Keep the link and the password fallback for other keys intact.
    assert published == expected, "Generation changed the public key, link value or fallback schema."


def test_operation_without_responses_removes_its_request_example() -> None:
    """Remove a request sample even when the operation omits the optional responses map."""
    # OpenAPI 3.1 accepts this operation, but the upstream SDK requires responses.
    sample = "entry-54Xf"
    operation = submission_without_responses()
    media = operation["requestBody"]["content"]["application/json"]
    media["example"] = sample
    definition = record_definition()
    definition["openapi"] = "3.1.0"
    definition["paths"]["/submit"] = {"post": operation}

    prepared = package_openapi(json.dumps(definition))

    # Keep the operation and input schema while removing the entire example.
    published = json.dumps(prepared).encode()
    assert_excludes_samples(published, (sample.encode(),), "prepared operation without responses")
    submitted = prepared["paths"]["/submit"]["post"]
    assert submitted == submission_without_responses(), "The prepared operation must retain its request schema without the example."


def submission_without_responses() -> dict[str, JSONValue]:
    """Return a fresh named POST operation with a string input and no declared responses."""
    # Both operations and links can have operationId and requestBody.
    media = {"schema": {"type": "string"}}
    return {"operationId": "submit_record", "requestBody": {"content": {"application/json": media}}}


def test_operation_without_responses_rejects_a_private_parameter_default() -> None:
    """Reject a credential stored in an operation parameter even when responses are absent."""
    # Only the parameter name reveals that the default is private.
    operation = submission_without_responses()
    schema = {"type": "string", "default": "opaque-q2Z"}
    operation["parameters"] = [{"name": "session_token", "in": "query", "schema": schema}]
    definition = record_definition()
    definition["openapi"] = "3.1.0"
    definition["paths"]["/submit"] = {"post": operation}

    # Require a privacy failure rather than a refusal to validate the operation.
    with pytest.raises(BrowserError, match="private defaults"):
        package_openapi(json.dumps(definition))


@pytest.mark.parametrize(
    "pattern",
    [
        "^session_token$",
        "^accountId$",
        "session_token$",
        "^(?:session_token)$",
        "(status|session_token)$",
        "^(accountId|status)$",
        "^session_(?:key|(?:token))$",
        "session_toke[n]",
        r"session_toke\x6e",
    ],
)
def test_private_property_pattern_blocks_a_stored_default(tmp_path: Path, pattern: str) -> None:
    """Apply private field rules to exact and suffix patterns naming private fields.

    Args:
        tmp_path: Temporary parent for the requested project.
        pattern: Literal or grouped expression naming a session token or account identifier.
    """
    # The property's schema contains no independent signal that the value is private.
    sample = "opaque-q2Z"
    patterns = {pattern: {"type": "string", "default": sample}}
    source = response_property_source("details", {"type": "object", "patternProperties": patterns})

    assert_private_input_rejected(tmp_path, source, sample)


@pytest.mark.parametrize(
    ("pattern", "default"),
    [
        ("^account_status$", "active"),
        ("^session_token$", None),
        ("account_status$", "active"),
        ("session_token$", None),
        ("^(?:session_token)$", None),
        ("(status|session_token)$", None),
        ("^(status|mode)$", "active"),
        ("(?:status|mode)$", "active"),
        ("^record_(?:status|(?:mode))$", "active"),
        ("^(record_)(status)$", "active"),
        ("statu[s]", "active"),
        (r"statu\x73", "active"),
    ],
)
def test_property_pattern_preserves_safe_declarations(tmp_path: Path, pattern: str, default: str | None) -> None:
    """Keep the published anchors, a public status default and a credential declaration without data.

    Args:
        tmp_path: Temporary parent for the generated client.
        pattern: Literal or grouped pattern matching public fields, credentials or both.
        default: Public fixture value, or None when the rule only declares a field.
    """
    # Only the public field has a stored value.
    schema = {"type": "string"}
    if default is not None:
        schema["default"] = default
    source = response_property_source("details", {"type": "object", "patternProperties": {pattern: schema}})
    expected = json.loads(source)

    published = published_definition(tmp_path, source)

    # Deriving a field name for privacy must leave the regex unchanged.
    assert published == expected, "The property expression or its safe schema changed."


def test_property_pattern_expansion_stops_at_the_alternative_limit() -> None:
    """Bound the product of two small literal groups even when each group fits separately."""
    # The two choices in each group produce four distinct names together.
    pattern = "^(red|blue)_(?:status|mode)$"
    expected = {"red_status", "red_mode", "blue_status", "blue_mode"}
    exact_limit = len(expected)

    # Accept the exact boundary and refuse expansion when one name would exceed it.
    names = package_privacy.literal_field_suffixes(pattern, max_alternatives=exact_limit)
    assert set(names) == expected, "The parser lost a name at the permitted alternative limit."
    with pytest.raises(package_privacy.LiteralPatternLimitError):
        package_privacy.literal_field_suffixes(pattern, max_alternatives=exact_limit - 1)


@pytest.mark.parametrize("component", ["Account", "Record"])
def test_account_link_preserves_a_public_status_member(tmp_path: Path, component: str) -> None:
    """Keep the same public status in links targeting account and neutral object schemas.

    Args:
        tmp_path: Temporary parent for the generated client.
        component: Account or Record component name for the same object shape.
    """
    # An account can contain a public status without disclosing a record identifier.
    source = component_link_source(component, {"status": "active"})
    expected = json.loads(source)

    published = published_definition(tmp_path, source)

    # Check both the target reference and the literal member supplied by the link.
    assert published == expected, "Generation changed the public status link or its target."


def component_link_source(component: str, body: JSONValue) -> str:
    """Return an OpenAPI document with a link posting a body to a referenced input schema.

    Args:
        component: AccountId for a string or Account, Record or SessionToken for an object.
        body: JSON value supplied by the link, matching the selected component shape.
    """
    # Only the component name determines whether the entire body is a credential.
    definition = record_definition()
    fields = {"status": {"type": "string"}, "accountId": {"type": "string"}}
    schema = {"type": "string"} if component == "AccountId" else {"type": "object", "properties": fields}
    definition["components"] = {"schemas": {component: schema}}

    # Link the lookup to a submission whose request body uses the component directly.
    reference = {"$ref": f"#/components/schemas/{component}"}
    request = {"content": {"application/json": {"schema": reference}}}
    submission = {"operationId": "submit_record", "requestBody": request, "responses": {"200": {"description": "Received"}}}
    definition["paths"]["/submit"] = {"post": submission}
    response = definition["paths"]["/record"]["get"]["responses"]["200"]
    response["links"] = {"next": {"operationId": "submit_record", "requestBody": body}}
    return json.dumps(definition)


@pytest.mark.parametrize("component", ["AccountId", "Account", "SessionToken"])
def test_account_link_blocks_private_scalars_members_and_credentials(tmp_path: Path, component: str) -> None:
    """Reject a private scalar, a private account member or a literal inside a credential object.

    Args:
        tmp_path: Temporary parent for the requested project.
        component: AccountId for a scalar, Account for a private member or SessionToken for a credential.
    """
    # A credential object protects even a member whose name would otherwise be public.
    sample = "opaque-q2Z"
    bodies = {"AccountId": sample, "Account": {"accountId": sample}, "SessionToken": {"status": sample}}
    source = component_link_source(component, bodies[component])

    assert_private_input_rejected(tmp_path, source, sample)


def test_account_link_rejects_a_mapping_for_a_private_string_schema(tmp_path: Path) -> None:
    """Reject a literal mapping when Account declares a string despite listing object properties.

    Args:
        tmp_path: Temporary parent for the requested project.
    """
    # Change only the declared type from the public Account object control.
    sample = "active"
    definition = json.loads(component_link_source("Account", {"status": sample}))
    definition["components"]["schemas"]["Account"]["type"] = "string"

    assert_private_input_rejected(tmp_path, json.dumps(definition), sample)


def test_uncertain_property_pattern_keeps_the_private_fallback() -> None:
    """Retain password checks when a complex expression cannot establish a definite public match."""
    # A short matching key tests conservative handling without timing a pathological search.
    sample = "opaque-q2Z"
    source = password_fallback_link_source("^(ab+)+$", "ab", sample)

    # A possible match cannot exclude the private additionalProperties schema.
    with pytest.raises(BrowserError, match="private request values"):
        package_openapi(source)


def test_linear_property_pattern_preserves_a_public_link_value(tmp_path: Path) -> None:
    """Allow a definite match on a linear expression to select the public property schema.

    Args:
        tmp_path: Temporary parent for the generated client.
    """
    # Keep the same short key and fallback as the uncertain expression case.
    source = password_fallback_link_source("^[ab]+$", "ab", "active")
    expected = json.loads(source)

    published = published_definition(tmp_path, source)

    # Confirm the public link and password fallback are both retained.
    assert published == expected, "The supported expression lost its public link value or fallback schema."


def test_nested_link_pattern_stays_uncertain_without_regex_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reject dispatch of nested repetition to either regex engine entry point.

    Args:
        monkeypatch: Temporarily guard the privacy module's search and fullmatch functions.
    """
    # Guard both spellings because the matcher can remove anchors before checking an atom.
    expression = "^(ab+)+$"
    forbidden = {expression, expression[1:-1]}
    guarded_search = partial(match_static_pattern, re.search, forbidden)
    guarded_fullmatch = partial(match_static_pattern, re.fullmatch, forbidden)

    # Limit the patches to the matcher call because other modules share Python's re module.
    with monkeypatch.context() as patches:
        patches.setattr(package_privacy.re, "search", guarded_search)
        patches.setattr(package_privacy.re, "fullmatch", guarded_fullmatch)
        result = package_privacy.link_property_match(expression, "ab")

    # An uncertain result keeps both the matched schema and fallback checks in scope.
    assert result == "possible", "Nested repetition must remain uncertain without running the supplied regex."


def match_static_pattern(
    original: Callable[[str, str, int], re.Match[str] | None], forbidden: set[str], pattern: str, string: str, flags: int = 0
) -> re.Match[str] | None:
    """Fail before matching the supplied expression and delegate static checks to the original function.

    Args:
        original: Unpatched search or fullmatch function returning a match or None.
        forbidden: Original and unanchored forms of the nested expression.
        pattern: Expression passed to the patched function.
        string: Text the matcher wants to inspect.
        flags: Python regex flags, defaulting to zero for ordinary matching.
    """
    # Check before delegation so the test can detect unsafe execution without performing it.
    if pattern in forbidden:
        pytest.fail("The matcher attempted to execute a nested schema expression.")
    return original(pattern, string, flags)


def test_component_link_keeps_a_runtime_token_reference(tmp_path: Path) -> None:
    """Keep a reusable response link that obtains its token at runtime.

    Args:
        tmp_path: Temporary parent for the generated project.
    """
    # The response references a component instead of declaring the link inline.
    source = token_link_source("$url", reusable=True)
    expected = json.loads(source)

    published = published_definition(tmp_path, source)

    # Keep the original pointer as well as the link it selects.
    assert published == expected, "The reusable link or its runtime token reference changed."


def test_component_link_rejects_a_stored_token(tmp_path: Path) -> None:
    """Apply private parameter checks to links defined in components.links.

    Args:
        tmp_path: Temporary parent for the requested project.
    """
    # Only the value differs from the safe reusable link.
    sample = "opaque-q2Z"
    source = token_link_source(sample, reusable=True)

    assert_private_input_rejected(tmp_path, source, sample)


@pytest.mark.parametrize("key", ["🦊", "\ud83e\udd8a"], ids=["codepoint", "surrogates"])
def test_single_dot_match_is_uncertain_for_an_emoji(key: str) -> None:
    """Keep fallback constraints when a property key requires two UTF-16 code units.

    Args:
        key: An emoji represented as one code point or a pair of escaped surrogates.
    """
    # The parsed spelling can differ while the wire key denotes the same character.
    result = package_privacy.link_property_match("^.$", key)

    # A definite match would skip the additionalProperties password check.
    assert result == "possible", "The single dot cannot safely classify an emoji as a public property."


def test_account_link_preserves_a_query_object_declared_by_media_type(tmp_path: Path) -> None:
    """Keep the public status when a linked account query parameter carries a JSON object.

    Args:
        tmp_path: Temporary parent for the generated project.
    """
    # The media type supplies the parameter schema instead of a direct schema keyword.
    definition = record_definition()
    operation = definition["paths"]["/record"]["get"]
    schema = {"type": "object", "properties": {"status": {"type": "string"}}}
    content = {"application/json": {"schema": schema}}
    operation["parameters"][0] = {"name": "account", "in": "query", "content": content}
    link = {"operationId": "get_record", "parameters": {"account": {"status": "active"}}}
    operation["responses"]["200"]["links"] = {"next": link}

    published = published_definition(tmp_path, json.dumps(definition))

    # The published link and its typed query parameter must agree with the original contract.
    assert published == definition, "Generation changed the JSON account parameter or its linked status."


@pytest.mark.parametrize("keyword", ["allOf", "$ref"])
@pytest.mark.parametrize("coverage", ["properties", "unevaluatedProperties"])
def test_link_keeps_a_public_member_evaluated_by_a_required_schema(tmp_path: Path, keyword: str, coverage: str) -> None:
    """Preserve a public status when a required schema evaluates it before the password fallback.

    Args:
        tmp_path: Temporary parent for the generated project.
        keyword: allOf for an inline branch or $ref for a local schema reference.
        coverage: Child keyword evaluating the status explicitly or as an otherwise unevaluated member.
    """
    # The enclosing schema supplies no properties of its own.
    source = composed_link_source(keyword, "status", "active", coverage=coverage)
    expected = json.loads(source)

    published = published_definition(tmp_path, source)

    # Both the public value and the private fallback must remain in the published contract.
    assert published == expected, "Generation changed the public status or its composed schema."


def composed_link_source(keyword: str, field: str, value: str, *, coverage: str = "properties") -> str:
    """Return a linked request with a password fallback for unevaluated members.

    Args:
        keyword: allOf or $ref to require the status schema, anyOf to make its application uncertain.
        field: Name of the sole member in the linked request body.
        value: Literal supplied for that member.
        coverage: Use properties by default or unevaluatedProperties for a child fallback.
    """
    # The target combines a public status declaration with a private fallback in OpenAPI 3.1.
    definition = json.loads(component_link_source("Record", {field: value}))
    definition["openapi"] = "3.1.0"
    schemas = definition["components"]["schemas"]
    rule = {"status": {"type": "string"}} if coverage == "properties" else {"type": "string"}
    public = {"type": "object", coverage: rule}
    target = {"type": "object", "unevaluatedProperties": {"type": "string", "format": "password"}}
    schemas["Record"] = target

    # An alternative branch can accept the request without evaluating the status member.
    if keyword == "$ref":
        schemas["Details"] = public
        target["$ref"] = "#/components/schemas/Details"
    elif keyword == "anyOf":
        target["anyOf"] = [dict(public, required=["category"]), {"type": "object"}]
    else:
        target["allOf"] = [public]
    return json.dumps(definition)


@pytest.mark.parametrize(("keyword", "field"), [("allOf", "extra"), ("$ref", "extra"), ("anyOf", "status")])
def test_link_rejects_a_literal_without_guaranteed_public_evaluation(tmp_path: Path, keyword: str, field: str) -> None:
    """Reject a stored value when the private fallback can still apply to the linked member.

    Args:
        tmp_path: Temporary parent for the requested project.
        keyword: allOf, local $ref or anyOf in the destination schema.
        field: Undeclared extra member or status declared only in an inapplicable branch.
    """
    # A missing category prevents the optional status declaration from evaluating the member.
    sample = "opaque-t9Z"
    source = composed_link_source(keyword, field, sample)

    assert_private_input_rejected(tmp_path, source, sample)


def test_link_applies_sibling_additional_properties_to_a_composed_status(tmp_path: Path) -> None:
    """Reject a literal when only an allOf branch declares the linked member.

    Args:
        tmp_path: Temporary parent for the requested project.
    """
    # additionalProperties considers only declarations in its own schema.
    sample = "opaque-t9Z"
    definition = json.loads(composed_link_source("allOf", "status", sample))
    target = definition["components"]["schemas"]["Record"]
    target["additionalProperties"] = target.pop("unevaluatedProperties")

    assert_private_input_rejected(tmp_path, json.dumps(definition), sample)


@pytest.mark.parametrize(
    ("pattern", "member", "expected"),
    [("^foo|bar$", "foo-more", "possible"), ("^foo|bar$", "more-bar", "possible"), ("^(foo|bar)$", "foo-more", "no_match")],
)
def test_link_matcher_distinguishes_branch_anchors_from_group_anchors(pattern: str, member: str, expected: str) -> None:
    """Treat branches with separate anchors as uncertain and grouped alternatives as exact.

    Args:
        pattern: OpenAPI property-name pattern with branch-level or group-level anchors.
        member: Public Link body key to compare.
        expected: Expected pattern applicability for that member.
    """
    # A pattern can match only a prefix or suffix of the key when branches have separate anchors.
    result = package_privacy.link_property_match(pattern, member)

    assert result == expected, "The matcher must preserve branch-level anchor semantics when classifying a Link key."


def test_private_schema_keyword_stops_generation(tmp_path: Path) -> None:
    """Reject an identifier used only as an OpenAPI 3.1 custom schema keyword.

    Args:
        tmp_path: Temporary parent for the requested client.
    """
    # Neither the field name nor its annotation value carries private data.
    identifier = "c13dce65efde49fc87c2f9b00294fe0e"
    source = response_property_source("state", {"type": "string", identifier: "active"})

    assert_private_input_rejected(tmp_path, source, identifier)


def test_public_schema_keyword_survives_generation(tmp_path: Path) -> None:
    """Preserve an unfamiliar schema keyword with a public value.

    Args:
        tmp_path: Temporary parent for the generated client.
    """
    # OpenAPI 3.1 accepts custom JSON Schema keywords without a vendor prefix.
    source = response_property_source("state", {"type": "string", "displayState": "active"})
    expected = json.loads(source)

    published = published_definition(tmp_path, source)

    # Retain the spelling and the value of the annotation.
    assert published == expected, "Generation changed a public schema keyword."


@pytest.mark.parametrize("form", ["direct", "allOf", "anyOf", "oneOf", "required-anyOf", "required-oneOf", "exclusive", "reference"])
def test_singleton_account_range_stops_generation(tmp_path: Path, form: str) -> None:
    """Reject numeric bounds that disclose one account identifier.

    Args:
        tmp_path: Temporary parent for the requested client.
        form: Direct, composed, exclusive or referenced bounds defining a single integer.
    """
    # An exclusive lower endpoint one integer below the maximum leaves only that maximum.
    account = 7291042
    bounds = {
        "direct": {"minimum": account, "maximum": account},
        "allOf": {"allOf": [{"minimum": account}, {"maximum": account}]},
        "anyOf": {"minimum": account, "anyOf": [{"maximum": account}]},
        "oneOf": {"minimum": account, "oneOf": [{"maximum": account}]},
        "required-anyOf": {"allOf": [{"anyOf": [{"minimum": account}]}, {"anyOf": [{"maximum": account}]}]},
        "required-oneOf": {"allOf": [{"oneOf": [{"minimum": account}]}, {"oneOf": [{"maximum": account}]}]},
        "exclusive": {"exclusiveMinimum": account - 1, "maximum": account},
        "reference": {"$ref": "#/components/schemas/LowerBound", "maximum": account},
    }
    source = response_property_source("accountId", {"type": "integer", **bounds[form]})

    # OpenAPI 3.1 applies the referenced lower limit alongside the local upper limit.
    if form == "reference":
        definition = json.loads(source)
        definition["components"] = {"schemas": {"LowerBound": {"type": "integer", "minimum": account}}}
        source = json.dumps(definition)

    assert_private_input_rejected(tmp_path, source, str(account))


@pytest.mark.parametrize("form", ["direct", "allOf", "reference"])
def test_multiple_of_leaving_one_account_stops_generation(tmp_path: Path, form: str) -> None:
    """Reject an account range when just one multiple meets both bounds.

    Args:
        tmp_path: Temporary parent for the requested project.
        form: Direct multipleOf keyword, required allOf branch or local schema reference.
    """
    # The three consecutive integers include only one multiple of the account identifier.
    account = 7291042
    limits = {"minimum": account - 1, "maximum": account + 1}
    step = {"multipleOf": account}
    rules = {"direct": step, "allOf": {"allOf": [step]}, "reference": {"$ref": "#/components/schemas/Step"}}
    source = response_property_source("accountId", {"type": "integer", **limits, **rules[form]})

    # The reference contributes the step while the enclosing schema supplies both endpoints.
    if form == "reference":
        definition = json.loads(source)
        definition["components"] = {"schemas": {"Step": step}}
        source = json.dumps(definition)

    assert_private_input_rejected(tmp_path, source, str(account))


@pytest.mark.parametrize(
    ("field", "kind", "bounds"),
    [
        ("accountId", "integer", {"minimum": 1, "maximum": 10000}),
        ("accountId", "integer", {"minimum": 24, "maximum": 50, "multipleOf": 25}),
        ("pageSize", "integer", {"minimum": 24, "maximum": 26, "multipleOf": 25}),
        ("accountId", "integer", {"exclusiveMinimum": 23, "maximum": 25}),
        ("accountId", "number", {"exclusiveMinimum": 24, "exclusiveMaximum": 26}),
        ("accountId", "string", {"minimum": 25, "maximum": 25}),
        ("pageSize", "integer", {"minimum": 25, "maximum": 25, "default": 25}),
    ],
)
def test_public_numeric_constraints_survive_generation(tmp_path: Path, field: str, kind: str, bounds: dict[str, int]) -> None:
    """Keep bounds that leave identifiers unrestricted or multivalued and a fixed public page size.

    Args:
        tmp_path: Temporary parent for the generated client.
        field: Account identifier or public page size.
        kind: Integer or number for numeric ranges, string when numeric limits have no effect.
        bounds: Inclusive or exclusive numeric limits with an optional multiple or default.
    """
    # The open number interval allows fractional values even though only one integer fits.
    source = response_property_source(field, {"type": kind, **bounds})
    expected = json.loads(source)

    published = published_definition(tmp_path, source)

    # A scrubber must not change the numeric contract.
    assert published == expected, "Generation changed safe numeric constraints."


@pytest.mark.parametrize("keyword", ["allOf", "$ref"])
def test_string_account_preserves_inapplicable_composed_bounds(tmp_path: Path, keyword: str) -> None:
    """Keep numeric limits that cannot constrain the enclosing string account identifier.

    Args:
        tmp_path: Temporary parent for the generated client.
        keyword: allOf for inline limits or $ref for a local component.
    """
    # Only the enclosing schema declares the type of the value.
    bounds = {"minimum": 25, "maximum": 25}
    nested = [bounds] if keyword == "allOf" else "#/components/schemas/Limits"
    source = response_property_source("accountId", {"type": "string", keyword: nested})
    expected = json.loads(source)
    if keyword == "$ref":
        expected["components"] = {"schemas": {"Limits": bounds}}

    published = published_definition(tmp_path, json.dumps(expected))

    # The published contract must retain both the string type and the original limits.
    assert published == expected, "Generation altered the composed string account schema."


@pytest.mark.parametrize("referenced", [False, True], ids=["inline", "component"])
def test_schema_annotations_cannot_hide_a_link_password(tmp_path: Path, referenced: bool) -> None:
    """Reject a Link literal when nested name and in keywords mimic the owning parameter.

    Args:
        tmp_path: Temporary parent for the requested client.
        referenced: True to resolve the parameter through components.parameters.
    """
    # Only the owning schema declares a password format.
    sample = "opaque-t9Z"
    source = annotated_parameter_source(sample, referenced=referenced, password=True)

    assert_private_input_rejected(tmp_path, source, sample)


def annotated_parameter_source(value: str, *, referenced: bool, password: bool) -> str:
    """Return OpenAPI 3.1 JSON with a parameter whose inner schema repeats its location.

    Args:
        value: Literal or runtime expression supplied by the response Link.
        referenced: True to reference a reusable parameter or False for an inline declaration.
        password: True for a password format or False for a public string.
    """
    # The nested keywords are annotations on a string schema.
    definition = json.loads(typed_link_source("operationId", "query", value, password=password))
    definition["openapi"] = "3.1.0"
    parameters = definition["paths"]["/record"]["get"]["parameters"]
    parameter = parameters[0]
    parameter["schema"]["allOf"] = [{"name": "z-last", "in": "query"}]

    # A genuine parameter reference must lead to the same declaration.
    if referenced:
        definition["components"] = {"parameters": {"Last": parameter}}
        parameters[0] = {"$ref": "#/components/parameters/Last"}
    return json.dumps(definition)


@pytest.mark.parametrize("referenced", [False, True], ids=["inline", "component"])
@pytest.mark.parametrize("password", [True, False], ids=["runtime", "public"])
def test_link_preserves_safe_values_with_schema_annotations(tmp_path: Path, referenced: bool, password: bool) -> None:
    """Keep a runtime password reference or a literal supplied to a public parameter.

    Args:
        tmp_path: Temporary parent for the generated client.
        referenced: True to reference a reusable parameter or False to inline it.
        password: True for a runtime password or False for a public literal.
    """
    # Both forms carry the same nested name and location annotations.
    value = "$request.query.z-last" if password else "active"
    source = annotated_parameter_source(value, referenced=referenced, password=password)
    expected = json.loads(source)

    published = published_definition(tmp_path, source)

    # The parameter and Link must survive together.
    assert published == expected, "Generation changed a public Link or its parameter schema."


@pytest.mark.parametrize("label", ["tenant", "tenantId", "tenant_number"])
def test_tenant_description_omits_samples_and_keeps_public_help(tmp_path: Path, label: str) -> None:
    """Remove tenant samples throughout the project while retaining useful documentation.

    Args:
        tmp_path: Temporary parent for the generated client.
        label: Tenant field label preceding the sample.
    """
    # A neighboring public description mentions tenants without naming a specific tenant.
    definition = record_definition()
    sample = "opaque-q2Z"
    help_text = "Return the current tenant record."
    definition["info"]["description"] = f"{label}: {sample}"
    definition["paths"]["/record"]["get"]["description"] = help_text

    published = published_definition(tmp_path, json.dumps(definition))

    # Check the SDK and supporting files as well as the published description.
    assert_project_excludes_samples(tmp_path / "client", (sample.encode(),))
    description = published["paths"]["/record"]["get"]["description"]
    assert description == help_text, "Generation removed public tenant documentation."


@pytest.mark.parametrize("location", ["server", "tokenUrl"])
def test_encoded_private_executable_url_stops_generation(tmp_path: Path, location: str) -> None:
    """Reject a server or OAuth endpoint containing an encoded private identifier.

    Args:
        tmp_path: Temporary parent for the requested client.
        location: Server URL or OAuth tokenUrl.
    """
    # Escape every byte so raw text inspection cannot identify a long hexadecimal run.
    account = "c13dce65efde49fc87c2f9b00294fe0e"
    escaped_bytes = (f"%{byte:02X}" for byte in account.encode())
    segment = "".join(escaped_bytes)
    source = executable_url_source(location, f"https://example.test/{segment}")

    assert_private_input_rejected(tmp_path, source, account, segment)


def executable_url_source(location: str, url: str) -> str:
    """Return OpenAPI JSON with a server or OAuth endpoint.

    Args:
        location: Server for a base URL or tokenUrl for an OAuth endpoint.
        url: Absolute URL, optionally containing a server region placeholder.
    """
    # Both URLs direct requests even without any supplied authentication data.
    definition = record_definition()
    if location == "server":
        server = {"url": url}
        if "{region}" in url:
            server["variables"] = {"region": {"default": "west"}}
        definition["servers"] = [server]
    else:
        components = oauth_components({})
        components["securitySchemes"]["auth"]["flows"]["clientCredentials"]["tokenUrl"] = url
        definition["components"] = components
    return json.dumps(definition)


@pytest.mark.parametrize(
    "prefix",
    ["/password:", "/accountId:", "/tenantId:", "?state=accountId:", "?state=password%3A", "/prefix.password:", "/api%20key:"],
)
def test_private_label_in_oauth_endpoint_stops_generation(tmp_path: Path, prefix: str) -> None:
    """Reject a private label followed by a stored value in an OAuth token URL.

    Args:
        tmp_path: Temporary parent for the requested project.
        prefix: Path or query suffix ending in a private label and a literal or encoded colon.
    """
    # A label can introduce a private value inside a path segment or a query value.
    sample = "synthetic"
    source = executable_url_source("tokenUrl", f"https://example.test/oauth{prefix}{sample}")

    assert_private_input_rejected(tmp_path, source, sample)


@pytest.mark.parametrize(
    ("location", "url"),
    [
        ("server", "https://example.test/%76ersion"),
        ("tokenUrl", "https://example.test/%74oken"),
        ("server", "https://example.test/{region}/records"),
        ("tokenUrl", "https://example.test/record:search"),
        ("tokenUrl", "https://example.test/oauth?state=record:search"),
        ("tokenUrl", "https://example.test:8443/oauth/token"),
    ],
)
def test_public_executable_url_preserves_its_spelling(tmp_path: Path, location: str, url: str) -> None:
    """Keep original percent escapes and valid runtime server variables.

    Args:
        tmp_path: Temporary parent for the generated client.
        location: Server URL or OAuth tokenUrl.
        url: Public endpoint with encoded text, a region variable, a named action or an explicit port.
    """
    # URL inspection must leave safe templates and escapes intact.
    source = executable_url_source(location, url)
    expected = json.loads(source)

    published = published_definition(tmp_path, source)

    # Include variable defaults and OAuth configuration in the comparison.
    assert published == expected, "Generation changed a public endpoint URL or its variables."


@pytest.mark.parametrize("location", ["route", "callback"])
@pytest.mark.parametrize("label", ["accountId", "password"])
@pytest.mark.parametrize("separator", [":", "%3A"], ids=["literal", "encoded"])
def test_private_colon_label_in_url_key_stops_generation(tmp_path: Path, location: str, label: str, separator: str) -> None:
    """Reject private samples embedded in route and callback keys.

    Args:
        tmp_path: Temporary parent for the requested project.
        location: Operation route or callback URL.
        label: Account identifier or password label preceding the sample.
        separator: Literal or percent-encoded colon.
    """
    # Only the last path segment contains a stored value.
    sample = "opaque-q2Z"
    segment = f"{label}{separator}{sample}"
    if location == "callback":
        source = notification_source("callbacks", segment)
    else:
        definition = record_definition()
        paths = definition["paths"]
        paths[f"/records/{segment}"] = paths.pop("/record")
        source = json.dumps(definition)

    assert_private_input_rejected(tmp_path, source, sample)


@pytest.mark.parametrize("separator", [":", "%3A"], ids=["literal", "encoded"])
def test_colon_label_keeps_a_declared_path_parameter(tmp_path: Path, separator: str) -> None:
    """Publish a labeled placeholder when a required parameter supplies the entire value.

    Args:
        tmp_path: Temporary parent for the generated project.
        separator: Literal or percent-encoded colon.
    """
    # The same credential label can be used without capturing any credential.
    source = record_with_token_parameter("/records/password" + separator + "{token}")
    expected = json.loads(source)

    published = published_definition(tmp_path, source)

    # Both the exact route and the parameter declaration determine how callers supply the token.
    assert published == expected, "Generation changed the labeled path template or its parameter."


@pytest.mark.parametrize(
    "segment",
    [
        "record:search",
        "accountId:{$request.query.z-last}",
        "password%3A{$request.query.z-last}",
        "{$request.body#/nested/accountId:status}",
        "accountId:{$request.body#/nested/accountId:status}",
    ],
)
def test_callback_preserves_public_actions_and_complete_labeled_expressions(tmp_path: Path, segment: str) -> None:
    """Keep public actions and labeled callback values supplied entirely at runtime.

    Args:
        tmp_path: Temporary parent for the generated project.
        segment: Public action or complete runtime expression with an optional private label.
    """
    # A colon inside a JSON pointer belongs to the property name, not a stored value.
    source = notification_source("callbacks", segment)
    expected = json.loads(source)

    published = published_definition(tmp_path, source)

    # Changing percent escapes or expression spelling can change the receiving address.
    assert published == expected, "Generation rewrote the callback action or runtime expression."


@pytest.mark.parametrize("keyword", ["required", "dependentRequired", "dependencies"])
def test_public_required_property_name_survives_generation(tmp_path: Path, keyword: str) -> None:
    """Preserve a public property name containing a colon wherever it is required.

    Args:
        tmp_path: Temporary parent for the generated project.
        keyword: Unconditional required list, dependentRequired entry, or legacy dependencies list.
    """
    # The required name must agree exactly with the declared property.
    source = required_property_source(keyword, "record:status", declare=True)
    expected = json.loads(source)

    published = published_definition(tmp_path, source)

    # Check the property declaration and its requirement together.
    assert published == expected, "Generation changed the public property or its required spelling."


def required_property_source(keyword: str, name: str, *, declare: bool) -> str:
    """Return OpenAPI 3.1 JSON requiring a response property by its wire name.

    Args:
        keyword: Use required for all objects or a dependency list when mode is present.
        name: Sole member of the property name list.
        declare: True to include the name in properties or False to allow it as an additional property.
    """
    # Undeclared additional properties isolate the name list from the named schema map.
    properties = {"mode": {"type": "string"}}
    if declare:
        properties[name] = {"type": "string"}
    requirement = [name] if keyword == "required" else {"mode": [name]}
    return response_property_source("details", {"type": "object", "properties": properties, keyword: requirement})


@pytest.mark.parametrize("keyword", ["required", "dependentRequired", "dependencies"])
def test_private_required_property_name_stops_generation(tmp_path: Path, keyword: str) -> None:
    """Reject a recognizable identifier found only in a list of required property names.

    Args:
        tmp_path: Temporary parent for the requested project.
        keyword: Unconditional required list, dependentRequired entry, or legacy dependencies list.
    """
    # The identifier occurs only in the list, so the properties map cannot trigger rejection.
    account = "c13dce65efde49fc87c2f9b00294fe0e"
    source = required_property_source(keyword, account, declare=False)

    assert_private_input_rejected(tmp_path, source, account)


@pytest.mark.parametrize("keyword", ["required", "dependentRequired", "dependencies"])
@pytest.mark.parametrize("nested", [False, True], ids=["direct", "nested-schema"])
@pytest.mark.parametrize("structured", [False, True], ids=["password-label", "identifier-object"])
def test_opaque_annotation_cannot_hide_private_data_in_a_requirement_list(tmp_path: Path, keyword: str, nested: bool, structured: bool) -> None:
    """Reject private annotation data even when its keys resemble JSON Schema requirements.

    Args:
        tmp_path: Temporary parent for the requested project.
        keyword: A required list or a dependentRequired or dependencies map inside the annotation.
        nested: True to wrap the requirement in an additional schema key.
        structured: True for an object containing an identifier or False for a labeled password.
    """
    # An unknown annotation can hold arbitrary data, including objects in a list named required.
    sample = "c13dce65efde49fc87c2f9b00294fe0e" if structured else "synthetic"
    entries = [{"sample": sample}] if structured else [f"password:{sample}"]
    requirement = {keyword: entries if keyword == "required" else {"mode": entries}}

    # An embedded schema key cannot turn annotation data into public property names.
    annotation = {"schema": requirement} if nested else requirement
    source = response_property_source("details", {"type": "string", "customAnnotation": annotation})

    assert_private_input_rejected(tmp_path, source, sample)


@pytest.mark.parametrize("keyword", ["url", "default", "enum"])
def test_opaque_annotation_retains_url_and_record_privacy_checks(tmp_path: Path, keyword: str) -> None:
    """Reject encoded private URLs and populated records inside a custom schema annotation.

    Args:
        tmp_path: Temporary parent for the requested project.
        keyword: URL field, default record or enum of records inside the annotation.
    """
    # The sample alone has no identifying format outside its URL or record context.
    sample = "synthetic"
    record = {"status": sample}
    values = {"url": f"https://example.test/accountId%3A{sample}", "default": record, "enum": [record]}
    annotation = {keyword: values[keyword]}
    source = response_property_source("details", {"type": "string", "customConstraint": annotation})

    # Populated defaults and enum entries have their own record-specific diagnostic.
    reason = "private" if keyword == "url" else "record values"
    assert_private_input_rejected(tmp_path, source, sample, reason_fragment=reason)


@pytest.mark.parametrize("keyword", ["properties", "parameters"])
def test_opaque_annotation_keeps_public_named_entries(tmp_path: Path, keyword: str) -> None:
    """Preserve public names in an annotation without treating its values as schemas.

    Args:
        tmp_path: Temporary parent for the generated client.
        keyword: Map name inside the custom annotation.
    """
    # Here example and x-status name entries in a map, so neither should be removed as metadata.
    annotation = {keyword: {"example": "Public label", "x-status": "active"}}
    source = response_property_source("details", {"type": "string", "customConstraint": annotation})
    expected = json.loads(source)

    published = published_definition(tmp_path, source)

    assert published == expected, "Generation changed the public annotation's names or values."


@pytest.mark.parametrize("keyword", ["anyOf", "oneOf"])
@pytest.mark.parametrize("scenario", ["separate", "range", "public"])
def test_numeric_alternatives_preserve_safe_ranges(tmp_path: Path, keyword: str, scenario: str) -> None:
    """Keep distinct alternatives independent and allow public or multivalue bounds.

    Args:
        tmp_path: Temporary parent for the generated client.
        keyword: anyOf or oneOf for the alternative bounds.
        scenario: Separate branches, a multivalue account range or a fixed public page size.
    """
    # Combining limits from mutually alternative branches would invent a singleton.
    constraints = {
        "separate": {keyword: [{"minimum": 25}, {"maximum": 25}]},
        "range": {"minimum": 24, keyword: [{"maximum": 25}]},
        "public": {"minimum": 25, keyword: [{"maximum": 25}]},
    }
    field = "pageSize" if scenario == "public" else "accountId"
    source = response_property_source(field, {"type": "integer", **constraints[scenario]})
    expected = json.loads(source)

    published = published_definition(tmp_path, source)

    # The exact branches determine which numbers callers may send.
    assert published == expected, "Generation changed safe bounds or combined separate alternatives."


def test_dynamic_reference_stops_generation_without_exposing_a_default(tmp_path: Path) -> None:
    """Reject an unsupported dynamic reference before publishing its inherited credential.

    Args:
        tmp_path: Temporary parent for the requested project.
    """
    # The password format exists only on the dynamic target.
    sample = "opaque-t9Z"
    pointer = "#/components/schemas/SecretValue"
    source = response_property_source("details", {"type": "string", "$dynamicRef": pointer, "default": sample})
    definition = json.loads(source)
    definition["components"] = {"schemas": {"SecretValue": {"type": "string", "format": "password"}}}

    assert_private_input_rejected(tmp_path, json.dumps(definition), sample, pointer, reason_fragment="dynamic")


@pytest.mark.parametrize("location", ["schema", "direct", "properties", "parameters"])
def test_private_annotation_field_stops_generation(tmp_path: Path, location: str) -> None:
    """Reject a stored credential recognized solely by its annotation field name.

    Args:
        tmp_path: Temporary parent for the requested project.
        location: Schema keyword, direct annotation entry or nested properties or parameters name map.
    """
    # The string contains no recognizable private identifier on its own.
    sample = "opaque-t9Z"
    entry = {"session_token": sample}
    schema = {"type": "string"}
    if location == "schema":
        schema.update(entry)
    else:
        schema["customAnnotation"] = entry if location == "direct" else {location: entry}
    source = response_property_source("details", schema)

    assert_private_input_rejected(tmp_path, source, sample)


@pytest.mark.parametrize("array", [False, True], ids=["object", "array-of-objects"])
def test_credential_annotation_object_stops_generation(tmp_path: Path, array: bool) -> None:
    """Reject a credential stored under a neutral child name inside annotation data.

    Args:
        tmp_path: Temporary parent for the requested project.
        array: True to wrap the credential object in an array or False to supply it directly.
    """
    # Only the enclosing field identifies the stored value as a credential.
    sample = "opaque-t9Z"
    entry = {"value": sample}
    annotation = {"session_token": [entry] if array else entry}
    source = response_property_source("details", {"type": "string", "customAnnotation": annotation})

    assert_private_input_rejected(tmp_path, source, sample)


def test_public_annotation_and_real_credential_schema_survive_generation(tmp_path: Path) -> None:
    """Keep a public annotation beside a credential field declaration without a stored value.

    Args:
        tmp_path: Temporary parent for the generated client.
    """
    # A schema declares a field type, while the neighboring annotation contains public data.
    annotation = {"status": "active", "account": {"status": "active"}}
    schema = {"type": "object", "properties": {"session_token": {"type": "string"}}, "customAnnotation": annotation}
    source = response_property_source("details", schema)
    expected = json.loads(source)

    published = published_definition(tmp_path, source)

    # Preserve both the type and the public annotation.
    assert published == expected, "Generation changed the declared token or public annotation."


def test_local_reference_preserves_a_colon_property_name() -> None:
    """Keep the exact name of a public property in a local schema reference."""
    # The SDK cannot render this nested property pointer, so check the validated definition.
    source = property_reference_source("record:status", annotation=False)
    expected = json.loads(source)

    prepared = package_openapi(source)

    # Both the target and pointer must retain their original spelling.
    assert prepared == expected, "Preparation changed a local pointer to a public property."


def property_reference_source(name: str, *, annotation: bool) -> str:
    """Return OpenAPI JSON referring to one property of a local component.

    Args:
        name: Unescaped property name without slashes or tildes.
        annotation: True to place the pointer inside custom data or False to reference the schema directly.
    """
    # Keep a real target even in annotation cases to avoid unrelated reference failures.
    reference = {"$ref": f"#/components/schemas/Details/properties/{name}"}
    schema = {"type": "string", "customAnnotation": reference} if annotation else reference
    definition = json.loads(response_property_source("state", schema))
    target = {"type": "object", "properties": {name: {"type": "string"}}}
    definition["components"] = {"schemas": {"Details": target}}
    return json.dumps(definition)


@pytest.mark.parametrize("annotation", [False, True], ids=["identifier", "opaque-label"])
def test_private_reference_data_stops_generation(tmp_path: Path, annotation: bool) -> None:
    """Reject an identifying property pointer or a private label inside opaque data.

    Args:
        tmp_path: Temporary parent for the requested project.
        annotation: True for labeled annotation data or False for an identifying schema pointer.
    """
    # Only a genuine schema pointer can use the public colon property exemption.
    name = "record:status" if annotation else "c13dce65efde49fc87c2f9b00294fe0e"
    source = property_reference_source(name, annotation=annotation)

    assert_private_input_rejected(tmp_path, source, name)


def test_encoded_private_schema_identifier_stops_generation(tmp_path: Path) -> None:
    """Reject a percent-encoded account identifier in an OpenAPI 3.1 schema URI.

    Args:
        tmp_path: Temporary parent for the requested project.
    """
    # The original URI contains no uninterrupted run of hexadecimal identifier digits.
    account = "c13dce65efde49fc87c2f9b00294fe0e"
    escaped_bytes = (f"%{byte:02X}" for byte in account.encode())
    segment = "".join(escaped_bytes)
    source = response_property_source("details", {"type": "string", "$id": f"https://example.test/{segment}"})

    assert_private_input_rejected(tmp_path, source, account, segment)


def test_public_schema_identifier_keeps_its_uri_spelling(tmp_path: Path) -> None:
    """Publish a schema URI with a public action and original percent escapes intact.

    Args:
        tmp_path: Temporary parent for the generated project.
    """
    # A schema identifier supplies the base URI for resolving relative references.
    identifier = "https://example.test/%76ersion/record:search"
    source = response_property_source("details", {"type": "string", "$id": identifier})
    expected = json.loads(source)

    published = published_definition(tmp_path, source)

    # Rewriting the identifier could change how consumers resolve references.
    assert published == expected, "Generation removed or rewrote the public schema URI."


def test_annotation_key_resembling_a_schema_identifier_keeps_literal_checks(tmp_path: Path) -> None:
    """Reject a labeled record sample under an opaque annotation key named $id.

    Args:
        tmp_path: Temporary parent for the requested project.
    """
    # A custom annotation does not define a new schema resource.
    sample = "opaque-q2Z"
    annotation = {"$id": f"record:{sample}"}
    source = response_property_source("details", {"type": "string", "customAnnotation": annotation})

    assert_private_input_rejected(tmp_path, source, sample)


@pytest.mark.parametrize("source_keyword", ["default", "enum"])
@pytest.mark.parametrize("location", ["document", "inline-link", "component-link"])
def test_encoded_private_server_variable_stops_generation(tmp_path: Path, source_keyword: str, location: str) -> None:
    """Reject a private identifier supplied by a server URL variable.

    Args:
        tmp_path: Temporary parent for the requested project.
        source_keyword: Use the default alone or a nondefault enum choice for the private value.
        location: Document server, inline response Link or reusable component Link.
    """
    # Only resolving the region value puts the encoded identifier in the URL.
    account = "c13dce65efde49fc87c2f9b00294fe0e"
    escaped_bytes = (f"%{byte:02X}" for byte in account.encode())
    segment = "".join(escaped_bytes)
    variable = {"default": segment} if source_keyword == "default" else {"default": "west", "enum": ["west", segment]}
    server = {"url": "https://example.test/{region}", "variables": {"region": variable}}
    definition = record_with_server(location, server)

    assert_private_input_rejected(tmp_path, json.dumps(definition), account, segment)


def record_with_server(location: str, server: dict[str, JSONValue]) -> dict[str, JSONValue]:
    """Return a record definition with the supplied server at the requested location.

    Args:
        location: Use document for the global list, inline-link for a response Link or component-link for a reusable Link.
        server: OpenAPI Server Object with a URL template and its variables.
    """
    # The document declares a list of servers while a Link overrides just one.
    if location == "document":
        definition = record_definition()
        definition["servers"] = [server]
        return definition

    # Use a runtime parameter so the server is the only possible source of private literals.
    reusable = location == "component-link"
    definition = json.loads(token_link_source("$request.query.session_token", reusable=reusable))
    if reusable:
        link = definition["components"]["links"]["NextRecord"]
    else:
        link = definition["paths"]["/record"]["get"]["responses"]["200"]["links"]["next"]
    link["server"] = server
    return definition


@pytest.mark.parametrize("location", ["document", "inline-link", "component-link"])
def test_public_server_variables_keep_host_and_path_choices(tmp_path: Path, location: str) -> None:
    """Keep the template, defaults and original spelling of safe host and path choices.

    Args:
        tmp_path: Temporary parent for the generated client.
        location: Document server, inline response Link or reusable component Link.
    """
    # A public path choice may contain percent escapes or a named action.
    variables = {
        "region": {"default": "west", "enum": ["west", "east"]},
        "route": {"default": "%76ersion", "enum": ["%76ersion", "record:search"]},
    }
    server = {"url": "https://{region}.example.test/{route}", "variables": variables}
    definition = record_with_server(location, server)

    published = published_definition(tmp_path, json.dumps(definition))

    # URL inspection must leave the selectable values available to callers.
    assert published == definition, "Generation changed the server template or its public variable choices."


def test_serialized_record_in_server_variable_stops_generation(tmp_path: Path) -> None:
    """Reject a JSON record stored as a server variable default without echoing the sample.

    Args:
        tmp_path: Temporary parent for the requested project.
    """
    # Only the serialized object identifies the otherwise ordinary value as a record.
    sample = "opaque-q2Z"
    variable = {"default": json.dumps({"status": sample})}
    server = {"url": "https://example.test/{region}", "variables": {"region": variable}}
    definition = record_with_server("document", server)

    assert_private_input_rejected(tmp_path, json.dumps(definition), sample)
