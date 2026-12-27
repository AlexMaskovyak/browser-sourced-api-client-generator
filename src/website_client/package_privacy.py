"""Prepare definitions for package publication while keeping the original inputs for hashing."""

import base64
import binascii
import re
from collections.abc import Callable, Iterator
from typing import Literal, TypeAlias
from urllib.parse import unquote

from graphql import (
    ArgumentNode,
    DirectiveNode,
    DocumentNode,
    GraphQLSchema,
    InputValueDefinitionNode,
    IntValueNode,
    StringValueNode,
    TypeInfo,
    TypeInfoVisitor,
    VariableDefinitionNode,
    VariableNode,
    Visitor,
    parse,
    print_ast,
    separate_operations,
    visit,
)
from graphql.language import Node

from .browser import BrowserError
from .definitions import openapi_document
from .discovery_manifest.wire_format import JSONValue
from .private_fields import private_field

Definition: TypeAlias = dict[str, JSONValue]
Parent: TypeAlias = Node | tuple[Node, ...]
ObjectContext: TypeAlias = Literal["document", "components", "oauth_flows", "oauth_flow", "nested"]


def package_openapi(source: str) -> Definition:
    """Return the validated OpenAPI document to share between SDK and documentation generation.

    Args:
        source: Original OpenAPI 3.0 or 3.1 JSON or YAML with bundled references.

    Raises:
        BrowserError: Validation fails or removing private data would change the request.
    """
    # Validate both copies so removing an annotation cannot leave a broken reference.
    original = openapi_document(source)
    prepared = prepare_object(original, original, context="document")
    return openapi_document(prepared)


def prepare_object(definition: Definition, root: Definition, field: str = "", *, context: ObjectContext = "nested") -> Definition:
    """Copy an OpenAPI object after rejecting unsafe constraints and dropping sample annotations.

    Args:
        definition: Object whose keys are OpenAPI keywords.
        root: Validated document used for local references.
        field: Wire or component name from the enclosing map. Defaults to an empty name.
        context: Document root, reusable component groups, OAuth flows or an ordinary nested object (default).

    Raises:
        BrowserError: The object contains a private value that cannot be omitted safely.
    """
    # A schema annotation cannot override the wire name in the enclosing map.
    declared_name = definition.get("name")
    private_wire_name = private_field(field)
    private_declared_name = isinstance(declared_name, str) and private_field(declared_name)
    carries_private_data = private_wire_name or private_declared_name or has_private_format(definition, root)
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
        result[key] = value if is_request_data else prepare_keyword(key, value, root, context=context)
    return result


def has_private_format(schema: Definition, root: Definition) -> bool:
    """Return whether the value can have a private format, including inherited formats.

    Args:
        schema: OpenAPI object that can declare a format directly or delegate to another schema.
        root: Validated document containing bundled references.

    Raises:
        BrowserError: A reference could not be resolved in the document.
    """
    # An alternative can admit private data even when other alternatives are public.
    candidates = walk_input_schemas(schema, root, children=same_value_schemas)
    private_formats = (candidate.get("format") in ("password", "email") for candidate in candidates)
    return any(private_formats)


def same_value_schemas(schema: Definition, root: Definition) -> Iterator[Definition]:
    """Yield referenced and composed schemas that can describe the same value.

    Args:
        schema: Current OpenAPI object. Objects without a reference or composition yield nothing.
        root: Validated document used to resolve bundled references. Broken references raise BrowserError.
    """
    # References and parameter wrappers delegate the schema for the whole value.
    reference = schema.get("$ref")
    if isinstance(reference, str):
        yield local_schema(root, reference)
    for key in ("schema", "then", "else"):
        child = schema.get(key)
        if isinstance(child, dict):
            yield child

    # Array and object members have their own formats and are checked separately.
    for key in ("allOf", "anyOf", "oneOf"):
        alternatives = schema.get(key)
        if isinstance(alternatives, list):
            schemas = (alternative for alternative in alternatives if isinstance(alternative, dict))
            yield from schemas


def check_private_constraints(schema: Definition, root: Definition) -> None:
    """Raise BrowserError if a private input embeds a default, allowed value or pattern.

    Args:
        schema: Definition for a private name or format.
        root: Original validated definition containing referenced components.
    """
    # Deleting a constraint would change which requests the client accepts.
    candidates = walk_input_schemas(schema, root, children=input_schemas)
    embedded_constraints = (bool({"default", "const", "enum", "pattern"}.intersection(candidate)) for candidate in candidates)
    has_embedded_constraints = any(embedded_constraints)
    if has_embedded_constraints:
        raise BrowserError("Remove private defaults and constraints from the OpenAPI contract before generation.")


