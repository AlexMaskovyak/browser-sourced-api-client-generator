"""Compile named GraphQL operations without inventing a server schema.

This module is also copied into operation-document clients. It uses graphql-core
for parsing and scalar checks; unknown input types remain JSON values.
"""

import json
import keyword
import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from graphql import GraphQLBoolean, GraphQLFloat, GraphQLID, GraphQLInt, GraphQLString, parse, parse_type, print_ast, value_from_ast_untyped
from graphql.language import TokenKind
from graphql.language.ast import DefinitionNode, DocumentNode, FragmentDefinitionNode, Node, OperationDefinitionNode

MAX_DOCUMENT_BYTES = 8 * 1024 * 1024
MAX_DOCUMENT_TOKENS = 20_000
_RESERVED = {"self", "client", "UNSET"}
_SCALARS = {
    "Boolean": GraphQLBoolean,
    "Float": GraphQLFloat,
    "ID": GraphQLID,
    "Int": GraphQLInt,
    "String": GraphQLString,
}


@dataclass(frozen=True, slots=True)
class Variable:
    """A GraphQL variable's server name, Python parameter and declared type.

    required is false for nullable variables and variables with server defaults.
    parameter may differ from name when the server name is a Python keyword.
    """

    name: str
    parameter: str
    type: str
    required: bool

    def __post_init__(self):
        """Reject invalid contracts even when constructed directly instead of parsed."""
        if (
            type(self.name) is not str
            or not re.fullmatch(r"[_A-Za-z][_0-9A-Za-z]*", self.name)
            or type(self.parameter) is not str
            or not self.parameter.isidentifier()
            or keyword.iskeyword(self.parameter)
            or self.parameter.startswith("__")
            or self.parameter in _RESERVED
            or type(self.type) is not str
            or type(self.required) is not bool
        ):
            raise ValueError("Invalid GraphQL variable contract.")
        try:
            parse_type(self.type)
        except Exception:
            raise ValueError("Invalid GraphQL variable type.") from None


@dataclass(frozen=True, slots=True)
class Operation:
    """One named query or mutation with all referenced fragments included.

    The immutable contract records captured syntax, not a complete server schema.
    method is the generated Python method name, not an HTTP verb.
    """

    name: str
    method: str
    kind: str
    document: str
    variables: tuple[Variable, ...]

    def __post_init__(self):
        """Require named, bounded query/mutation documents and immutable variable records."""
        if (
            type(self.name) is not str
            or not re.fullmatch(r"[_A-Za-z][_0-9A-Za-z]*", self.name)
            or type(self.method) is not str
            or not self.method.isidentifier()
            or keyword.iskeyword(self.method)
            or type(self.kind) is not str
            or self.kind not in {"query", "mutation"}
            or type(self.document) is not str
            or len(self.document.encode()) > MAX_DOCUMENT_BYTES
            or type(self.variables) is not tuple
            or any(type(item) is not Variable for item in self.variables)
        ):
            raise ValueError("Invalid GraphQL operation contract.")

    @property
    def write(self):
        """Whether execution requires explicit mutation permission."""
        return self.kind == "mutation"


def nodes(value):
    """Walk executable GraphQL syntax, excluding variable declarations and source locations.

    Skipping declarations lets callers count actual variable uses independently of
    the variables an operation merely declares."""
    if isinstance(value, Node):
        yield value
        for key in value.keys:
            if key not in {"loc", "variable_definitions"}:
                yield from nodes(getattr(value, key, None))
    elif isinstance(value, (tuple, list)):
        for item in value:
            yield from nodes(item)


def method_name(name):
    """Convert an operation name to snake_case without hiding client lifecycle methods.

    The compiler separately rejects two operation names that collapse to the same
    Python name; this function does not silently add numeric suffixes."""
    value = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name)
    value = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", value).lower()
    if (
        keyword.iskeyword(value)
        or value.startswith("_")
        or value
        in {
            "close",
            "execute",
            "validate",
            "http_client",
            "headers",
            "url",
            "operations",
            "allow_writes",
        }
    ):
        value = "operation_" + value.lstrip("_")
    return value


