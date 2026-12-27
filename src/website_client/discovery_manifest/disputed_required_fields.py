"""Compare explicit field requirements at matching OpenAPI schema locations."""

import json
import re
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from typing import NamedTuple, TypeVar

from ..browser import BrowserError
from ..definitions import openapi_document
from .records import Artifact, Kind

# A schema map contains user-defined names. A schema keyword contains schemas directly.
SCHEMA_MAPS = frozenset({"properties", "patternProperties", "$defs", "definitions", "dependentSchemas"})
UNORDERED_COMPOSITIONS = frozenset({"allOf", "anyOf", "oneOf"})
SCHEMA_KEYWORDS = frozenset(
    {
        "items",
        "prefixItems",
        "not",
        "if",
        "then",
        "else",
        "additionalProperties",
        "contains",
        "contentSchema",
        "propertyNames",
        "unevaluatedItems",
        "unevaluatedProperties",
    }
)
# Only follow OpenAPI locations that can lead to Schema Objects. Links,
# examples, and other literal data do not have a path into these contexts.
OBJECT_CHILDREN = {
    "document": {"paths": "paths", "webhooks": "named_path_items", "components": "components"},
    "components": {
        "schemas": "schema_map",
        "parameters": "parameters",
        "headers": "parameters",
        "requestBodies": "request_bodies",
        "responses": "named_responses",
        "callbacks": "callbacks",
        "pathItems": "named_path_items",
    },
    "path_item": {
        "get": "operation",
        "put": "operation",
        "post": "operation",
        "delete": "operation",
        "options": "operation",
        "head": "operation",
        "patch": "operation",
        "trace": "operation",
        "parameters": "parameter_list",
    },
    "operation": {"parameters": "parameter_list", "requestBody": "request_body", "responses": "responses", "callbacks": "callbacks"},
    "parameter": {"schema": "schema", "content": "content"},
    "request_body": {"content": "content"},
    "response": {"content": "content", "headers": "http_headers"},
    "media_type": {"schema": "schema", "encoding": "encodings"},
    "encoding": {"headers": "http_headers"},
}
MAP_CHILDREN = {
    "paths": "path_item",
    "named_path_items": "path_item",
    "parameters": "parameter",
    "request_bodies": "request_body",
    "responses": "response",
    "named_responses": "response",
    "callbacks": "callback",
    "callback": "path_item",
    "content": "media_type",
    "encodings": "encoding",
}
EXTENSIBLE_MAPS = frozenset({"paths", "responses", "callback"})
REFERENCE_CONTEXTS = frozenset({"parameter", "request_body", "response", "callback"})
FIELD_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,127}")


class ParameterIdentity(NamedTuple):
    """Identify an inline parameter by its request location and comparison name."""

    location: str
    name: str


_Name = TypeVar("_Name", str, ParameterIdentity)


class _SchemaDialects(NamedTuple):
    """Record which compared documents apply Schema Object keywords alongside a reference."""

    existing_applies_siblings: bool
    candidate_applies_siblings: bool


def disputed_fields(existing: Artifact, candidate: Artifact) -> tuple[str, ...]:
    """Return sorted names of properties required by only one definition.

    Identical, invalid or incomparable documents yield no names. The caller
    still rejects the conflict if neither definition takes precedence.

    Args:
        existing: Definition initially selected for a service.
        candidate: Competing definition for the same service.
    """
    # Only competing OpenAPI definitions can explain a field disagreement.
    both_openapi = existing.kind is Kind.OPENAPI and candidate.kind is Kind.OPENAPI
    if not both_openapi:
        return ()
    if existing.sha256 == candidate.sha256:
        return ()

    # A diagnostic failure must never change the schema selection decision.
    try:
        existing_document = openapi_document(existing.content)
        candidate_document = openapi_document(candidate.content)
        dialects = _SchemaDialects(
            existing_applies_siblings=existing_document["openapi"].startswith("3.1."),
            candidate_applies_siblings=candidate_document["openapi"].startswith("3.1."),
        )
        disagreements = _differences(existing_document, candidate_document, dialects=dialects)
        distinct_fields = set(disagreements)
    except (BrowserError, RecursionError):
        return ()

    return tuple(sorted(distinct_fields))


