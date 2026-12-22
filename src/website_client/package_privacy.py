"""Prepare local API definitions for publication without changing the original evidence."""

import re
from typing import Any
from urllib.parse import unquote

from graphql import DirectiveNode, DocumentNode, StringValueNode, VariableDefinitionNode, Visitor, parse, print_ast, visit
from graphql.language import Node

from .browser import BrowserError
from .definitions import openapi_document


def package_openapi(source: str) -> dict[str, Any]:
    """Return a validated package definition without sample records or private annotations.

    Args:
        source: Original JSON or YAML used separately for the generation report.
    """
    definition = openapi_document(source)
    prepared = prepare_value(definition, definition)
    return openapi_document(prepared)


def prepare_value(value: Any, root: dict[str, Any], *, named_entries: bool = False, field: str = "") -> Any:
    """Copy a definition subtree without interpreting wire names as annotation keywords.

    Args:
        value: Parsed OpenAPI scalar, array or object.
        root: Validated document for resolving local schema references.
        named_entries: Whether the object maps user-defined names to definitions.
        field: Wire name associated with a schema or server variable.
    """
    if isinstance(value, list):
        return [prepare_value(item, root) for item in value]
    if not isinstance(value, dict):
        if isinstance(value, str) and private_text(value):
            raise BrowserError("Remove private values from the OpenAPI contract before generation.")
        return value
    if named_entries:
        return {name: prepare_value(item, root, field=name) for name, item in value.items()}

    if isinstance(value.get("name"), str):
        field = value["name"]
    if private_field(field) or value.get("format") in {"password", "email"}:
        check_private_constraints(value, root)
    result = {}
    for key, item in value.items():
        if key in {"example", "examples", "contact", "$comment"}:
            continue
        if isinstance(key, str) and key.startswith("x-") and not discovery_annotation(key, item):
            continue
        if key == "security" and isinstance(item, list):
            result[key] = [prepare_value(requirement, root, named_entries=True) for requirement in item]
            continue
        if key in {"default", "const", "enum"}:
            values = item if key == "enum" else [item]
            if any(isinstance(entry, (dict, list)) for entry in values):
                raise BrowserError("Remove record values from OpenAPI defaults and constraints before generation.")
        if key in {"description", "summary", "title", "x-discovery-limitations"} and isinstance(item, str) and private_text(item):
            result[key] = "API documentation omitted."
            continue
        result[key] = prepare_value(item, root, named_entries=is_name_map(key, item))
    return result


def discovery_annotation(key: str, item: Any) -> bool:
    """Keep the inference flags and documentation used by the generated client.

    Args:
        key: OpenAPI extension name.
        item: Extension payload to check against the expected scalar type.
    """
    if key == "x-discovery-limitations":
        return isinstance(item, str)
    return key in {"x-discovery-inferred", "x-discovery-request-body-unmodeled"} and isinstance(item, bool)


def private_field(name: str) -> bool:
    """Recognize credential and account fields without treating status or type names as records.

    Args:
        name: Declared parameter, property, component or server variable name.
    """
    return bool(
        re.search(
            r"(?i)(?:password|secret|token|cookie|session(?:[-_]?id)?|(?:api|access|private)[-_]?key|authorization|email|"
            r"(?:account|customer|employee|tenant|user)(?:[-_]?(?:id|name|number))?)$",
            name,
        )
    )


def check_private_constraints(schema: dict[str, Any], root: dict[str, Any]) -> None:
    """Reject embedded values even when a private input uses composed or recursive schemas.

    Args:
        schema: Definition associated with a private wire name or format.
        root: Original validated definition containing any referenced components.
    """
    pending = [schema]
    visited = set()
    while pending:
        current = pending.pop()
        if not isinstance(current, dict) or id(current) in visited:
            continue
        visited.add(id(current))
        if {"default", "const", "enum"}.intersection(current):
            raise BrowserError("Remove private defaults and constraints from the OpenAPI contract before generation.")
        if "$ref" in current:
            pending.append(local_schema(root, current["$ref"]))
        for key in ("schema", "items", "additionalProperties", "not", "if", "then", "else", "contains"):
            if key in current:
                pending.append(current[key])
        for key in ("oneOf", "anyOf", "allOf", "prefixItems"):
            pending.extend(current.get(key, []))
        for key in ("properties", "patternProperties", "content"):
            pending.extend(current.get(key, {}).values())