def compile_operations(
    sources: tuple[str, ...],
    *,
    max_document_bytes: int = MAX_DOCUMENT_BYTES,
    max_document_tokens: int = MAX_DOCUMENT_TOKENS,
    reserved_parameters: Collection[str] = _RESERVED,
) -> tuple[Operation, ...]:
    """Compile named operations and deduplicate equivalent captures.

    Args:
        sources: GraphQL documents in capture order. Equivalent operations keep the first source.
        max_document_bytes: Maximum combined size of the input documents in UTF-8 bytes.
        max_document_tokens: Maximum number of tokens the parser may read per document.
        reserved_parameters: Python names unavailable to generated operation arguments.
    """
    source_sizes = (len(source.encode()) for source in sources)
    if not sources or sum(source_sizes) > max_document_bytes:
        raise ValueError("Operation documents are missing or exceed the 8 MiB limit.")

    operations: dict[str, Operation] = {}
    signatures: dict[str, tuple[str, ...]] = {}
    for source in sources:
        try:
            document = parse(source, max_tokens=max_document_tokens)
        except Exception:
            raise ValueError("Invalid GraphQL operation document.") from None

        fragments, definitions = _named_definitions(document)
        for definition in definitions:
            parts = _operation_definitions(document, definition, fragments)
            variables = _operation_variables(definition, parts, reserved_parameters)
            name = definition.name.value
            operation = Operation(name, method_name(name), definition.operation.value, document_text(document, parts), variables)

            normalized_definitions = (print_ast(part) for part in parts)
            signature = tuple(sorted(normalized_definitions))
            if name in signatures and signatures[name] != signature:
                raise ValueError("Conflicting GraphQL operation definitions.")
            signatures[name] = signature
            operations.setdefault(name, operation)

    if not operations:
        raise ValueError("No named GraphQL operations were supplied.")
    sorted_operations = (operations[name] for name in sorted(operations))
    result = tuple(sorted_operations)
    if len({entry.method for entry in result}) != len(result):
        raise ValueError("GraphQL operation names collide as Python method names.")
    return result


def _named_definitions(document: DocumentNode) -> tuple[dict[str, FragmentDefinitionNode], list[OperationDefinitionNode]]:
    """Index fragments and keep the callable operations from one document in source order.

    Args:
        document: Parsed GraphQL capture whose definitions must be supported by the client.
    """
    fragments: dict[str, FragmentDefinitionNode] = {}
    operations: list[OperationDefinitionNode] = []
    for definition in document.definitions:
        if isinstance(definition, FragmentDefinitionNode):
            name = definition.name.value
            if name in fragments and print_ast(fragments[name]) != print_ast(definition):
                raise ValueError("Conflicting GraphQL fragment definitions.")
            fragments[name] = definition
            continue
        if not isinstance(definition, OperationDefinitionNode) or definition.name is None:
            raise ValueError("Only named GraphQL operations and fragments are supported.")
        if definition.operation.value not in {"query", "mutation"}:
            raise ValueError("Subscriptions are not supported by this client backend.")
        operations.append(definition)
    return fragments, operations


def _operation_definitions(document: DocumentNode, operation: OperationDefinitionNode, fragments: Mapping[str, FragmentDefinitionNode]) -> list[DefinitionNode]:
    """Select the operation and its reachable fragments in original source order.

    Args:
        document: Original capture holding the definitions and their source locations.
        operation: Operation whose fragments must be resolved.
        fragments: Fragment definitions indexed within this capture.
    """
    # Another capture can use the same fragment name for a different selection.
    # Resolve each operation against the fragments in its own document.
    reached: set[str] = set()
    active: set[str] = set()

    def visit(fragment_name: str) -> None:
        """Resolve one reference and reject undefined fragments or active cycles.

        Args:
            fragment_name: Name referenced by the operation or a reachable fragment.
        """
        if fragment_name in active:
            raise ValueError("GraphQL fragment cycle.")
        if fragment_name in reached:
            return
        if fragment_name not in fragments:
            raise ValueError("Undefined GraphQL fragment.")

        active.add(fragment_name)
        nested_spreads = (item for item in nodes(fragments[fragment_name]) if item.kind == "fragment_spread")
        for item in nested_spreads:
            visit(item.name.value)
        active.remove(fragment_name)
        reached.add(fragment_name)

    operation_spreads = (item for item in nodes(operation) if item.kind == "fragment_spread")
    for item in operation_spreads:
        visit(item.name.value)

    included_fragments = {id(fragments[name]) for name in reached}
    included_definitions = (part for part in document.definitions if part is operation or id(part) in included_fragments)
    return list(included_definitions)