def _differences(existing: object, candidate: object, *, dialects: _SchemaDialects, context: str = "document") -> Iterator[str]:
    """Yield disputed field names at matching locations, skipping sample data.

    Args:
        existing: Node in the selected OpenAPI definition.
        candidate: Node at the same location in the competing definition.
        dialects: Per-document rules for siblings of a schema reference.
        context: OpenAPI container or schema location, starting at the document root by default.
    """
    # Only matching locations can establish a disagreement.
    paired_lists = isinstance(existing, list) and isinstance(candidate, list)
    if paired_lists:
        if context == "parameter_list":
            yield from _parameter_differences(existing, candidate, dialects=dialects)
            return
        if context == "unordered_composition":
            yield from _composition_differences(existing, candidate, dialects=dialects)
            return

        # Tuple schemas such as prefixItems describe positions, so their order matters.
        for existing_item, candidate_item in zip(existing, candidate):
            yield from _differences(existing_item, candidate_item, dialects=dialects, context=context)
        return
    paired_mappings = isinstance(existing, dict) and isinstance(candidate, dict)
    if not paired_mappings:
        return

    # Header names follow HTTP casing rules. Other maps keep the original names.
    if context == "http_headers":
        yield from _header_differences(existing, candidate, dialects=dialects)
        return

    # Reference Object siblings may contain arbitrary data accepted by validators.
    prior_is_reference = _reference_only(existing, context, dialects.existing_applies_siblings)
    next_is_reference = _reference_only(candidate, context, dialects.candidate_applies_siblings)
    either_is_reference = prior_is_reference or next_is_reference
    if either_is_reference:
        return

    # Compare requirements only inside actual schema locations, never in example data.
    if context == "schema":
        yield from _disputed_properties(existing, candidate)
    shared_keys = existing.keys() & candidate.keys()
    for key in shared_keys:
        child_context = _child_context(context, key)
        if child_context is not None:
            yield from _differences(existing[key], candidate[key], dialects=dialects, context=child_context)


def _parameter_differences(existing: list[object], candidate: list[object], *, dialects: _SchemaDialects) -> Iterator[str]:
    """Yield schema differences for inline parameters with the same location and name.

    Args:
        existing: Parameters in the selected path item or operation.
        candidate: Parameters in the same path item or operation in the competing definition.
        dialects: Per-document rules for siblings of schema references.
    """
    # Reordering is immaterial, and ambiguous names cannot establish a dispute.
    existing_names = _named_parameters(existing)
    candidate_names = _named_parameters(candidate)
    existing_parameters = _unique_declarations(existing_names)
    candidate_parameters = _unique_declarations(candidate_names)
    shared_parameters = existing_parameters.keys() & candidate_parameters.keys()
    for identity in shared_parameters:
        yield from _differences(existing_parameters[identity], candidate_parameters[identity], dialects=dialects, context="parameter")


def _named_parameters(parameters: list[object]) -> Iterator[tuple[ParameterIdentity, object]]:
    """Yield inline declarations keyed by location and name, folding header case only.

    Args:
        parameters: Validated OpenAPI parameter array, possibly containing references.
    """
    # Compare referenced schemas at their declarations, without following pointers.
    for parameter in parameters:
        inline_parameter = isinstance(parameter, dict) and "$ref" not in parameter
        if not inline_parameter:
            continue
        location = parameter.get("in")
        name = parameter.get("name")
        has_identity = isinstance(location, str) and isinstance(name, str)
        if not has_identity:
            continue
        normalized = _header_name(name) if location == "header" else name
        identity = ParameterIdentity(location=location, name=normalized)
        yield identity, parameter


