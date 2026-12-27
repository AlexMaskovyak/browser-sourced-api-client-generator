"""Prepare definitions for package publication while keeping the original inputs for hashing."""

import re
from collections.abc import Iterator
from typing import TypeAlias
from urllib.parse import unquote

from graphql import (
    ArgumentNode,
    DirectiveNode,
    DocumentNode,
    InputValueDefinitionNode,
    IntValueNode,
    StringValueNode,
    VariableDefinitionNode,
    Visitor,
    parse,
    print_ast,
    visit,
)
from graphql.language import Node

from .browser import BrowserError
from .definitions import openapi_document
from .discovery_manifest.wire_format import JSONValue
from .private_fields import private_field

Definition: TypeAlias = dict[str, JSONValue]
Parent: TypeAlias = Node | tuple[Node, ...]


def package_openapi(source: str) -> Definition:
    """Return the validated OpenAPI document to share between SDK and documentation generation.

    Args:
        source: Original OpenAPI 3.0 or 3.1 JSON or YAML with bundled references.

    Raises:
        BrowserError: Validation fails or removing private data would change the request.
    """
    # Validate both copies so removing an annotation cannot leave a broken reference.
    original = openapi_document(source)
    prepared = prepare_object(original, original)
    return openapi_document(prepared)


def prepare_object(definition: Definition, root: Definition, field: str = "") -> Definition:
    """Copy an OpenAPI object after rejecting unsafe constraints and dropping sample annotations.

    Args:
        definition: Object whose keys are OpenAPI keywords.
        root: Validated document used for local references.
        field: Wire or component name from the enclosing map. Empty for unnamed objects.
    """
    # A parameter names itself, while a property gets its name from its parent map.
    declared_name = definition.get("name")
    name = declared_name if isinstance(declared_name, str) else field
    carries_private_data = private_field(name) or definition.get("format") in ("password", "email")
    if carries_private_data:
        check_private_constraints(definition, root)

    # A link can carry literal request data outside any parameter schema.
    is_link = "operationRef" in definition or ("operationId" in definition and "responses" not in definition)
    if is_link:
        check_link_inputs(definition)

    # Skip entire examples before inspecting their contents as contract values.
    entries = definition.items()
    retained = ((key, value) for key, value in entries if keep_keyword(key, value))
    result = {}
    for key, value in retained:
        is_request_data = is_link and key in {"parameters", "requestBody"}
        result[key] = value if is_request_data else prepare_keyword(key, value, root)
    return result


def check_private_constraints(schema: Definition, root: Definition) -> None:
    """Raise BrowserError if a private input embeds a default, allowed value or pattern.

    Args:
        schema: Definition for a private name or format.
        root: Original validated definition containing referenced components.
    """
    # A recursive schema can refer back to an object already on this path.
    pending = [schema]
    visited: set[int] = set()
    while pending:
        current = pending.pop()
        identity = id(current)
        if identity in visited:
            continue
        visited.add(identity)

        # Deleting a constraint would change which requests the client accepts.
        constraints = {"default", "const", "enum", "pattern"}.intersection(current)
        if constraints:
            raise BrowserError("Remove private defaults and constraints from the OpenAPI contract before generation.")
        pending.extend(input_schemas(current, root))


def input_schemas(schema: Definition, root: Definition) -> Iterator[Definition]:
    """Yield schemas for the same input, or nothing for a scalar without references.

    Args:
        schema: Current private input or one of its alternatives.
        root: Validated document for resolving bundled references. Invalid pointers raise BrowserError.
    """
    # A referenced or composed schema still controls the same private value.
    reference = schema.get("$ref")
    if isinstance(reference, str):
        yield local_schema(root, reference)

    # Named object properties have independent meanings. prepare_object checks each by name.
    for key in ("schema", "items", "additionalProperties", "not", "if", "then", "else", "contains"):
        child = schema.get(key)
        if isinstance(child, dict):
            yield child

    # Alternatives and media types can each supply a separate constraint.
    for key in ("oneOf", "anyOf", "allOf", "prefixItems", "content", "patternProperties"):
        children = schema.get(key, [])
        candidates = children.values() if isinstance(children, dict) else children
        yield from (item for item in candidates if isinstance(item, dict))


def local_schema(root: Definition, reference: str) -> Definition:
    """Return a bundled schema object or raise BrowserError without printing a broken pointer.

    Args:
        root: Original OpenAPI document.
        reference: Local JSON pointer beginning with #/.
    """
    # Decode the URI fragment before interpreting JSON Pointer's escaped path separators.
    pointer = unquote(reference.removeprefix("#/"))
    segments = pointer.split("/")
    keys = (part.replace("~1", "/").replace("~0", "~") for part in segments)
    target: JSONValue = root
    try:
        for key in keys:
            if isinstance(target, list):
                target = target[int(key)]
            elif isinstance(target, dict):
                target = target[key]
            else:
                raise ValueError
        if isinstance(target, dict):
            return target
    except (IndexError, KeyError, ValueError):
        pass
    raise BrowserError("Check the bundled OpenAPI schema references before generation.")