def local_schema(root: dict[str, Any], reference: str) -> Any:
    """Resolve a bundled JSON pointer or fail without disclosing the reference.

    Args:
        root: Parsed OpenAPI document.
        reference: Local fragment checked by the definition validator.
    """
    target: Any = root
    try:
        for part in unquote(reference[2:]).split("/"):
            key = part.replace("~1", "/").replace("~0", "~")
            target = target[int(key)] if isinstance(target, list) else target[key]
        return target
    except (IndexError, KeyError, TypeError, ValueError):
        raise BrowserError("Check the bundled OpenAPI schema references before generation.") from None


def is_name_map(key: str, value: Any) -> bool:
    """Identify OpenAPI maps whose keys are names, including keys such as example and default.

    Args:
        key: Parent keyword of a possible map.
        value: Definition value, which can also be an array of parameters or tags.
    """
    return isinstance(value, dict) and key in {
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


def private_text(text: str) -> bool:
    """Identify credential syntax, record examples and personal identifiers in free text.

    Args:
        text: Decoded annotation or contract string, independent of its field name.
    """
    return bool(
        re.search(
            r"(?ix)\b(?:bearer|basic)\s+\S+|(?:authorization|cookie|password|secret|session(?:[-_ ]?id)?|token|(?:api|access|private)[-_ ]?key)\s*(?:[:=]|\bis\s+)"
            r"|\b(?:sample|example|account|customer|employee|email|name|address|phone|user|record)(?:[-_ ](?:id|number|name|record))?\s*[:=]"
            r"|\b(?:session[-_ ]?(?:token|id)|api[-_ ]?key|password|secret)\s+[^\s]*[0-9_-]\S*|\b(?:example|sample)\s+(?:record|value|account)\b"
            r"|(?<=\S)@\S|\{\s*[\"']|\b[a-f0-9]{24,}\b|\beyJ[\w-]+\.[\w-]+\.[\w-]+|\b\d{3}-\d{2}-\d{4}\b",
            text,
        )
    )


def package_schema(schema: str) -> str:
    """Return printable SDL with private documentation removed before SDK generation.

    Args:
        schema: Validated, normalized GraphQL schema.
    """
    return print_ast(visit(parse(schema), PackageValues(schema=True))) + "\n"


def check_operation_values(document: DocumentNode) -> None:
    """Reject embedded data before publishing a request that needs runtime variables.

    Args:
        document: Parsed operation definitions and fragments.
    """
    visit(document, PackageValues(schema=False))


class PackageValues(Visitor):
    """Keep safe schema documentation and require callers to supply private data at runtime."""

    def __init__(self, *, schema: bool) -> None:
        """Enable documentation directives only when preparing schema definitions.

        Args:
            schema: Whether the visitor may replace annotations in the returned tree.
        """
        super().__init__()
        self.schema = schema

    def enter(
        self,
        node: Node,
        key: str | int | None,
        parent: Node | tuple[Node, ...] | None,
        path: list[str | int],
        ancestors: list[Node | tuple[Node, ...]],
    ) -> StringValueNode | None:
        """Replace private descriptions and reject literal data that cannot be safely rewritten.

        Args:
            node: Syntax node encountered by the GraphQL visitor.
            key: Parent field name or array index.
            parent: Enclosing syntax node or list of nodes.
            path: Location in the document.
            ancestors: Syntax nodes above the parent.

        Returns:
            A replacement description or None to leave safe documentation unchanged.
        """
        if node.kind in {"int_value", "float_value"}:
            name = getattr(parent, "name", None)
            if isinstance(parent, VariableDefinitionNode):
                name = parent.variable.name
            if name and name.value in {"limit", "offset", "first", "last", "page", "pageSize"}:
                return None
            raise BrowserError("Supply GraphQL numeric input through variables instead of embedding record values.")
        if not isinstance(node, StringValueNode):
            return None
        directive = ancestors[-2] if self.schema and len(ancestors) > 1 else None
        if key == "description" or (isinstance(directive, DirectiveNode) and directive.name.value == "deprecated"):
            return StringValueNode(value="API documentation omitted.") if private_text(node.value) else None
        if isinstance(directive, DirectiveNode) and directive.name.value == "specifiedBy" and not private_text(node.value):
            return None
        raise BrowserError("Remove embedded GraphQL string values and supply request data through variables.")