def _operation_variables(operation: OperationDefinitionNode, parts: Iterable[DefinitionNode], reserved_parameters: Collection[str]) -> tuple[Variable, ...]:
    """Validate declared variables and assign collision-free Python parameter names.

    Args:
        operation: Operation holding the server's variable declarations.
        parts: Selected source definitions where the variables may be referenced.
        reserved_parameters: Python names unavailable to generated operation arguments.
    """
    referenced_variables = (item.name.value for part in parts for item in nodes(part) if item.kind == "variable")
    used_names = set(referenced_variables)
    declared_names: set[str] = set()
    python_parameters: set[str] = set()
    variables: list[Variable] = []

    # graphql-core uses either an empty tuple or None for a zero-input operation.
    for declaration in operation.variable_definitions or ():
        server_name = declaration.variable.name.value
        if server_name in declared_names:
            raise ValueError("Duplicate GraphQL variable definition.")
        declared_names.add(server_name)

        parameter = server_name
        while keyword.iskeyword(parameter) or parameter.startswith("__") or parameter in reserved_parameters or parameter in python_parameters:
            parameter = "argument_" + parameter
        python_parameters.add(parameter)

        if declaration.default_value is not None:
            validate_value(value_from_ast_untyped(declaration.default_value), declaration.type)
        required = declaration.type.kind == "non_null_type" and declaration.default_value is None
        variables.append(Variable(server_name, parameter, print_ast(declaration.type), required))

    if used_names - declared_names:
        raise ValueError("Undefined GraphQL variable.")
    if declared_names - used_names:
        raise ValueError("Unused GraphQL variable.")
    return tuple(variables)


def document_text(document: DocumentNode, definitions: Iterable[DefinitionNode] | None = None) -> str:
    """Retain source syntax and definition order while removing comments and excluded definitions.

    Source locations come from the parsed document. Removing complete ranges avoids
    copying private comments without changing the remaining GraphQL tokens.

    Args:
        document: Parsed GraphQL document retaining its original source positions.
        definitions: Definitions to keep, or None for the entire document.
    """
    source = document.loc.source.body
    selected_ids = {id(part) for part in (document.definitions if definitions is None else definitions)}
    selected = [part for part in document.definitions if id(part) in selected_ids]
    complete = len(selected) == len(document.definitions)
    ranges = [(0, len(source))] if complete else [(part.loc.start, part.loc.end) for part in selected]
    comments = []
    token = document.loc.start_token
    while token is not None:
        if token.kind is TokenKind.COMMENT:
            comments.append((token.start, token.end))
        token = token.next
    parts = []
    for start, end in ranges:
        segments, position = [], start
        for comment_start, comment_end in comments:
            if comment_start < start or comment_end > end:
                continue
            segments.append(source[position:comment_start])
            position = comment_end
        segments.append(source[position:end])
        parts.append("".join(segments))
    # Filtering drops unrelated definitions and their surrounding trivia so a
    # shared large whitespace gap cannot be copied into every emitted operation.
    return "".join(parts) if complete else "\n\n".join(parts) + "\n"


def validate_value(value: Any, type_node):
    """Check nullability, lists and built-in GraphQL scalars recursively.

    Custom scalars, enums and input objects have no local definition in an operation
    document. Their contents remain JSON for the server to validate."""
    if type_node.kind == "non_null_type":
        if value is None:
            raise ValueError("Input must satisfy its non-null GraphQL type.")
        return validate_value(value, type_node.type)
    if value is None:
        return
    if type_node.kind == "list_type":
        # GraphQL also permits singleton coercion; use the same semantics.
        for item in value if isinstance(value, list) else [value]:
            validate_value(item, type_node.type)
        return
    scalar = _SCALARS.get(type_node.name.value)
    if scalar is not None:
        try:
            if type_node.name.value in {"Int", "Float", "ID"} and type(value) is bool:
                raise ValueError()
            scalar.parse_value(value)
        except Exception:
            raise ValueError("Input must match its declared GraphQL scalar type.") from None


def validate_variables(operation: Operation, arguments: dict[str, Any]) -> dict[str, Any]:
    """Validate Python arguments and translate aliases back to GraphQL variable names.

    Missing optional variables stay omitted so server defaults apply. Explicit None
    remains null. Reject unknown names, invalid scalars and unbounded/non-JSON values."""
    allowed = {item.parameter for item in operation.variables}
    if arguments.keys() - allowed:
        raise ValueError("Input has unknown fields; check operation help.")
    values = {}
    for variable in operation.variables:
        if variable.parameter not in arguments:
            if variable.required:
                raise ValueError("A required input is missing: " + variable.parameter)
            continue
        value = arguments[variable.parameter]
        validate_value(value, parse_type(variable.type))
        values[variable.name] = value
    try:
        encoded = json.dumps(values, allow_nan=False)
        if len(encoded.encode()) > MAX_DOCUMENT_BYTES:
            raise ValueError()
    except (ValueError, TypeError):
        raise ValueError("Input must contain bounded JSON values.") from None
    return values