def _composition_differences(existing: list[object], candidate: list[object], *, dialects: _SchemaDialects) -> Iterator[str]:
    """Compare the sole unmatched branch on either side of an unordered composition.

    Yield no names if branch counts change for a shared key, serialization fails,
    or there is no unique pair left to compare.

    Args:
        existing: Original allOf, anyOf or oneOf branches.
        candidate: Branches from the same composition keyword in a competing schema.
        dialects: Per-document rules for siblings of schema references.
    """
    # Sort object keys for alignment without putting schema contents in diagnostics.
    try:
        existing_groups = _composition_groups(existing)
        candidate_groups = _composition_groups(candidate)
    except (TypeError, ValueError):
        return

    shared_keys = existing_groups.keys() & candidate_groups.keys()
    equal_counts = (len(existing_groups[key]) == len(candidate_groups[key]) for key in shared_keys)
    shared_counts_match = all(equal_counts)
    if not shared_counts_match:
        return

    # Identical branches have no dispute. Multiple remaining candidates have no reliable pairing.
    existing_only = existing_groups.keys() - candidate_groups.keys()
    candidate_only = candidate_groups.keys() - existing_groups.keys()
    has_one_key_on_each_side = len(existing_only) == 1 and len(candidate_only) == 1
    if not has_one_key_on_each_side:
        return

    (existing_key,) = existing_only
    (candidate_key,) = candidate_only
    existing_branches = existing_groups[existing_key]
    candidate_branches = candidate_groups[candidate_key]
    has_single_pair = len(existing_branches) == 1 and len(candidate_branches) == 1
    if has_single_pair:
        (existing_branch,) = existing_branches
        (candidate_branch,) = candidate_branches
        yield from _differences(existing_branch, candidate_branch, dialects=dialects, context="schema")


def _composition_groups(branches: list[object]) -> dict[str, list[object]]:
    """Group schema branches by canonical JSON while preserving their occurrence counts.

    Args:
        branches: JSON-compatible Schema Objects or boolean schemas. Unsupported input raises a serialization error.
    """
    groups: dict[str, list[object]] = defaultdict(list)
    for branch in branches:
        key = json.dumps(branch, sort_keys=True, allow_nan=False)
        groups[key].append(branch)
    return groups


def _header_differences(existing: Mapping[object, object], candidate: Mapping[object, object], *, dialects: _SchemaDialects) -> Iterator[str]:
    """Yield schema disputes for headers that identify one declaration in each document.

    Args:
        existing: Response or encoding header map in the selected definition.
        candidate: Header map at the same location in the competing definition.
        dialects: Per-document rules for siblings of schema references.
    """
    # Both sides need a single declaration before their schemas can be compared.
    existing_names = _named_headers(existing)
    candidate_names = _named_headers(candidate)
    existing_headers = _unique_declarations(existing_names)
    candidate_headers = _unique_declarations(candidate_names)
    common_names = existing_headers.keys() & candidate_headers.keys()
    for name in common_names:
        yield from _differences(existing_headers[name], candidate_headers[name], dialects=dialects, context="parameter")


def _named_headers(headers: Mapping[object, object]) -> Iterator[tuple[str, object]]:
    """Yield declarations with their normalized HTTP header names.

    Args:
        headers: Header names and definitions within a response or encoding.
    """
    for name, declaration in headers.items():
        if isinstance(name, str):
            yield _header_name(name), declaration


def _header_name(name: str) -> str:
    """Fold ASCII HTTP header names while preserving any other spelling.

    Args:
        name: Header name accepted by the document validator.
    """
    return name.lower() if name.isascii() else name


def _unique_declarations(declarations: Iterable[tuple[_Name, object]]) -> dict[_Name, object]:
    """Index declarations by identity and omit every ambiguous name.

    Args:
        declarations: Pairs of normalized identities and their declaration objects.
    """
    # Never choose between declarations that normalize to the same identity.
    groups: dict[_Name, list[object]] = defaultdict(list)
    for name, declaration in declarations:
        groups[name].append(declaration)

    unique = {}
    for name, matches in groups.items():
        if len(matches) == 1:
            (declaration,) = matches
            unique[name] = declaration
    return unique


