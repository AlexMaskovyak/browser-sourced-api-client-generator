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


@pytest.mark.parametrize("expression", ["$url", "$method", "$statusCode"])
def test_runtime_link_values_survive_on_a_private_parameter(tmp_path: Path, expression: str) -> None:
    """Keep an exact OpenAPI runtime reference even when it supplies a private parameter.

    Args:
        tmp_path: Temporary parent for the generated client.
        expression: Runtime URL, method or response status expression.
    """
    # Runtime expressions carry no recorded account data.
    source = token_link_source(expression)
    expected = json.loads(source)

    published = published_definition(tmp_path, source)

    # The runtime reference must stay attached to the declared parameter.
    assert published == expected, "Generation altered the token parameter or its runtime expression."


def token_link_source(value: str) -> str:
    """Return OpenAPI JSON with a link supplying a declared session_token parameter.

    Args:
        value: Exact link value, including any text around a runtime expression.
    """
    # Point the response link back to the same lookup with the next token.
    definition = record_definition()
    operation = definition["paths"]["/record"]["get"]
    operation["parameters"][0]["name"] = "session_token"
    link = {"operationId": "get_record", "parameters": {"session_token": value}}
    operation["responses"]["200"]["links"] = {"next": link}
    return json.dumps(definition)


@pytest.mark.parametrize("expression", ["$url", "$method", "$statusCode"])
@pytest.mark.parametrize("prefix", [True, False], ids=["prefix", "suffix"])
def test_link_text_around_a_runtime_expression_stops_generation(tmp_path: Path, expression: str, prefix: bool) -> None:
    """Reject private parameter values that only partly match a runtime expression.

    Args:
        tmp_path: Temporary parent for the requested project.
        expression: Runtime URL, method or response status expression.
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
        pattern: Expression containing a synthetic credential assignment, email address or UUID.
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