def walk_input_schemas(schema: Definition, root: Definition, *, children: Callable[[Definition, Definition], Iterator[Definition]]) -> Iterator[Definition]:
    """Yield a schema and its related schemas once, including through recursive references.

    Args:
        schema: Starting object, always yielded first.
        root: Validated document for resolving local references.
        children: Query that yields related objects given the current object and document.
    """
    # A recursive reference can point to a schema that the walk already visited.
    pending = [schema]
    visited: set[int] = set()
    while pending:
        current = pending.pop()
        identity = id(current)
        if identity in visited:
            continue
        visited.add(identity)

        yield current
        pending.extend(children(current, root))


def input_schemas(schema: Definition, root: Definition) -> Iterator[Definition]:
    """Yield schemas for the same input, or nothing for a scalar without references.

    Args:
        schema: Current private input or one of its alternatives.
        root: Validated document for resolving bundled references. Invalid pointers raise BrowserError.
    """
    # A referenced or composed schema still controls the same private value.
    yield from same_value_schemas(schema, root)

    # Named object properties have independent meanings. prepare_object checks each by name.
    for key in ("items", "additionalProperties", "unevaluatedItems", "unevaluatedProperties", "propertyNames", "not", "if", "contains"):
        child = schema.get(key)
        if isinstance(child, dict):
            yield child

    # Alternatives and media types can each supply a separate constraint.
    for key in ("prefixItems", "content", "patternProperties", "dependentSchemas"):
        children = schema.get(key)
        if not isinstance(children, (dict, list)):
            continue
        candidates = children.values() if isinstance(children, dict) else children
        child_schemas = (item for item in candidates if isinstance(item, dict))
        yield from child_schemas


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

    # Traverse only the validated local document, never a remote resource.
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

    Raises:
        BrowserError: A link would send stored private data.
    """
    # Link values are data, so names such as example must never trigger annotation removal.
    for key in ("parameters", "requestBody"):
        if key in link:
            check_link_value(link[key])


def check_link_value(value: JSONValue, field: str = "") -> None:
    """Raise BrowserError for private link literals while preserving runtime references.

    Args:
        value: Nested link data or scalar request expression.
        field: Enclosing request name. Defaults to an empty name for the top-level payload.
    """
    # Runtime expressions refer to a future exchange and contain no recorded value.
    if isinstance(value, str):
        runtime_expression = re.fullmatch(r"\$(?:request|response)\.(?:body(?:#/\S*)?|(?:header|query|path)\.[\w.-]+)", value)
        safe_expression = runtime_expression is not None and not private_text(value)
        if safe_expression:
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
    elif isinstance(value, str):
        if private_text(value):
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


def prepare_keyword(key: str, value: JSONValue, root: Definition, *, context: ObjectContext) -> JSONValue:
    """Return the publishable keyword value or raise BrowserError for private request data.

    Args:
        key: Retained OpenAPI keyword.
        value: Its scalar, array or object payload.
        root: Validated document for resolving local references.
        context: Location of the object that owns the keyword.
    """
    # Documentation can be replaced. Request constraints must keep their meaning.
    is_documentation = key in {"description", "summary", "title", "x-discovery-limitations"}
    replaceable_text = is_documentation and isinstance(value, str)
    if replaceable_text:
        return public_description(value)
    if key in {"default", "const", "enum"}:
        check_record_values(key, value)

    # Security requirements are a list of maps keyed by scheme names.
    is_security_list = key == "security" and isinstance(value, list)
    if is_security_list:
        return [prepare_named_entries(requirement, root) for requirement in value]
    if isinstance(value, dict):
        return prepare_keyword_object(key, value, root, context=context)
    return prepare_value(value, root)


def prepare_keyword_object(key: str, value: Definition, root: Definition, *, context: ObjectContext) -> Definition:
    """Prepare an object using the rules for the map or OpenAPI object it represents.

    Args:
        key: Keyword naming the object.
        value: Object payload, possibly empty.
        root: Validated document for resolving local references.
        context: Location of the object that owns the keyword.
    """
    # Only the root can introduce the path map and reusable component groups.
    is_component_groups = context == "document" and key == "components"
    if is_component_groups:
        return prepare_object(value, root, context="components")
    is_route_map = context == "document" and key == "paths"
    if is_route_map:
        return prepare_paths(value, root)

    # Components can name a reusable response with the same prefix as an extension.
    is_operation_response_map = context != "components" and key == "responses"
    if is_operation_response_map:
        responses = {status: response for status, response in value.items() if not status.startswith("x-")}
        return prepare_named_entries(responses, root)

    # OAuth maps scope identifiers to prose. Security requirements still use the original names.
    if key == "flows":
        return prepare_object(value, root, context="oauth_flows")
    if context == "oauth_flows":
        return prepare_object(value, root, context="oauth_flow")
    is_oauth_scope_map = context == "oauth_flow" and key == "scopes"
    if is_oauth_scope_map:
        return prepare_scope_descriptions(value, root)

    # Names in these maps are wire identifiers, even when they resemble annotations.
    if is_name_map(key):
        return prepare_named_entries(value, root)
    return prepare_object(value, root)


def prepare_scope_descriptions(scopes: Definition, root: Definition) -> Definition:
    """Return the OAuth scope map with private documentation replaced.

    Args:
        scopes: Scope identifiers mapped to descriptions, possibly empty.
        root: Validated document used for any non-string value outside the OAuth contract.
    """
    # Scope names are request data. Only their descriptions are replaceable.
    return {name: public_description(text) if isinstance(text, str) else prepare_value(text, root, field=name) for name, text in scopes.items()}


def prepare_paths(paths: Definition, root: Definition) -> Definition:
    """Return the path map after checking literal URLs and removing unsupported extensions.

    Args:
        paths: Validated map of routes and optional specification extensions.
        root: Validated document for resolving local references.

    Raises:
        BrowserError: A path contains recognizable private text.
    """
    # Check decoded URL text, but keep the original path spelling for requests.
    route_names = (path for path in paths if path.startswith("/"))
    private_routes = (private_text(unquote(path)) for path in route_names)
    has_private_route = any(private_routes)
    if has_private_route:
        raise BrowserError("Remove private values from OpenAPI paths before generation.")
    return prepare_object(paths, root)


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
    # Basic is also an ordinary adjective. Check for encoded credentials before removing prose.
    if contains_basic_credentials(text):
        return True
    authorization = r"\bbearer\s+\S+"
    credential = r"(?:authorization|cookie|password|secret|session(?:[-_ ]?id)?|token|(?:api|access|private)[-_ ]?key)\s*(?:[:=]|\bis\s+)"
    credential_value = r"\b(?:session[-_ ]?(?:token|id)|api[-_ ]?key|password|secret)\s+\S*[0-9_-]\S*"

    # Record labels also occur in camel case, such as accountId.
    label = r"\b(?:sample|example|account|customer|employee|email|name|address|phone|user|record)(?:[-_ ]?(?:id|number|name|record))?\s*[:=]"
    example = r"\b(?:example|sample)\s+(?:record|value|account)\b|\{\s*[\"']"
    identifier = r"(?<=\S)@\S|\b[a-f0-9]{24,}\b|\beyJ[\w-]+\.[\w-]+\.[\w-]+|\b\d{3}-\d{2}-\d{4}\b"
    patterns = (authorization, credential, credential_value, label, example, identifier)
    matches = (re.search(pattern, text, re.IGNORECASE) for pattern in patterns)
    return any(matches)


def contains_basic_credentials(text: str) -> bool:
    """Return whether a Basic authentication value encodes a username and password.

    Args:
        text: Documentation or contract text, possibly empty or ending in punctuation.
    """
    # Decode only plausible tokens. A word such as "user" can also be valid base64.
    candidates = re.finditer(r"\bbasic\s+([a-z0-9+/]+=*)", text, re.IGNORECASE)
    for candidate in candidates:
        try:
            decoded = base64.b64decode(candidate.group(1), validate=True)
        except binascii.Error:
            continue
        if b":" in decoded:
            return True
    return False


def check_record_values(keyword: str, value: JSONValue) -> None:
    """Raise BrowserError if a constraint would publish a populated record or list.

    Args:
        keyword: One of default, const or enum.
        value: Literal constraint or list of allowed enum values.
    """
    # Check each enum alternative separately for record data.
    is_enum_list = keyword == "enum" and isinstance(value, list)
    alternatives = value if is_enum_list else [value]
    record_checks = (isinstance(entry, (dict, list)) and bool(entry) for entry in alternatives)
    embeds_records = any(record_checks)
    if embeds_records:
        raise BrowserError("Remove record values from OpenAPI defaults and constraints before generation.")


def prepare_named_entries(entries: Definition, root: Definition) -> Definition:
    """Preserve names like example or x-auth and prepare their definitions for publication.

    Args:
        entries: Wire names and their associated values. An empty map stays empty.
        root: Original document for checking references and private constraints.

    Raises:
        BrowserError: A named entry contains an unsafe constraint or private scalar.
    """
    return {name: prepare_value(item, root, field=name) for name, item in entries.items()}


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
        "pathItems",
        "content",
        "variables",
        "encoding",
        "mapping",
        "scopes",
        "dependentSchemas",
        "dependentRequired",
    }


def prepare_value(value: JSONValue, root: Definition, *, field: str = "") -> JSONValue:
    """Copy a value recursively or raise BrowserError if a scalar contains private data.

    Args:
        value: Scalar, array or object in the OpenAPI definition.
        root: Validated document for resolving references.
        field: Name supplied by an enclosing map. Defaults to an empty name.
    """
    # Keep arrays ordered and apply keyword rules only inside definition objects.
    if isinstance(value, list):
        return [prepare_value(item, root) for item in value]
    if isinstance(value, dict):
        return prepare_object(value, root, field)

    # Rewriting executable text would change the generated request.
    contains_private_text = isinstance(value, str) and private_text(value)
    if contains_private_text:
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


def check_operation_values(document: DocumentNode, *, schema: GraphQLSchema | None = None) -> None:
    """Raise BrowserError for embedded data without rewriting the captured request.

    Args:
        document: Parsed named GraphQL operations and their fragments.
        schema: Validated type information, absent by default for captured documents.
    """
    # Scope variable defaults to one operation and the fragments it actually uses.
    operations = separate_operations(document)
    for operation in operations.values():
        types = TypeInfo(schema) if schema is not None else None
        policy = PackageValues(schema=False, types=types)
        visitor = TypeInfoVisitor(types, policy) if types is not None else policy
        visit(operation, visitor)

        # A pagination name cannot justify a value also used as a record identifier.
        unsafe_defaults = policy.numeric_defaults.intersection(policy.non_page_variables)
        if unsafe_defaults:
            raise BrowserError("Supply GraphQL record identifiers through variables without embedded defaults.")


class PackageValues(Visitor):
    """Distinguish replaceable schema documentation from executable GraphQL values."""

    def __init__(self, *, schema: bool, types: TypeInfo | None = None) -> None:
        """Select which kind of GraphQL document the visitor checks.

        Args:
            schema: True for schema definitions, False for executable operations.
            types: Current schema-backed input types, None by default for syntax-only checks.
        """
        super().__init__()
        self.schema = schema
        self.types = types
        self.numeric_defaults: set[str] = set()
        self.non_page_variables: set[str] = set()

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
        # Record uses as well as defaults because a variable can feed several arguments.
        if isinstance(node, VariableNode):
            is_use = not isinstance(parent, VariableDefinitionNode)
            non_page_use = is_use and not pagination_input(parent)
            if non_page_use:
                self.non_page_variables.add(node.name.value)
            return None
        if node.kind in {"int_value", "float_value"}:
            self.check_number(node, parent)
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

    def check_number(self, node: Node, parent: Parent | None) -> None:
        """Reject non-pagination literals and remember defaults for later usage checks.

        Args:
            node: Integer or float literal in a declaration or executable operation.
            parent: Enclosing input, if present. An unknown input raises BrowserError.
        """
        # An ID may accept integers on the wire but does not describe a page size.
        input_type = self.types.get_input_type() if self.types is not None else None
        integer_input = input_type is None or str(input_type) in {"Int", "Int!"}
        is_page_setting = isinstance(node, IntValueNode) and integer_input and pagination_input(parent)
        if not is_page_setting:
            raise BrowserError("Supply GraphQL numeric input through variables instead of embedding record values.")
        if isinstance(parent, VariableDefinitionNode):
            self.numeric_defaults.add(parent.variable.name.value)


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