def check_link_inputs(link: Definition) -> None:
    """Reject stored request data in a response link without printing the value.

    Args:
        link: OpenAPI link whose parameters and request body may use runtime expressions.
    """
    # Link values are data, so names such as example must never trigger annotation removal.
    for key in ("parameters", "requestBody"):
        if key in link:
            check_link_value(link[key])


def check_link_value(value: JSONValue, field: str = "") -> None:
    """Raise BrowserError for private link literals while preserving runtime references.

    Args:
        value: Nested link data or scalar request expression.
        field: Enclosing request name, empty for the top-level payload.
    """
    # Runtime expressions refer to a future exchange and contain no recorded value.
    if isinstance(value, str) and value.startswith(("$request.", "$response.")):
        return
    if private_field(field):
        raise BrowserError("Remove private request values from OpenAPI links before generation.")

    # Check every named input, including records inside arrays.
    if isinstance(value, dict):
        for name, item in value.items():
            check_link_value(item, name)
    elif isinstance(value, list):
        for item in value:
            check_link_value(item)
    elif isinstance(value, str) and private_text(value):
        raise BrowserError("Remove private request values from OpenAPI links before generation.")


def keep_keyword(key: str, value: JSONValue) -> bool:
    """Return whether to keep an OpenAPI keyword or a recognized discovery extension.

    Args:
        key: OpenAPI keyword outside a map of user-defined names.
        value: Payload to check against the extension's expected scalar type.
    """
    # Only the generator's inference flags and documentation have known extension formats.
    if key.startswith("x-"):
        if key == "x-discovery-limitations":
            return isinstance(value, str)
        known_flag = key in {"x-discovery-inferred", "x-discovery-request-body-unmodeled"}
        return known_flag and isinstance(value, bool)
    return key not in {"example", "examples", "contact", "$comment"}


def prepare_keyword(key: str, value: JSONValue, root: Definition) -> JSONValue:
    """Return the publishable keyword value or raise BrowserError for private request data.

    Args:
        key: Retained OpenAPI keyword.
        value: Its scalar, array or object payload.
        root: Validated document for resolving local references.
    """
    # Documentation can be replaced. Request constraints must keep their meaning.
    is_documentation = key in {"description", "summary", "title", "x-discovery-limitations"}
    if is_documentation and isinstance(value, str):
        return public_description(value)
    if key in {"default", "const", "enum"}:
        check_record_values(key, value)

    # Security requirements are a list of maps keyed by scheme names.
    if key == "security" and isinstance(value, list):
        return [prepare_named_entries(requirement, root) for requirement in value]
    if isinstance(value, dict) and is_name_map(key):
        return prepare_named_entries(value, root)
    return prepare_value(value, root)


def public_description(text: str) -> str:
    """Return safe documentation unchanged or a neutral replacement for private text.

    Args:
        text: Decoded OpenAPI or GraphQL annotation, possibly empty.
    """
    return "API documentation omitted." if private_text(text) else text


def private_text(text: str) -> bool:
    """Return whether text contains recognizable credentials, examples or identifiers.

    Args:
        text: Decoded contract text. Empty text has no match.
    """
    # Basic is also an ordinary adjective. Require a token with base64 credential syntax.
    authorization = r"\bbearer\s+\S+|\bbasic\s+(?:[A-Za-z0-9+/]{4})+(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?(?=\s|$)"
    credential = r"(?:authorization|cookie|password|secret|session(?:[-_ ]?id)?|token|(?:api|access|private)[-_ ]?key)\s*(?:[:=]|\bis\s+)"
    credential_value = r"\b(?:session[-_ ]?(?:token|id)|api[-_ ]?key|password|secret)\s+\S*[0-9_-]\S*"

    # Record labels also occur in camel case, such as accountId.
    label = r"\b(?:sample|example|account|customer|employee|email|name|address|phone|user|record)(?:[-_ ]?(?:id|number|name|record))?\s*[:=]"
    example = r"\b(?:example|sample)\s+(?:record|value|account)\b|\{\s*[\"']"
    identifier = r"(?<=\S)@\S|\b[a-f0-9]{24,}\b|\beyJ[\w-]+\.[\w-]+\.[\w-]+|\b\d{3}-\d{2}-\d{4}\b"
    patterns = (authorization, credential, credential_value, label, example, identifier)
    matches = (re.search(pattern, text, re.IGNORECASE) for pattern in patterns)
    return any(matches)


def check_record_values(keyword: str, value: JSONValue) -> None:
    """Raise BrowserError if a constraint would publish an entire record or list.

    Args:
        keyword: One of default, const or enum.
        value: Literal constraint or list of allowed enum values.
    """
    # The outer enum array describes alternatives, not a sample record.
    alternatives = value if keyword == "enum" and isinstance(value, list) else [value]
    record_checks = (isinstance(entry, (dict, list)) for entry in alternatives)
    embeds_records = any(record_checks)
    if embeds_records:
        raise BrowserError("Remove record values from OpenAPI defaults and constraints before generation.")