def _reference_only(
    node: Mapping[str, object],
    context: str,
    applies_schema_siblings: bool,
    *,
    reference_contexts: frozenset[str] = REFERENCE_CONTEXTS,
) -> bool:
    """Return whether a reference replaces the object and its schema-bearing sibling fields.

    Args:
        node: Validated OpenAPI object at the current location.
        context: Expected type of the object before checking for a reference.
        applies_schema_siblings: Whether a Schema Object applies keywords alongside a reference.
        reference_contexts: Object contexts where a reference replaces ordinary fields, default REFERENCE_CONTEXTS.
    """
    if "$ref" not in node:
        return False
    if context == "schema":
        return not applies_schema_siblings
    return context in reference_contexts


def _child_context(
    context: str,
    key: object,
    *,
    schema_maps: frozenset[str] = SCHEMA_MAPS,
    schema_keywords: frozenset[str] = SCHEMA_KEYWORDS,
    unordered_compositions: frozenset[str] = UNORDERED_COMPOSITIONS,
    object_children: Mapping[str, Mapping[str, str]] = OBJECT_CHILDREN,
    map_children: Mapping[str, str] = MAP_CHILDREN,
    extensible_maps: frozenset[str] = EXTENSIBLE_MAPS,
) -> str | None:
    """Return the next comparison context or None for sample data, extensions and unrelated keywords.

    Args:
        context: Parent OpenAPI container, schema or map of named schemas.
        key: Child key from either JSON or YAML.
        schema_maps: Keywords introducing named schemas, default SCHEMA_MAPS.
        schema_keywords: Schema keywords containing schemas or ordered schema arrays, default SCHEMA_KEYWORDS.
        unordered_compositions: Keywords whose schema branches have no positional identity, default UNORDERED_COMPOSITIONS.
        object_children: Allowed child keys for fixed OpenAPI objects, default OBJECT_CHILDREN.
        map_children: Child context for each named OpenAPI map, default MAP_CHILDREN.
        extensible_maps: Maps where x-prefixed keys are metadata, default EXTENSIBLE_MAPS.
    """
    # Property names are data model identifiers even when they resemble reserved keywords.
    if context == "schema_map":
        return "schema"
    if not isinstance(key, str):
        return None
    is_extension = context in extensible_maps and key.startswith("x-")
    if is_extension:
        return None

    # Schema keywords are meaningful only inside a Schema Object.
    if context == "schema":
        if key in unordered_compositions:
            return "unordered_composition"
        if key in schema_maps:
            return "schema_map"
        return "schema" if key in schema_keywords else None

    # A named map supplies names, while a fixed object supplies declared fields.
    map_context = map_children.get(context)
    if map_context is not None:
        return map_context
    allowed_fields = object_children.get(context, {})
    return allowed_fields.get(key)


def _disputed_properties(existing: dict[str, object], candidate: dict[str, object], *, field_name: re.Pattern[str] = FIELD_NAME) -> Iterator[str]:
    """Yield safe field names required by exactly one of two schemas, even without properties.

    Args:
        existing: Original schema at a known schema location.
        candidate: Competing schema at the same location.
        field_name: Allowed diagnostic name pattern, default FIELD_NAME.
    """
    # JSON Schema permits a required list without type or property declarations.
    existing_required = _required_names(existing)
    candidate_required = _required_names(candidate)
    disputed = existing_required ^ candidate_required
    safe_names = (name for name in disputed if field_name.fullmatch(name))
    yield from safe_names


def _required_names(schema: dict[str, object]) -> set[str]:
    """Return required property names or an empty set for absent or boolean requirements.

    Args:
        schema: OpenAPI node whose required array describes object properties.
    """
    # OpenAPI parameters also have a boolean required keyword.
    names = schema.get("required")
    if not isinstance(names, list):
        return set()
    return {name for name in names if isinstance(name, str)}
