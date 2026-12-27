"""Check OpenAPI privacy rules where a keyword's meaning depends on its surrounding object."""

import importlib
import json
from pathlib import Path

import pytest

from tests.support.package_privacy import assert_excludes_samples, assert_project_excludes_samples, record_definition
from website_client.browser import BrowserError
from website_client.discovery_manifest.wire_format import JSONValue
from website_client.generation import generate_openapi_client
from website_client.package_privacy import package_openapi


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


def assert_private_input_rejected(directory: Path, source: str, sample: str, encoded_sample: str | None = None) -> None:
    """Require a privacy rejection with no published project or sample in the exception.

    Args:
        directory: Temporary parent without a client subdirectory.
        source: Valid OpenAPI JSON containing private request data.
        sample: Synthetic value that must stay out of the diagnostic.
        encoded_sample: Alternate URL spelling to exclude, absent by default.
    """
    # Exercise the same publication boundary for all executable inputs.
    output = directory / "client"
    with pytest.raises(BrowserError) as rejection:
        generate_openapi_client(output, "record-client", source)

    # A backend error alone does not prove that the privacy check ran.
    reason = str(rejection.value)
    samples = (sample.encode(), encoded_sample.encode()) if encoded_sample else (sample.encode(),)
    assert_excludes_samples(reason.encode(), samples, "OpenAPI rejection")
    privacy_error = "private" in reason.lower()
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


@pytest.mark.parametrize(
    "path",
    ["/records/%63urrent", "/record:search", "/tokens", "/query/filter=active"],
    ids=["encoded-segment", "public-action", "token-collection", "public-filter"],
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