def is_name_map(key: str) -> bool:
    """Return whether an object maps wire names to definitions rather than keywords.

    Args:
        key: OpenAPI keyword containing the object.
    """
    return key in {
        "properties",
        "patternProperties",
        "$defs",
        "schemas",
        "parameters",
        "headers",
        "responses",
        "requestBodies",
        "securitySchemes",
        "links",
        "callbacks",
        "webhooks",
        "variables",
        "encoding",
        "mapping",
        "scopes",
        "dependentSchemas",
        "dependentRequired",
    }


def prepare_named_entries(entries: Definition, root: Definition) -> Definition:
    """Preserve names like example or x-auth and prepare their definitions for publication.

    Args:
        entries: Wire names and their associated values. An empty map stays empty.
        root: Original document for checking references and private constraints.
    """
    return {name: prepare_value(item, root, field=name) for name, item in entries.items()}


def prepare_value(value: JSONValue, root: Definition, *, field: str = "") -> JSONValue:
    """Copy a value recursively or raise BrowserError if a scalar contains private data.

    Args:
        value: Scalar, array or object in the OpenAPI definition.
        root: Validated document for resolving references.
        field: Name supplied by an enclosing map, empty for an unnamed value.
    """
    # Keep arrays ordered and apply keyword rules only inside definition objects.
    if isinstance(value, list):
        return [prepare_value(item, root) for item in value]
    if isinstance(value, dict):
        return prepare_object(value, root, field)

    # Rewriting executable text would change the generated request.
    if isinstance(value, str) and private_text(value):
        raise BrowserError("Remove private values from the OpenAPI contract before generation.")
    return value


def package_schema(schema: str) -> str:
    """Return printable GraphQL schema text, raising BrowserError on unsafe embedded values.

    Args:
        schema: Complete, validated schema in GraphQL's schema definition language.
    """
    # Sanitize the syntax tree before either the generator or the published copy sees it.
    document = parse(schema)
    prepared = visit(document, PackageValues(schema=True))
    return print_ast(prepared) + "\n"


def check_operation_values(document: DocumentNode) -> None:
    """Raise BrowserError for embedded data without rewriting the captured request.

    Args:
        document: Parsed GraphQL operations and their fragments.
    """
    visit(document, PackageValues(schema=False))


class PackageValues(Visitor):
    """Distinguish replaceable schema documentation from executable GraphQL values."""

    def __init__(self, *, schema: bool) -> None:
        """Select which kind of GraphQL document the visitor checks.

        Args:
            schema: True for schema definitions, False for executable operations.
        """
        super().__init__()
        self.schema = schema

    def enter(
        self,
        node: Node,
        key: str | int | None,
        parent: Parent | None,
        path: list[str | int],
        ancestors: list[Parent],
    ) -> StringValueNode | None:
        """Return a replacement for private documentation or None to keep a node unchanged.

        Args:
            node: Current GraphQL syntax node.
            key: Parent field name or array index, absent at the root.
            parent: Enclosing syntax node or node sequence, absent at the root.
            path: Visitor path from the root, unused to avoid exposing document data.
            ancestors: Nodes and sequences above the parent, empty at the root.

        Raises:
            BrowserError: The value could expose request data and cannot be safely replaced.
        """
        # Only integer pagination settings can be published as numbers.
        if node.kind in {"int_value", "float_value"}:
            is_page_setting = isinstance(node, IntValueNode) and pagination_input(parent)
            if not is_page_setting:
                raise BrowserError("Supply GraphQL numeric input through variables instead of embedding record values.")
            return None
        if not isinstance(node, StringValueNode):
            return None

        # Only schema documentation may be rewritten. Operations retain their exact syntax.
        directive = enclosing_directive(ancestors) if self.schema else None
        is_documentation = self.schema and (key == "description" or directive == "deprecated")
        if is_documentation:
            description = public_description(node.value)
            return None if description == node.value else StringValueNode(value=description)
        safe_link = directive == "specifiedBy" and not private_text(node.value)
        if safe_link:
            return None
        raise BrowserError("Remove embedded GraphQL string values and supply request data through variables.")


def pagination_input(parent: Parent | None) -> bool:
    """Return whether an integer belongs to a page argument or a declared Int default.

    Args:
        parent: Syntax containing the number. Missing parents and list elements are unsupported.
    """
    # Direct arguments carry no declaration. Defaults also have an explicit type to check.
    if isinstance(parent, ArgumentNode):
        name = parent.name.value
    elif isinstance(parent, (VariableDefinitionNode, InputValueDefinitionNode)):
        declared_type = print_ast(parent.type)
        if declared_type not in {"Int", "Int!"}:
            return False
        name = parent.variable.name.value if isinstance(parent, VariableDefinitionNode) else parent.name.value
    else:
        return False
    return name in {"limit", "offset", "first", "last", "page", "pageSize"}


def enclosing_directive(ancestors: list[Parent]) -> str | None:
    """Return the nearest directive name or None outside a directive.

    Args:
        ancestors: Visitor ancestors from the root through the containing argument list.
    """
    directives = (ancestor for ancestor in reversed(ancestors) if isinstance(ancestor, DirectiveNode))
    nearest = next(directives, None)
    return nearest.name.value if nearest else None
