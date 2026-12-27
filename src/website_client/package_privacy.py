"""Prepare definitions for package publication while keeping the original inputs for hashing."""

import base64
import binascii
import math
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from fractions import Fraction
from itertools import chain, product
from typing import Literal, TypeAlias, TypeGuard
from urllib.parse import unquote

from graphql import (
    ArgumentNode,
    DirectiveNode,
    DocumentNode,
    EnumValueDefinitionNode,
    EnumValueNode,
    GraphQLSchema,
    InputValueDefinitionNode,
    IntValueNode,
    NameNode,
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
from .definitions import openapi_document, openapi_path_operations
from .discovery_manifest.wire_format import JSONValue
from .private_fields import credential_field, private_field

Definition: TypeAlias = dict[str, JSONValue]
Parent: TypeAlias = Node | tuple[Node, ...]
ObjectContext: TypeAlias = Literal[
    "document",
    "components",
    "security_scheme",
    "oauth_flows",
    "oauth_flow",
    "paths",
    "callback",
    "response",
    "link",
    "server",
    "server_variable",
    "schema",
    "schema_annotation",
    "nested",
]
InputPrivacy: TypeAlias = Literal["credential", "account", "public"]
NumericKind: TypeAlias = Literal["nonnumeric", "integer", "number"]
AssignmentSeparator: TypeAlias = Literal["=", ":"]
PatternApplicability: TypeAlias = Literal["match", "possible", "no_match"]
MAX_LINK_PATTERN_LENGTH = 256
MAX_LITERAL_FIELD_PATTERN_LENGTH = 512
MAX_LITERAL_FIELD_ALTERNATIVES = 128
MAX_SERVER_URL_COMBINATIONS = 256
SERVER_URL_SLOT = re.compile(r"\{([^{}\s]+)\}")


class LiteralPatternLimitError(ValueError):
    """Indicate that a literal field pattern exceeded the supported inspection limit."""


@dataclass
class LiteralPatternBranch:
    """Track completed alternatives and the current name prefixes within one regex group."""

    completed: list[str]
    prefixes: list[str]


@dataclass(frozen=True)
class LinkTarget:
    """Pair an operation with the path item that declares its shared parameters."""

    operation: Definition
    path_item: Definition


@dataclass(frozen=True)
class NumericBound:
    """Store one numeric limit and whether the schema permits the limit itself."""

    value: int | float
    inclusive: bool


@dataclass(frozen=True)
class NumericRange:
    """Carry the numeric kind, interval and divisibility step for one schema branch."""

    kind: NumericKind = "number"
    lower: NumericBound | None = None
    upper: NumericBound | None = None
    step: Fraction | None = None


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
        context: OpenAPI object role, including schema and opaque schema annotation, or nested object (default).

    Raises:
        BrowserError: The object contains a private value that cannot be omitted safely.
    """
    # Dynamic references can change targets with scope and cannot use ordinary local resolution.
    has_dynamic_reference = context == "schema" and "$dynamicRef" in definition
    if has_dynamic_reference:
        raise BrowserError("Replace unsupported OpenAPI dynamic references before generation.")

    # A schema annotation cannot override the wire name or erase inherited privacy.
    privacy = effective_privacy(definition, root, field)
    if privacy != "public":
        is_credential_container = privacy == "credential"
        check_private_constraints(definition, root, credential_container=is_credential_container)

    # A callback's expression keys can name literal URLs.
    if context == "callback":
        callback_urls = (name for name in definition if not name.startswith("x-"))
        check_public_wire_keys(callback_urls, location="callback URLs", is_private_key=private_callback_url)

    # A link can carry literal request data outside any parameter schema.
    is_link = context == "link"
    if is_link:
        check_link_inputs(definition, root)

    # Route and callback keys were already checked with their declared runtime syntax.
    has_keyword_names = context not in {"paths", "callback"}

    # Skip entire examples before inspecting their contents as contract values.
    entries = definition.items()
    retained = ((key, value) for key, value in entries if keep_keyword(key, value))
    result = {}
    for key, value in retained:
        has_private_keyword = has_keyword_names and private_wire_key(key)
        if has_private_keyword:
            raise BrowserError("Remove private values from OpenAPI keyword names before generation.")
        is_request_data = is_link and key in {"parameters", "requestBody"}
        is_server_url = context == "server" and key == "url" and isinstance(value, str)
        is_server_variables = context == "server" and key == "variables" and isinstance(value, dict)
        is_server_choice = context == "server_variable" and key in {"default", "enum"}
        if is_request_data or is_server_choice:
            result[key] = value
        elif is_server_url:
            result[key] = prepare_server_url(value, definition)
        elif is_server_variables:
            result[key] = prepare_server_variables(value, root, url=definition["url"])
        else:
            result[key] = prepare_keyword(key, value, root, context=context)
    return result


def prepare_server_variables(variables: Definition, root: Definition, *, url: str) -> Definition:
    """Prepare variable metadata while leaving checked URI values in their original form.

    Args:
        variables: Declared Server Variable Objects, including any unused names.
        root: Validated definition used by the ordinary annotation checks.
        url: Template from the same Server Object. Its expansions are checked before publication.
    """
    # Only variables used by the template receive URI semantics.
    check_public_wire_keys(variables, location="server variable names")
    used_names = server_url_fields(url)
    prepared = {}
    for name, variable in variables.items():
        context = "server_variable" if name in used_names else "nested"
        prepared[name] = prepare_value(variable, root, field=name, context=context)
    return prepared


def server_url_fields(url: str, *, slot_pattern: re.Pattern[str] = SERVER_URL_SLOT) -> tuple[str, ...]:
    """Return distinct raw placeholder names in first occurrence order.

    Args:
        url: Server URL before replacing variables.
        slot_pattern: Pattern for raw placeholders, with the name in the first group.
    """
    return tuple(dict.fromkeys(slot_pattern.findall(url)))


def effective_privacy(schema: Definition, root: Definition, field: str) -> InputPrivacy:
    """Return the strongest privacy classification declared for the same value.

    Args:
        schema: OpenAPI object that can declare its name or format or delegate to another schema.
        root: Validated document containing bundled references.
        field: Wire name from the enclosing map, possibly empty.

    Raises:
        BrowserError: A reference could not be resolved in the document.
    """
    # Credential objects restrict their member values too. Account properties have independent meanings.
    if credential_field(field):
        return "credential"
    has_account_value = private_field(field)

    # Alternatives and references can constrain the enclosing value directly.
    candidates = walk_input_schemas(schema, root, children=same_value_schemas)
    for candidate in candidates:
        privacy = declared_privacy(candidate)
        if privacy == "credential":
            return "credential"
        if privacy == "account":
            has_account_value = True
    return "account" if has_account_value else "public"


def declared_privacy(schema: Definition) -> InputPrivacy:
    """Return the privacy indicated by this definition's name, format or reference target.

    Args:
        schema: One validated OpenAPI object, which may have none of those declarations.
    """
    # Ignore empty and non-string annotations. The reference can still name a private schema.
    names = (schema.get("name"), reference_field_name(schema.get("$ref")))
    string_names = (name for name in names if isinstance(name, str))
    named_fields = tuple(name for name in string_names if name)
    credential_names = (credential_field(name) for name in named_fields)
    has_credential_format = schema.get("format") == "password"
    is_credential = has_credential_format or any(credential_names)
    if is_credential:
        return "credential"

    # Account names and email formats constrain the value without classifying unrelated properties.
    private_names = (private_field(name) for name in named_fields)
    has_email_format = schema.get("format") == "email"
    is_account_value = has_email_format or any(private_names)
    return "account" if is_account_value else "public"


def reference_field_name(reference: JSONValue) -> str:
    """Return the declared name of a referenced schema or parameter, or an empty string.

    Args:
        reference: Value of the optional $ref keyword, with None when absent.
    """
    if not isinstance(reference, str):
        return ""
    keys = local_pointer_keys(reference)
    # Only maps of field and schema declarations give the final pointer token a name.
    declaration_maps = {"schemas", "properties", "$defs", "definitions", "parameters", "headers"}
    has_named_parent = len(keys) >= 2 and keys[-2] in declaration_maps
    return keys[-1] if has_named_parent else ""


def same_value_schemas(schema: Definition, root: Definition) -> Iterator[Definition]:
    """Yield referenced, composed and dependent schemas that apply to the enclosing value.

    Args:
        schema: Current OpenAPI object. A schema with no related definitions yields nothing.
        root: Validated document used to resolve bundled references. Broken references raise BrowserError.
    """
    # References and parameter wrappers delegate the schema for the whole value.
    yield from referenced_object(schema, root)
    for key in ("schema", "then", "else"):
        child = schema.get(key)
        if isinstance(child, dict):
            yield child

    # Composition applies each alternative to the enclosing value.
    for key in ("allOf", "anyOf", "oneOf"):
        alternatives = schema.get(key)
        if isinstance(alternatives, list):
            schemas = (alternative for alternative in alternatives if isinstance(alternative, dict))
            yield from schemas

    # A property triggers its dependent schema, which applies to the whole object.
    for key in ("dependentSchemas", "dependencies"):
        dependencies = schema.get(key)
        if isinstance(dependencies, dict):
            schemas = (dependent for dependent in dependencies.values() if isinstance(dependent, dict))
            yield from schemas


def check_private_constraints(schema: Definition, root: Definition, *, credential_container: bool) -> None:
    """Raise BrowserError if a private input embeds a literal or singleton numeric range.

    Args:
        schema: Definition for a private name or format.
        root: Original validated definition containing referenced components.
        credential_container: True to also check named properties of a credential object.
            False for private account objects whose unrelated properties can have public constraints.
    """
    # Deleting a constraint would change which requests the client accepts.
    children = credential_schemas if credential_container else input_schemas
    candidates = walk_input_schemas(schema, root, children=children)
    literal_keywords = {"default", "const", "enum", "pattern"}
    embedded_constraints = (not literal_keywords.isdisjoint(candidate) for candidate in candidates)
    has_embedded_constraints = any(embedded_constraints) or has_private_numeric_value(schema, root, credential_container=credential_container)
    if has_embedded_constraints:
        raise BrowserError("Remove private defaults and constraints from the OpenAPI contract before generation.")


def has_private_numeric_value(schema: Definition, root: Definition, *, credential_container: bool) -> bool:
    """Return whether a private value or member is fixed by numeric bounds.

    Args:
        schema: One private input schema.
        root: Validated document used for bundled references.
        credential_container: True to include named members of a credential.
    """
    # Same-value branches inherit bounds. Independent member values start without them.
    pending = [(schema, NumericRange())]
    visited: set[tuple[int, NumericRange]] = set()
    while pending:
        current, inherited = pending.pop()
        identity = (id(current), inherited)
        if identity in visited:
            continue
        visited.add(identity)

        # A reference and each allOf branch constrain the same value. Optional branches are separate.
        definitions = tuple(walk_input_schemas(current, root, children=required_numeric_schemas))
        resolved = numeric_range(definitions, inherited)
        if has_single_numeric_value(resolved):
            return True
        pending.extend((child, resolved) for child in same_value_schemas(current, root))

        # Predicates inspect a value but do not add their bounds to the surrounding branch.
        predicate_range = NumericRange(kind=resolved.kind)
        pending.extend((test, predicate_range) for test in private_value_tests(current))
        members = nested_input_schemas(current, credential_container=credential_container)
        pending.extend((member, NumericRange()) for member in members)
    return False


def required_numeric_schemas(schema: Definition, root: Definition) -> Iterator[Definition]:
    """Yield schemas whose numeric constraints must apply together.

    Args:
        schema: Current schema, possibly with composition or references.
        root: Validated document for resolving local references.
    """
    # A single alternative is required. Sibling alternatives with distinct choices are not.
    yield from required_value_schemas(schema, root)
    for keyword in ("anyOf", "oneOf"):
        alternatives = schema.get(keyword)
        has_single_schema = isinstance(alternatives, list) and len(alternatives) == 1 and isinstance(alternatives[0], dict)
        if has_single_schema:
            yield alternatives[0]


def numeric_range(definitions: tuple[Definition, ...], inherited: NumericRange) -> NumericRange:
    """Return the tightest numeric interval for this branch.

    Args:
        definitions: Unconditionally applicable schemas for the same value.
        inherited: Type, bounds and divisibility already imposed on the enclosing value.
    """
    # Use the strictest lower and upper bounds, including openness at equal endpoints.
    lower_bounds = (bound for item in definitions for bound in numeric_bounds(item, "minimum", "exclusiveMinimum"))
    upper_bounds = (bound for item in definitions for bound in numeric_bounds(item, "maximum", "exclusiveMaximum"))
    inherited_lower = () if inherited.lower is None else (inherited.lower,)
    inherited_upper = () if inherited.upper is None else (inherited.upper,)
    lower = max(chain(inherited_lower, lower_bounds), key=lambda bound: (bound.value, not bound.inclusive), default=None)
    upper = min(chain(inherited_upper, upper_bounds), key=lambda bound: (bound.value, bound.inclusive), default=None)
    kind = numeric_kind(definitions, inherited.kind)
    step = numeric_step(definitions, inherited.step)
    return NumericRange(kind=kind, lower=lower, upper=upper, step=step)


def numeric_kind(definitions: tuple[Definition, ...], inherited: NumericKind) -> NumericKind:
    """Return the numeric type shared by a value's unconditional constraints.

    Args:
        definitions: Current schema and unconditional references and composition branches.
        inherited: Numeric type already imposed on the same value by its enclosing schema.
    """
    # Bounds on a string schema remain inapplicable even inside a child that omits its type.
    nonnumeric_types = (excludes_numeric_values(item.get("type")) for item in definitions)
    if inherited == "nonnumeric" or any(nonnumeric_types):
        return "nonnumeric"
    integer_types = (has_integer_number_type(item.get("type")) for item in definitions)
    return "integer" if inherited == "integer" or any(integer_types) else "number"


def numeric_step(definitions: tuple[Definition, ...], inherited: Fraction | None) -> Fraction | None:
    """Return the common multiple imposed by the branch, or None when unrestricted.

    Args:
        definitions: Schemas that apply to the same value together.
        inherited: Positive divisibility step from the enclosing branch, or None.
    """
    # Use exact decimal arithmetic so a floating-point rounding error cannot hide a singleton.
    values = (item.get("multipleOf") for item in definitions)
    positive_values = (value for value in values if is_finite_bound(value) and value > 0)
    step = inherited
    for value in positive_values:
        divisor = Fraction(str(value))
        if step is None:
            step = divisor
        else:
            numerator = math.lcm(step.numerator, divisor.numerator)
            denominator = math.gcd(step.denominator, divisor.denominator)
            step = Fraction(numerator, denominator)
    return step


def has_single_numeric_value(bounds: NumericRange) -> bool:
    """Return whether the applicable endpoints admit one numeric value.

    Args:
        bounds: Effective kind, interval and divisibility step for one branch.
    """
    lower = bounds.lower
    upper = bounds.upper
    can_check = bounds.kind != "nonnumeric" and lower is not None and upper is not None
    if not can_check:
        return False

    # The integer multiples of a reduced fraction are multiples of its numerator.
    step = bounds.step
    if bounds.kind == "integer":
        step = Fraction(1) if step is None else Fraction(step.numerator)
    if step is None:
        return lower.value == upper.value and lower.inclusive and upper.inclusive

    # Count indices of the first and last permitted multiples without enumerating values.
    lower_index = Fraction(str(lower.value)) / step
    upper_index = Fraction(str(upper.value)) / step
    first = math.ceil(lower_index) if lower.inclusive else math.floor(lower_index) + 1
    last = math.floor(upper_index) if upper.inclusive else math.ceil(upper_index) - 1
    return first == last


def excludes_numeric_values(value: JSONValue) -> bool:
    """Return whether an explicit schema type excludes both integer and number values.

    Args:
        value: OpenAPI type name or array of types. None leaves the type unspecified.
    """
    if isinstance(value, list):
        numeric_types = (kind in ("integer", "number") for kind in value)
        return not any(numeric_types)
    return isinstance(value, str) and value not in {"integer", "number"}


def has_integer_number_type(value: JSONValue) -> bool:
    """Return whether a schema limits its numeric values to integers.

    Args:
        value: The schema's type keyword, or None when absent.
    """
    if not isinstance(value, list):
        return value == "integer"
    numeric_types = [kind for kind in value if kind in ("integer", "number")]
    return numeric_types == ["integer"]


def numeric_bounds(schema: Definition, inclusive_key: str, exclusive_key: str) -> Iterator[NumericBound]:
    """Yield finite limits on one side of a numeric range for OpenAPI 3.0 or 3.1.

    Args:
        schema: Current schema with optional numeric endpoints.
        inclusive_key: Keyword for an ordinarily inclusive limit, minimum or maximum.
        exclusive_key: Related exclusive keyword. It is a Boolean flag in OpenAPI 3.0.
    """
    inclusive = schema.get(inclusive_key)
    exclusive = schema.get(exclusive_key)
    if is_finite_bound(inclusive):
        yield NumericBound(value=inclusive, inclusive=exclusive is not True)
    if is_finite_bound(exclusive):
        yield NumericBound(value=exclusive, inclusive=False)


def is_finite_bound(value: JSONValue) -> TypeGuard[int | float]:
    """Return whether a value is a finite numeric endpoint, excluding Boolean flags.

    Args:
        value: Parsed schema keyword value or None if absent.
    """
    is_integer = type(value) is int
    is_finite_float = isinstance(value, float) and math.isfinite(value)
    return is_integer or is_finite_float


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
    """Yield schemas governing the input, its unnamed members and its decoded content.

    Args:
        schema: Current private input or one of its alternatives.
        root: Validated document for resolving bundled references. Invalid pointers raise BrowserError.
    """
    yield from same_private_value_schemas(schema, root)
    yield from nested_input_schemas(schema, credential_container=False)


def same_private_value_schemas(schema: Definition, root: Definition) -> Iterator[Definition]:
    """Yield related schemas that inspect the same private value.

    Args:
        schema: Current schema, possibly containing conditional tests.
        root: Validated document for resolving local references.
    """
    # References and conditional tests still describe the enclosing value rather than a member.
    yield from same_value_schemas(schema, root)
    yield from private_value_tests(schema)


def private_value_tests(schema: Definition) -> Iterator[Definition]:
    """Yield conditional tests applied to the same value without imposing their bounds.

    Args:
        schema: Current schema, possibly declaring if or not.
    """
    for key in ("not", "if"):
        child = schema.get(key)
        if isinstance(child, dict):
            yield child


def nested_input_schemas(schema: Definition, *, credential_container: bool) -> Iterator[Definition]:
    """Yield member schemas that can have a different numeric type from their parent.

    Args:
        schema: Current schema for a container or encoded value.
        credential_container: True to include named credential properties.
    """
    # Unnamed children and decoded content share the enclosing field's privacy.
    child_keywords = (
        "items",
        "additionalProperties",
        "unevaluatedItems",
        "unevaluatedProperties",
        "propertyNames",
        "contains",
        "contentSchema",
    )
    for key in child_keywords:
        child = schema.get(key)
        if isinstance(child, dict):
            yield child

    # Alternatives and media types can each supply a separate constraint.
    for key in ("prefixItems", "content", "patternProperties"):
        children = schema.get(key)
        if not isinstance(children, (dict, list)):
            continue
        candidates = children.values() if isinstance(children, dict) else children
        child_schemas = (item for item in candidates if isinstance(item, dict))
        yield from child_schemas
    if credential_container:
        yield from credential_members(schema)


def credential_schemas(schema: Definition, root: Definition) -> Iterator[Definition]:
    """Yield child schemas whose values are part of the same credential.

    Args:
        schema: Credential object or one of its alternatives.
        root: Validated document used to resolve bundled references.
    """
    # A named member such as value holds credential data within a credential object.
    yield from input_schemas(schema, root)
    yield from credential_members(schema)


def credential_members(schema: Definition) -> Iterator[Definition]:
    """Yield named member schemas that can hold part of a credential.

    Args:
        schema: Current credential object, possibly without named properties.
    """
    properties = schema.get("properties")
    if isinstance(properties, dict):
        members = (member for member in properties.values() if isinstance(member, dict))
        yield from members


def local_schema(root: Definition, reference: str) -> Definition | bool:
    """Return a bundled object or boolean schema, hiding any invalid reference in the error.

    Args:
        root: Original OpenAPI document.
        reference: Local JSON pointer beginning with #/.

    Raises:
        BrowserError: The pointer does not resolve to a bundled object or boolean schema.
    """
    # Traverse only the validated local document, never a remote resource.
    keys = local_pointer_keys(reference)
    target: JSONValue = root
    try:
        for key in keys:
            if isinstance(target, list):
                target = target[int(key)]
            elif isinstance(target, dict):
                target = target[key]
            else:
                raise ValueError
        if isinstance(target, (dict, bool)):
            return target
    except (IndexError, KeyError, ValueError):
        pass
    raise BrowserError("Check the bundled OpenAPI schema references before generation.")


def referenced_object(definition: Definition, root: Definition) -> Iterator[Definition]:
    """Yield only the object selected by a local reference, if there is one.

    Args:
        definition: Object possibly declaring a bundled $ref.
        root: Validated document in which to resolve it.
    """
    # Boolean schemas contain no members. A nested schema is independent of object identity.
    reference = definition.get("$ref")
    if isinstance(reference, str):
        target = local_schema(root, reference)
        if isinstance(target, dict):
            yield target


def local_pointer_keys(reference: str) -> tuple[str, ...]:
    """Return the decoded tokens of a local JSON pointer.

    Args:
        reference: Local fragment beginning with #/. A single token is a one-element result.
    """
    # Decode the URI fragment before interpreting JSON Pointer's escaped path separators.
    pointer = unquote(reference.removeprefix("#/"))
    segments = pointer.split("/")
    return tuple(part.replace("~1", "/").replace("~0", "~") for part in segments)


def check_link_inputs(link: Definition, root: Definition) -> None:
    """Reject stored request data in a response link without printing the value.

    Args:
        link: OpenAPI link whose parameters and request body may use runtime expressions.
        root: Validated document containing local operations and schemas.

    Raises:
        BrowserError: A link would send stored private data.
    """
    # Links without inputs cannot carry a stored request value.
    if "parameters" not in link and "requestBody" not in link:
        return
    targets = link_targets(link, root)
    parameters = link.get("parameters")
    if isinstance(parameters, dict):
        check_public_wire_keys(parameters, location="link input names")
        for name, value in parameters.items():
            schemas = linked_parameters(targets, name, root)
            check_link_value(value, name, root=root, schemas=schemas, target_known=bool(targets))
    if "requestBody" in link:
        body_schemas = linked_body_schemas(targets, root)
        check_link_value(link["requestBody"], root=root, schemas=body_schemas, target_known=bool(targets))


def link_targets(link: Definition, root: Definition) -> tuple[LinkTarget, ...]:
    """Return operations matching the link's local reference or operation ID, or an empty tuple.

    Args:
        link: Validated Link object. External references yield no local matches.
        root: Validated document used for local references.
    """
    # Use object identity for pointers so the owning path supplies its shared parameters.
    reference = link.get("operationRef")
    if isinstance(reference, str):
        if not reference.startswith("#/"):
            return ()
        operation = local_schema(root, reference)
        matches = (target for target in link_operations(root) if target.operation is operation)
        return tuple(matches)
    operation_id = link.get("operationId")
    if not isinstance(operation_id, str):
        return ()
    matches = (target for target in link_operations(root) if target.operation.get("operationId") == operation_id)
    return tuple(matches)


def link_operations(root: Definition) -> Iterator[LinkTarget]:
    """Yield local operations together with the path items that declare them.

    Args:
        root: Validated OpenAPI document, possibly without operations.
    """
    # Callback and reusable path items can also be the destination of a Link.
    pending = list(root_link_path_items(root))
    visited: set[int] = set()
    while pending:
        item = pending.pop()
        # Resolve local path aliases before enumerating their operations.
        path_items = walk_input_schemas(item, root, children=same_value_schemas)
        for path_item in path_items:
            identity = id(path_item)
            if identity in visited:
                continue
            visited.add(identity)
            operations = openapi_path_operations(path_item)
            for operation in operations:
                yield LinkTarget(operation, path_item)
                pending.extend(callback_path_items(operation.get("callbacks"), root))


def root_link_path_items(root: Definition) -> Iterator[Definition]:
    """Yield path items that a Link can reach without first traversing an operation.

    Args:
        root: Validated OpenAPI document, possibly lacking paths, webhooks or components.
    """
    # Only the Paths object mixes its route names with extension keys.
    paths = root.get("paths", {})
    routes = (item for name, item in paths.items() if name.startswith("/") and isinstance(item, dict))
    yield from routes

    # Webhooks and reusable components use declared names, including names starting with x-.
    components = root.get("components", {})
    path_maps = (root.get("webhooks"), components.get("pathItems"))
    for mapping in path_maps:
        if isinstance(mapping, dict):
            items = (item for item in mapping.values() if isinstance(item, dict))
            yield from items
    yield from callback_path_items(components.get("callbacks"), root)


def callback_path_items(callbacks: JSONValue, root: Definition) -> Iterator[Definition]:
    """Yield path items declared in a map of local callbacks.

    Args:
        callbacks: Named callback definitions, or None when absent.
        root: Validated document used to resolve callback references.
    """
    if not isinstance(callbacks, dict):
        return
    definitions = (callback for callback in callbacks.values() if isinstance(callback, dict))
    for definition in definitions:
        # Runtime expression keys point to path items. Extensions contain metadata.
        resolved = walk_input_schemas(definition, root, children=same_value_schemas)
        for callback in resolved:
            items = (item for key, item in callback.items() if not key.startswith("x-") and isinstance(item, dict))
            yield from items


def linked_parameters(targets: tuple[LinkTarget, ...], name: str, root: Definition) -> tuple[Definition, ...]:
    """Return matching target parameter definitions, or an empty tuple.

    Args:
        targets: Local matching operations with their shared path parameters.
        name: Parameter name, possibly qualified as query.name or header.name.
        root: Validated document containing bundled parameter definitions.
    """
    # Operation parameters override path parameters with the same location and name.
    selected = []
    for target in targets:
        parameters = operation_parameters(target, root)
        matches = (parameter for (location, field), parameter in parameters.items() if matches_link_parameter(name, location, field))
        for parameter in matches:
            selected.append(parameter)
            selected.extend(linked_media_schemas(parameter))
    return tuple(selected)


def operation_parameters(target: LinkTarget, root: Definition) -> dict[tuple[str, str], Definition]:
    """Return parameters by location and wire name after applying operation overrides.

    Args:
        target: Operation and path item whose parameter declarations apply.
        root: Validated document containing local component parameters.
    """
    parameters = {}
    # A later operation declaration replaces a path-level parameter with the same identity.
    owners = (target.path_item, target.operation)
    for owner in owners:
        for parameter in owner.get("parameters", []):
            resolved = walk_input_schemas(parameter, root, children=referenced_object)
            for candidate in resolved:
                field = candidate.get("name")
                location = candidate.get("in")
                is_named_parameter = isinstance(field, str) and isinstance(location, str)
                if is_named_parameter:
                    wire_name = field.casefold() if location == "header" else field
                    parameters[location, wire_name] = candidate
    return parameters


def matches_link_parameter(key: str, location: str, field: str) -> bool:
    """Return whether a Link key selects the given target parameter.

    Args:
        key: Bare or location-qualified Link parameter key.
        location: Target parameter's OpenAPI location.
        field: Wire name, already case folded for HTTP headers.
    """
    # Header names are case-insensitive. Other parameter identities preserve case.
    selected = key.casefold() if location == "header" else key
    return selected in {field, f"{location}.{field}"}


def linked_body_schemas(targets: tuple[LinkTarget, ...], root: Definition) -> tuple[Definition, ...]:
    """Return target request-body schemas, or an empty tuple for an untyped body.

    Args:
        targets: Local matching operations, which may have no request body.
        root: Validated OpenAPI document used for local request body references.
    """
    # A Link does not specify a media type, so consider every possible request schema.
    schemas = []
    for target in targets:
        body = target.operation.get("requestBody")
        if not isinstance(body, dict):
            continue
        bodies = walk_input_schemas(body, root, children=same_value_schemas)
        for definition in bodies:
            schemas.extend(linked_media_schemas(definition))
    return tuple(schemas)


def linked_media_schemas(definition: Definition) -> Iterator[Definition]:
    """Yield schema objects for a parameter or request body's media types.

    Args:
        definition: Validated OpenAPI object with an optional content map.
    """
    media_types = definition.get("content")
    if not isinstance(media_types, dict):
        return
    media_objects = (media for media in media_types.values() if isinstance(media, dict))
    media_schemas = (media.get("schema") for media in media_objects)
    yield from (schema for schema in media_schemas if isinstance(schema, dict))


def check_link_value(
    value: JSONValue,
    field: str = "",
    *,
    root: Definition,
    schemas: tuple[Definition, ...] = (),
    target_known: bool = True,
) -> None:
    """Raise BrowserError for private link literals while preserving runtime references.

    Args:
        value: Nested link data or scalar request expression.
        field: Enclosing request name. Defaults to an empty name for the top-level payload.
        root: Validated OpenAPI document used for schema references.
        schemas: Matching target definitions, empty when none applies.
        target_known: Whether the link target can be checked locally. Defaults to True.
    """
    # Runtime expressions refer to a future exchange and contain no recorded value.
    if public_link_expression(value):
        return
    if private_link_input(value, field, root, schemas):
        raise BrowserError("Remove private request values from OpenAPI links before generation.")

    # Check every named input, including records inside arrays.
    if isinstance(value, dict):
        check_public_wire_keys(value, location="link input names")
        for name, item in value.items():
            children = link_value_schemas(schemas, root, name)
            check_link_value(item, name, root=root, schemas=children, target_known=target_known)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            children = link_value_schemas(schemas, root, index)
            check_link_value(item, root=root, schemas=children, target_known=target_known)
    else:
        contains_private_text = isinstance(value, str) and private_text(value)
        unsafe_literal = contains_private_text or not target_known
        if unsafe_literal:
            raise BrowserError("Remove private request values from OpenAPI links before generation.")


def private_link_input(value: JSONValue, field: str, root: Definition, schemas: tuple[Definition, ...]) -> bool:
    """Return whether the entire Link value is private, before checking its individual members.

    Args:
        value: Literal Link input that is not a complete runtime expression.
        field: Wire name, possibly empty for a request body.
        root: Validated document used for local schema references.
        schemas: Applicable target definitions, possibly empty.
    """
    # Every member of a credential is private. Each field of an account object has its own meaning.
    if credential_field(field):
        return True
    is_account_name = private_field(field)
    is_object_value = isinstance(value, dict)
    for schema in schemas:
        privacy = effective_privacy(schema, root, field)
        if privacy == "credential":
            return True
        needs_account_check = privacy == "account"
        if needs_account_check:
            is_declared_account_object = is_object_value and link_declares_object(schema, root)
            if not is_declared_account_object:
                return True
    return is_account_name and not schemas


def link_declares_object(schema: Definition, root: Definition) -> bool:
    """Return whether a target schema can describe an account object.

    Args:
        schema: Applicable target definition or wrapper, possibly containing a local reference.
        root: Validated document used to resolve bundled references.
    """
    # Parameter Objects can define the value in a media type instead of a schema field.
    location = schema.get("in")
    is_parameter = location in ("path", "query", "header", "cookie") and isinstance(schema.get("name"), str)
    shape_schemas = (schema, *linked_media_schemas(schema)) if is_parameter else (schema,)
    candidates = (candidate for entry in shape_schemas for candidate in walk_input_schemas(entry, root, children=same_value_schemas))

    # A scalar's properties annotation cannot classify its value as an object.
    for candidate in candidates:
        declared_type = candidate.get("type")
        allows_object_type = isinstance(declared_type, list) and "object" in declared_type
        has_untyped_properties = declared_type is None and isinstance(candidate.get("properties"), dict)
        declares_object = declared_type == "object" or allows_object_type or has_untyped_properties
        if declares_object:
            return True
    return False


def link_value_schemas(schemas: tuple[Definition, ...], root: Definition, member: str | int) -> tuple[Definition, ...]:
    """Return target schemas applicable to one object key or array item in a Link value.

    Args:
        schemas: Definitions for the containing object or array.
        root: Validated document used to resolve referenced and composed schemas.
        member: Object property name or zero-based array index.
    """
    # Parameter wrappers, composition and references can all describe the containing value.
    members = []
    for schema in schemas:
        candidates = walk_input_schemas(schema, root, children=same_value_schemas)
        for candidate in candidates:
            members.extend(link_members(candidate, member, root))
    return tuple(members)


def link_members(schema: Definition, member: str | int, root: Definition) -> Iterator[Definition]:
    """Yield member schemas from one target schema, including fallback constraints.

    Args:
        schema: One OpenAPI schema alternative for the enclosing value.
        member: Object key or zero-based array index.
        root: Validated document used to resolve referenced property declarations.
    """
    if isinstance(member, int):
        yield from link_array_members(schema, member)
        return

    # Literal and pattern declarations can both constrain the same property.
    properties = schema.get("properties", {})
    item = properties.get(member)
    if isinstance(item, dict):
        yield item
    patterns = schema.get("patternProperties", {})
    applicability = [(link_property_match(pattern, member), candidate) for pattern, candidate in patterns.items()]
    possible_schemas = (candidate for match, candidate in applicability if match != "no_match")
    yield from (candidate for candidate in possible_schemas if isinstance(candidate, dict))

    # additionalProperties only considers declarations on the same schema.
    definite_matches = (match == "match" for match, _ in applicability)
    has_local_match = member in properties or any(definite_matches)
    if has_local_match:
        return
    if "additionalProperties" in schema:
        additional = schema["additionalProperties"]
        if isinstance(additional, dict):
            yield additional
        return

    # unevaluatedProperties also considers declarations inherited through definite composition.
    unevaluated = schema.get("unevaluatedProperties")
    needs_fallback = isinstance(unevaluated, dict) and not link_property_evaluated(schema, root, member)
    if needs_fallback:
        yield unevaluated


def link_property_evaluated(schema: Definition, root: Definition, member: str) -> bool:
    """Return whether a Link body key is definitely evaluated by this schema or its unconditional children.

    Args:
        schema: Schema that owns unevaluatedProperties.
        root: Validated document used to resolve local references.
        member: Literal object property name.
    """
    # Optional alternatives may not run, so only an allOf member or a reference can establish coverage.
    schemas = walk_input_schemas(schema, root, children=required_value_schemas)
    member_checks = (has_link_property_rule(candidate, member, includes_fallback=candidate is not schema) for candidate in schemas)
    return any(member_checks)


def required_value_schemas(schema: Definition, root: Definition) -> Iterator[Definition]:
    """Yield directly applied schemas that always evaluate the same value.

    Args:
        schema: Current schema, which can declare a local reference or allOf.
        root: Validated document containing referenced schemas.
    """
    # A local reference and each allOf branch both constrain the enclosing value.
    yield from referenced_object(schema, root)
    alternatives = schema.get("allOf")
    if isinstance(alternatives, list):
        yield from (candidate for candidate in alternatives if isinstance(candidate, dict))


def has_link_property_rule(schema: Definition, member: str, *, includes_fallback: bool) -> bool:
    """Return whether one schema alone applies a definite property rule to a Link key.

    Args:
        schema: A schema known to apply to the enclosing object.
        member: Literal object property name.
        includes_fallback: True for required descendants whose own fallback can evaluate the key.
    """
    # A required child's fallback covers members left over after its other rules.
    child_fallback = schema.get("unevaluatedProperties")
    has_child_fallback = includes_fallback and (child_fallback is True or isinstance(child_fallback, dict))
    has_direct_rule = has_child_fallback or "additionalProperties" in schema or member in schema.get("properties", {})
    if has_direct_rule:
        return True
    patterns = schema.get("patternProperties", {})
    matches = (link_property_match(pattern, member) == "match" for pattern in patterns)
    return any(matches)


def link_array_members(schema: Definition, index: int) -> Iterator[Definition]:
    """Yield schemas that can classify the item at an array index.

    Args:
        schema: One target array schema, possibly containing tuple or membership rules.
        index: Zero-based index of a literal Link item.
    """
    # The Link does not identify which entry satisfies a membership rule.
    member_rule = schema.get("contains")
    if isinstance(member_rule, dict):
        yield member_rule

    # Apply the tuple slot or the rule for entries beyond the declared slots.
    prefixes = schema.get("prefixItems", [])
    item = prefixes[index] if index < len(prefixes) else schema.get("items", schema.get("unevaluatedItems"))
    if isinstance(item, dict):
        yield item


def link_property_match(pattern: str, name: str, *, max_pattern_length: int = MAX_LINK_PATTERN_LENGTH) -> PatternApplicability:
    """Classify a Link body key as matching, not matching or possibly matching a pattern.

    Args:
        pattern: The target schema's property-name regex.
        name: Wire name in the Link request body.
        max_pattern_length: Maximum number of pattern characters to inspect. Defaults to 256.

    Returns:
        A possible match keeps both the pattern and fallback privacy checks in scope.
    """
    # A name with line terminators can differ between regex engines even on anchors.
    if len(pattern) > max_pattern_length:
        return "possible"
    terminators = (character in "\r\n\u2028\u2029" for character in name)
    if any(terminators):
        return "possible"

    # JSON input may represent the same character as one code point or a surrogate pair.
    if has_uncertain_utf16_width(name):
        return "possible"

    # String comparisons cover exact names and literal alternatives without regex evaluation.
    is_anchored = pattern.startswith("^") and pattern.endswith("$")
    if is_anchored:
        try:
            names = literal_field_suffixes(pattern, max_pattern_length=max_pattern_length, allow_outer_alternation=False)
        except LiteralPatternLimitError:
            return "possible"
        if names:
            return "match" if name in names else "no_match"
    literal = literal_pattern_text(pattern)
    if literal is not None:
        return "match" if literal in name else "no_match"

    # Execute only one allowlisted atom with at most one repetition. Other syntax stays uncertain.
    if not is_anchored:
        return "possible"
    atom = pattern[1:-1]
    return bounded_atom_match(atom, name)


def has_uncertain_utf16_width(name: str) -> bool:
    """Return whether Python and ECMAScript can count the key's characters differently.

    Args:
        name: Property key, possibly including surrogate code points from escaped JSON.
    """
    # A surrogate may represent half a character. Other non-BMP characters use two UTF-16 units.
    first_surrogate = 0xD800
    last_surrogate = 0xDFFF
    largest_single_unit = 0xFFFF
    codepoints = (ord(character) for character in name)
    variable_width = (first_surrogate <= codepoint <= last_surrogate or codepoint > largest_single_unit for codepoint in codepoints)
    return any(variable_width)


def bounded_atom_match(atom: str, name: str) -> PatternApplicability:
    """Evaluate an anchored single atom of the safe regex subset, or return possible.

    Args:
        atom: Pattern between the anchors, possibly outside the allowlisted grammar.
        name: Property key with no line terminators.
    """
    # A single dot, shorthand or simple character class has no nested backtracking.
    safe_atom = re.fullmatch(r"(?:\.|\\[dDsSwW]|\[\^?[A-Za-z0-9_-]+\])[*+?]?", atom)
    if safe_atom is None:
        return "possible"
    may_disagree_on_whitespace = not name.isascii() and atom.startswith(("\\s", "\\S"))
    if may_disagree_on_whitespace:
        return "possible"
    try:
        matches_ascii = re.fullmatch(atom, name, re.ASCII) is not None
        matches_unicode = re.fullmatch(atom, name) is not None
    except re.error:
        return "possible"
    if matches_ascii != matches_unicode:
        return "possible"
    return "match" if matches_ascii else "no_match"


def public_link_expression(value: JSONValue) -> bool:
    """Return whether a link value is a runtime expression without stored private text.

    Args:
        value: Link input. Only complete OpenAPI runtime expressions in strings qualify.
    """
    if not isinstance(value, str):
        return False

    # Whole-exchange expressions cannot carry a suffix. Field selectors still need a privacy check.
    is_exchange_value = value in {"$url", "$method", "$statusCode"}
    if is_exchange_value:
        return True
    exchange_field = re.fullmatch(
        r"\$(?:request|response)\.(?:body(?:#(?:/\S*)?)?|(?:header|query|path)\.[\w.-]+)",
        value,
    )
    return exchange_field is not None and not private_wire_key(value)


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

    # Required property entries are wire names, even when they contain a colon.
    is_required_list = context == "schema" and key == "required" and isinstance(value, list)
    if is_required_list:
        return prepare_property_names(value)

    # A validation regex carries operators as well as literal text.
    is_pattern = key == "pattern" and isinstance(value, str)
    if is_pattern:
        if private_pattern_key(value):
            raise BrowserError("Remove private values from OpenAPI patterns before generation.")
        return value

    # URLs have URI delimiters and percent encoding, unlike description text.
    url_keywords = {"url", "authorizationUrl", "tokenUrl", "refreshUrl", "openIdConnectUrl", "operationRef", "externalValue"}
    is_url = key in url_keywords and isinstance(value, str)
    if is_url:
        return prepare_openapi_url(value)

    # Actual references carry pointer names rather than prose. Annotation payloads remain literal data.
    is_local_pointer = context != "schema_annotation" and key == "$ref" and isinstance(value, str)
    if is_local_pointer:
        check_public_wire_keys(local_pointer_keys(value), location="reference names")
        return value

    # Opaque annotations retain the literal checks above without acquiring schema semantics.
    if context == "schema_annotation":
        is_opaque_name_map = isinstance(value, dict) and (key == "patternProperties" or is_name_map(key))
        if is_opaque_name_map:
            key_check = private_pattern_key if key == "patternProperties" else None
            return prepare_named_entries(value, root, context=context, is_private_key=key_check)
        return prepare_value(value, root, field=key, context=context)

    # Server URLs can contain variables declared on each server object.
    is_server_list = key == "servers" and isinstance(value, list)
    if is_server_list:
        return [prepare_value(server, root, context="server") for server in value]

    if context == "schema":
        return prepare_schema_keyword(key, value, root)
    if key == "schema":
        return prepare_value(value, root, context="schema")

    # Security requirements are a list of maps keyed by scheme names.
    is_security_list = key == "security" and isinstance(value, list)
    if is_security_list:
        for requirement in value:
            check_security_requirement(requirement)
        return value
    if isinstance(value, dict):
        return prepare_keyword_object(key, value, root, context=context)
    return prepare_value(value, root)


def prepare_openapi_url(url: str, *, allows_template: Callable[[str], bool] | None = None) -> str:
    """Return a validated executable URL unchanged after checking private literals.

    Args:
        url: Original OpenAPI URL or relative reference, possibly percent-encoded.
        allows_template: Optional query confirming a declared template variable. Defaults to None.

    Raises:
        BrowserError: A URL contains a recognizable private value, which is omitted from the error.
    """
    if private_url(url, allows_template=allows_template):
        raise BrowserError("Remove private values from OpenAPI URLs before generation.")
    return url


def private_url(url: str, *, allows_template: Callable[[str], bool] | None = None, is_route: bool = False) -> bool:
    """Return whether a URL or path contains a recognizable private literal.

    Args:
        url: Original OpenAPI URL, route or callback expression, possibly percent-encoded.
        allows_template: Confirm a complete raw runtime placeholder. Defaults to None.
        is_route: True when this is an OpenAPI Paths key and even leading slashes are path text.
            Defaults to False for URLs and URI references.
    """
    if private_wire_key(url, allows_template=allows_template):
        return True

    # Keep template braces in the path/query/fragment, including JSON Pointer fragments inside expressions.
    authority = r"^(?:[A-Za-z][A-Za-z0-9+.-]*:)?//[^/?#{}]*"
    relative = url if is_route else re.sub(authority, "", url)
    if contains_private_assignment(relative, allows_template=allows_template, separator=":"):
        return True

    # Inspect decoded assignments without promoting an encoded brace to template syntax.
    decoded = decode_wire_assignments(normalize_percent_escapes(relative))
    has_decoded_label = decoded != relative and contains_private_assignment(decoded, allows_template=allows_template, separator=":")
    return has_decoded_label or private_credential_text(unquote(relative), label_separators="")


def prepare_property_names(names: list[JSONValue]) -> list[JSONValue]:
    """Return a required-name list unchanged after checking its wire identifiers.

    Args:
        names: Validated property-name list, possibly empty.

    Raises:
        BrowserError: A name contains a recognizable private identifier.
    """
    wire_names = (name for name in names if isinstance(name, str))
    check_public_wire_keys(wire_names, location="required property names")
    return names


def prepare_schema_keyword(key: str, value: JSONValue, root: Definition) -> JSONValue:
    """Prepare a Schema Object keyword or check its custom annotation payload.

    Args:
        key: Retained schema keyword, including arbitrary OpenAPI 3.1 annotations.
        value: Parsed keyword value.
        root: Validated document used for local references.
    """
    # In OpenAPI 3.1 a schema identifier is a URI reference. An annotation named $id is ordinary data.
    is_schema_identifier = key == "$id" and isinstance(value, str) and str(root["openapi"]).startswith("3.1.")
    if is_schema_identifier:
        return prepare_openapi_url(value)

    # Only known schema-valued keywords confer schema semantics on their children.
    schema_values = {
        "allOf",
        "anyOf",
        "oneOf",
        "not",
        "if",
        "then",
        "else",
        "items",
        "prefixItems",
        "contains",
        "additionalItems",
        "additionalProperties",
        "unevaluatedItems",
        "unevaluatedProperties",
        "propertyNames",
        "contentSchema",
    }
    if key in schema_values:
        return prepare_value(value, root, context="schema")
    if isinstance(value, dict):
        schema_maps = {"properties", "$defs", "definitions", "dependentSchemas"}
        if key in schema_maps:
            return prepare_named_entries(value, root, context="schema")
        if key == "patternProperties":
            return prepare_pattern_properties(value, root)
        if key in {"dependentRequired", "dependencies"}:
            return prepare_property_dependencies(value, root)

    # OpenAPI defines the structure of these schema metadata objects.
    if key in {"discriminator", "xml", "externalDocs"}:
        return prepare_value(value, root)

    # A custom keyword supplies the field name for annotations stored as scalar values.
    return prepare_value(value, root, field=key, context="schema_annotation")


def prepare_server_url(url: str, server: Definition, *, max_combinations: int = MAX_SERVER_URL_COMBINATIONS) -> str:
    """Return the original URL after checking its template and allowed expansions.

    Args:
        url: Original server URL or URL template.
        server: Validated Server Object with an optional variables map.
        max_combinations: Maximum distinct variable selections to inspect, default 256.

    Raises:
        BrowserError: An original or expanded URI contains private data, or the limit is exceeded.
    """
    # Validate concrete values in the URI position where clients will use them.
    variables = server.get("variables", {})
    prepare_openapi_url(url, allows_template=lambda name: name in variables)
    for expanded in server_url_expansions(url, variables, max_combinations=max_combinations):
        prepare_openapi_url(expanded)
        if private_sample_text(unquote(expanded)):
            raise BrowserError("Remove private values from OpenAPI URLs before generation.")
    return url


def server_url_expansions(url: str, variables: Definition, *, max_combinations: int, slot_pattern: re.Pattern[str] = SERVER_URL_SLOT) -> Iterator[str]:
    """Yield one URI per combination of declared values for its referenced variables.

    Args:
        url: Original server URI with zero or more raw variable placeholders.
        variables: Declared Server Variable Objects, each with a default and optional enum.
        max_combinations: Maximum number of selections, enforced before rendering any.
        slot_pattern: Pattern for raw placeholders, with the name in the first group.

    Raises:
        BrowserError: The referenced variable choices exceed the inspection limit.
    """
    # Use the same value for each occurrence of a variable, including repeated placeholders.
    names = [name for name in server_url_fields(url, slot_pattern=slot_pattern) if name in variables]
    if not names:
        return

    # Check the whole URI so adjacent substitutions cannot hide a private value.
    choices = [tuple(dict.fromkeys([variables[name]["default"], *variables[name].get("enum", [])])) for name in names]
    combination_count = math.prod(len(options) for options in choices)
    if combination_count > max_combinations:
        raise BrowserError("Reduce OpenAPI server variable combinations before generation.")
    for values in product(*choices):
        selection = dict(zip(names, values))
        yield slot_pattern.sub(lambda slot: selection.get(slot[1], slot[0]), url)


def check_security_requirement(requirement: Definition) -> None:
    """Reject private literals in security scheme names and required scope identifiers.

    Args:
        requirement: Validated map of scheme names to lists of scopes, possibly empty.
    """
    # Scope identifiers use the same key syntax as their declarations, including colons.
    check_public_wire_keys(requirement, location="security scheme names")
    for scopes in requirement.values():
        check_public_wire_keys(scopes, location="required scopes")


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
    is_component_schema_map = context == "components" and key == "schemas"
    if is_component_schema_map:
        return prepare_named_entries(value, root, context="schema")
    is_route_map = context == "document" and key == "paths"
    if is_route_map:
        return prepare_paths(value, root)

    # Components can name a reusable response with the same prefix as an extension.
    if key == "responses":
        if context == "components":
            return prepare_named_entries(value, root, context="response")
        retained_responses = ((status, response) for status, response in value.items() if not status.startswith("x-"))
        responses = dict(retained_responses)
        return prepare_named_entries(responses, root, context="response")

    # OAuth maps scope identifiers to prose. Security requirements still use the original names.
    is_security_scheme_map = context == "components" and key == "securitySchemes"
    if is_security_scheme_map:
        return prepare_named_entries(value, root, context="security_scheme")
    is_oauth_flows = context == "security_scheme" and key == "flows"
    if is_oauth_flows:
        return prepare_object(value, root, context="oauth_flows")
    if context == "oauth_flows":
        return prepare_object(value, root, context="oauth_flow")
    is_oauth_scope_map = context == "oauth_flow" and key == "scopes"
    if is_oauth_scope_map:
        return prepare_scope_descriptions(value)

    # Only entries in a Link map can send literal request data.
    is_link_map = key == "links" and context in {"response", "components"}
    if is_link_map:
        return prepare_named_entries(value, root, context="link")

    # A Link can override the target operation's server with one Server Object.
    is_link_server = context == "link" and key == "server"
    if is_link_server:
        return prepare_object(value, root, context="server")

    # Callback names lead to expression maps, whose URL keys have their own check.
    if key == "callbacks":
        return prepare_named_entries(value, root, context="callback")

    # Names in these maps are wire identifiers, even when they resemble annotations.
    if is_name_map(key):
        return prepare_named_entries(value, root)
    return prepare_object(value, root)


def prepare_property_dependencies(entries: Definition, root: Definition) -> Definition:
    """Prepare property dependency names and any legacy dependency schemas.

    Args:
        entries: Map from property names to dependent names or legacy schemas.
        root: Validated document used to resolve schema references.

    Raises:
        BrowserError: A dependency name or schema contains private material.
    """
    # Dependency lists name fields in the same object. Legacy schemas keep their own privacy checks.
    check_public_wire_keys(entries, location="property dependencies")
    return {
        name: prepare_property_names(dependency) if isinstance(dependency, list) else prepare_value(dependency, root, field=name, context="schema")
        for name, dependency in entries.items()
    }


def prepare_pattern_properties(entries: Definition, root: Definition) -> Definition:
    """Prepare regex-keyed properties while retaining their original pattern spellings.

    Args:
        entries: Validated map from property-name patterns to schemas.
        root: Validated document used for local schema references.
    """
    # Literal alternatives can identify a private name without altering the published regex.
    check_public_wire_keys(entries, location="named entries", is_private_key=private_pattern_key)
    result = {}
    for pattern, schema in entries.items():
        field = pattern_property_field(pattern, schema, root)
        result[pattern] = prepare_value(schema, root, field=field, context="schema")
    return result


def pattern_property_field(pattern: str, schema: JSONValue, root: Definition) -> str:
    """Return the field name carrying the strongest privacy classification for a literal pattern.

    Args:
        pattern: Validated OpenAPI property-name regex.
        schema: Schema for matching properties, including possible Boolean schemas.
        root: Validated document used to resolve constraint references.
    """
    # Preserve unconstrained definitions when a grouped pattern is too large to inspect safely.
    try:
        names = literal_field_suffixes(pattern)
    except LiteralPatternLimitError:
        if isinstance(schema, dict):
            check_private_constraints(schema, root, credential_container=True)
        return pattern

    # Every alternative can supply the same stored value. Credentials take precedence over account fields.
    credentials = (name for name in names if credential_field(name))
    credential = next(credentials, None)
    if credential is not None:
        return credential
    private_names = (name for name in names if private_field(name))
    return next(private_names, pattern)


def prepare_scope_descriptions(scopes: Definition) -> Definition:
    """Return the OAuth scope map with private documentation replaced.

    Args:
        scopes: Scope identifiers mapped to descriptions, possibly empty.
    """
    # Scope names are request data. Only their descriptions are replaceable.
    check_public_wire_keys(scopes, location="OAuth scopes")
    descriptions = ((name, text) for name, text in scopes.items() if isinstance(text, str))
    return {name: public_description(text) for name, text in descriptions}


def prepare_paths(paths: Definition, root: Definition) -> Definition:
    """Return the path map after checking literal URLs and removing unsupported extensions.

    Args:
        paths: Validated map of routes and optional specification extensions.
        root: Validated document for resolving local references.

    Raises:
        BrowserError: A path contains recognizable private text.
    """
    # A raw template is safe only when the path item or an operation declares the parameter.
    route_entries = ((path, item) for path, item in paths.items() if path.startswith("/"))
    routes = ((path, item) for path, item in route_entries if isinstance(item, dict))
    for path, item in routes:
        if private_path(path, item, root):
            raise BrowserError("Remove private values from OpenAPI paths before generation.")
    return prepare_object(paths, root, context="paths")


def private_path(path: str, item: Definition, root: Definition) -> bool:
    """Return whether a route key contains a private literal rather than a declared argument.

    Args:
        path: Original path, including its raw template syntax and percent encoding.
        item: Validated OpenAPI path item.
        root: Validated document containing bundled path item and parameter references.
    """

    # Resolve parameter names only when a private assignment uses a raw template.
    def declares_template(name: str) -> bool:
        """Return whether the path item declares the template name as a path parameter.

        Args:
            name: Unescaped name inside the template braces.
        """
        declared = declared_path_parameters(item, root)
        return name in declared

    return private_url(path, allows_template=declares_template, is_route=True)


def declared_path_parameters(item: Definition, root: Definition) -> set[str]:
    """Return path-argument names declared on a path item or any of its operations.

    Args:
        item: Validated path item, possibly a local reference.
        root: Validated document used to resolve bundled references.
    """
    # The original document was validated before checking its path assignments.
    names: set[str] = set()
    path_items = walk_input_schemas(item, root, children=same_value_schemas)
    for path_item in path_items:
        operations = openapi_path_operations(path_item)
        owners = [path_item, *operations]
        names.update(required_path_parameters(owners, root))
    return names


def required_path_parameters(owners: Iterable[Definition], root: Definition) -> Iterator[str]:
    """Yield the names of required path parameters on the given OpenAPI objects.

    Args:
        owners: Path item and operations that can declare parameter lists.
        root: Validated document containing bundled parameter references.
    """
    # References can supply the declaration without repeating it at the point of use.
    parameters = (item for owner in owners for item in owner.get("parameters", []))
    for parameter in parameters:
        resolved = walk_input_schemas(parameter, root, children=referenced_object)
        for candidate in resolved:
            name = candidate.get("name")
            is_path_argument = candidate.get("in") == "path" and candidate.get("required") is True
            has_required_path_name = is_path_argument and isinstance(name, str)
            if has_required_path_name:
                yield name


def check_public_wire_keys(names: Iterable[str], *, location: str, is_private_key: Callable[[str], bool] | None = None) -> None:
    """Reject recognizable private values in OpenAPI keys without rewriting them.

    Args:
        names: Path spellings or other executable keys, possibly empty or percent-encoded.
        location: Public description of the map, supplied by the caller for the diagnostic.
        is_private_key: Check a key according to its syntax. Defaults to the wire-key check.
    """
    # Apply the key's own syntax before reporting a diagnostic that omits the value.
    check_key = private_wire_key if is_private_key is None else is_private_key
    private_names = (check_key(name) for name in names)
    contains_private_names = any(private_names)
    if contains_private_names:
        raise BrowserError(f"Remove private values from OpenAPI {location} before generation.")


def private_wire_key(name: str, *, allows_template: Callable[[str], bool] | None = None) -> bool:
    """Return whether a path or other wire key contains recognizable private data.

    Args:
        name: Key in its original wire spelling, including any percent encoding.
        allows_template: Check whether a raw name refers to a declared runtime argument.
            By default no template exemptions apply.
    """
    # Preserve the assignment structure before decoding for general identifier checks.
    if contains_private_assignment(name, allows_template=allows_template):
        return True

    # Inspect nested encoding without turning encoded brace occurrences into templates.
    normalized = normalize_percent_escapes(name)
    assignment_text = decode_wire_assignments(normalized)
    has_decoded_assignment = assignment_text != name and contains_private_assignment(assignment_text, allows_template=allows_template)
    if has_decoded_assignment:
        return True
    decoded_name = unquote(normalized)
    return private_literal_text(decoded_name)


def private_callback_url(url: str) -> bool:
    """Return whether a callback URL contains private literals outside its runtime expressions.

    Args:
        url: Original callback key. Only unencoded braces around valid expressions are templates.
    """
    # An assignment is exempt only when its whole value comes from the live exchange.
    return private_url(url, allows_template=public_link_expression)


def normalize_percent_escapes(text: str) -> str:
    """Collapse nested percent encoding without decoding the resulting escapes.

    Args:
        text: Original URI or wire key, possibly containing multiple escape layers.
    """
    return re.sub(r"%(?:25)+(?=[0-9a-f]{2})", "%", text, flags=re.IGNORECASE)


def decode_wire_assignments(name: str) -> str:
    """Decode a URI key for assignment checks while keeping encoded braces literal.

    Args:
        name: Original wire key with nested percent escapes already collapsed.
    """
    # Keep encoded braces escaped and leave each raw template's spelling intact.
    protected_braces = re.sub(r"%7([bd])", r"%257\1", name, flags=re.IGNORECASE)
    segments = re.split(r"(\{[^{}]*\})", protected_braces)
    decoded_segments = (segment if index % 2 else unquote(segment) for index, segment in enumerate(segments))
    return "".join(decoded_segments)


def private_pattern_key(pattern: str) -> bool:
    """Return whether a property-name regex contains a recognizable private literal.

    Args:
        pattern: Original regex, possibly empty, containing metacharacters or literal text.
    """
    # Check consecutive literal text without treating matching operators as sample data.
    literal_runs = regex_literals(pattern)
    private_runs = (private_wire_key(run) for run in literal_runs)
    if any(private_runs):
        return True

    # A recognizable literal can span several adjacent groups within a supported pattern.
    try:
        names = literal_field_suffixes(pattern)
    except LiteralPatternLimitError:
        return False
    private_names = (private_wire_key(name) for name in names)
    return any(private_names)


def literal_pattern_suffix(pattern: str) -> str | None:
    """Return the literal name or suffix before an end anchor, or None.

    Args:
        pattern: OpenAPI property-name regex, possibly anchored at both ends.
    """
    # The literal scanner rejects operators and a dangling escape from an escaped dollar sign.
    if not pattern.endswith("$"):
        return None
    literal = pattern[:-1].removeprefix("^")
    return literal_pattern_text(literal)


def literal_field_suffixes(
    pattern: str,
    *,
    max_pattern_length: int = MAX_LITERAL_FIELD_PATTERN_LENGTH,
    max_alternatives: int = MAX_LITERAL_FIELD_ALTERNATIVES,
    allow_outer_alternation: bool = True,
) -> tuple[str, ...]:
    """Return the literal names or suffixes described by a supported property-name pattern.

    Args:
        pattern: Validated OpenAPI regex. Unsupported operators yield no derived names.
        max_pattern_length: Maximum grouped pattern length in characters, default 512.
        max_alternatives: Maximum expanded literal alternatives, default 128.
        allow_outer_alternation: Whether to derive names when anchors belong to individual branches.
            Defaults to True for privacy classification. Exact matching disables it.

    Returns:
        Supported literal alternatives in pattern order. An empty tuple means the syntax
        does not describe supported names. An empty literal is a string within the tuple.

    Raises:
        LiteralPatternLimitError: Grouped pattern inspection exceeds either bound.
    """
    # Decode literal-only patterns even when they have no end anchor.
    unanchored = literal_pattern_text(pattern)
    if unanchored is not None:
        return (unanchored,)
    suffix = literal_pattern_suffix(pattern)
    if suffix is not None:
        return (suffix,)
    has_literal_branches = "(" in pattern or "|" in pattern
    if not has_literal_branches:
        return ()
    if len(pattern) > max_pattern_length:
        raise LiteralPatternLimitError

    body = pattern.removeprefix("^").removesuffix("$")
    return expand_literal_groups(body, max_alternatives, allow_outer_alternation=allow_outer_alternation)


def expand_literal_groups(body: str, max_alternatives: int, *, allow_outer_alternation: bool) -> tuple[str, ...]:
    """Return names from literal capturing or noncapturing groups without running the regex.

    Args:
        body: Bounded pattern text with its outer anchors removed.
        max_alternatives: Maximum literal names to retain during expansion.
        allow_outer_alternation: Whether a top-level alternative can contribute a literal suffix.
    """
    # Each open group collects its current branch and completed alternatives separately.
    groups = [LiteralPatternBranch(completed=[], prefixes=[""])]
    position = 0
    for token in regex_tokens(body):
        group = groups[-1]
        append_literal_choices(group, (body[position : token.start()],), max_alternatives)
        position = token.end()
        operator = token.group()
        literal = literal_regex_token(operator)
        if literal is not None:
            append_literal_choices(group, (literal,), max_alternatives)
        elif operator in {"(", "(?:"}:
            groups.append(LiteralPatternBranch(completed=[], prefixes=[""]))
        elif operator == "|":
            is_unenclosed_alternation = len(groups) == 1 and not allow_outer_alternation
            if is_unenclosed_alternation:
                return ()
            finish_literal_branch(group, max_alternatives)
            group.prefixes = [""]
        elif operator == ")" and len(groups) > 1:
            finished = groups.pop()
            finish_literal_branch(finished, max_alternatives)
            append_literal_choices(groups[-1], tuple(finished.completed), max_alternatives)
        else:
            return ()

    # A remaining group means the syntax was not a supported literal expression.
    if len(groups) != 1:
        return ()
    outer = groups[0]
    append_literal_choices(outer, (body[position:],), max_alternatives)
    finish_literal_branch(outer, max_alternatives)
    return tuple(outer.completed)


def append_literal_choices(group: LiteralPatternBranch, choices: tuple[str, ...], max_alternatives: int) -> None:
    """Append each literal choice to the current branch within its expansion limit.

    Args:
        group: Pattern group whose active prefixes receive the choices.
        choices: Literal endings offered by a token or closed group.
        max_alternatives: Maximum names allowed before raising LiteralPatternLimitError.
    """
    # Concatenating two groups can multiply their number of names.
    count = len(group.completed) + len(group.prefixes) * len(choices)
    if count > max_alternatives:
        raise LiteralPatternLimitError
    group.prefixes = [prefix + choice for prefix in group.prefixes for choice in choices]


def finish_literal_branch(group: LiteralPatternBranch, max_alternatives: int) -> None:
    """Save the current name alternatives when a branch or group ends.

    Args:
        group: Group holding the completed and current literal alternatives.
        max_alternatives: Maximum names allowed before raising LiteralPatternLimitError.
    """
    # Check before adding the branch so the accumulated alternatives stay bounded.
    if len(group.completed) + len(group.prefixes) > max_alternatives:
        raise LiteralPatternLimitError
    group.completed.extend(group.prefixes)


def literal_pattern_text(pattern: str) -> str | None:
    """Return decoded text for a literal-only regex, or None when it has matching operators.

    Args:
        pattern: Regex text without enclosing anchors, possibly empty.
    """
    position = 0
    parts = []
    for token in regex_tokens(pattern):
        literal = literal_regex_token(token.group())
        if literal is None:
            return None
        parts.extend((pattern[position : token.start()], literal))
        position = token.end()
    parts.append(pattern[position:])
    return "".join(parts)


def regex_literals(pattern: str) -> Iterator[str]:
    """Yield consecutive literal text in a property-name pattern, excluding regex operators.

    Args:
        pattern: Original OpenAPI regex. Empty or wholly variable patterns can yield nothing.
    """
    # Literal escapes and singleton character classes can extend the surrounding text.
    position = 0
    parts: list[str] = []
    operators = regex_tokens(pattern)
    for operator in operators:
        parts.append(pattern[position : operator.start()])
        literal = literal_regex_token(operator.group())
        position = operator.end()
        if literal is not None:
            parts.append(literal)
            continue

        # An operator separates literal runs even when it matches no characters.
        run = "".join(parts)
        if run:
            yield run
        parts.clear()
    parts.append(pattern[position:])
    final_run = "".join(parts)
    if final_run:
        yield final_run


def regex_tokens(pattern: str) -> Iterator[re.Match[str]]:
    """Yield escapes, character classes and operators from regex source text.

    Args:
        pattern: Original regex text. The source is inspected without executing it.
    """
    # A final unmatched backslash or bracket cannot contribute to an exact literal name.
    syntax = r"\\(?:x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|.)|\[(?:\\.|[^\]\\])*\]|\(\?:|[\\\[\].^$*+?{}()|]"
    yield from re.finditer(syntax, pattern)


def literal_regex_token(token: str) -> str | None:
    """Return the literal represented by a regex token, or None for a matching operator.

    Args:
        token: One escape, character class or operator from the property-name pattern.
    """
    # A class containing one character behaves like the same escaped or unescaped character.
    if token.startswith("["):
        member = token[1:-1]
        is_singleton = len(member) == 1 and member != "^"
        if is_singleton:
            return member
        token = member

    # Escaped punctuation and hexadecimal character escapes are literal.
    codepoint = re.fullmatch(r"\\(?:x([0-9a-fA-F]{2})|u([0-9a-fA-F]{4}))", token)
    if codepoint:
        digits = codepoint.group(1) or codepoint.group(2)
        return chr(int(digits, 16))
    escaped_punctuation = len(token) == 2 and token.startswith("\\") and not token[1].isalnum()
    return token[1] if escaped_punctuation else None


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
    # Free-form annotations can label samples without using a recognizable identifier.
    has_private_literal = private_literal_text(text) or contains_private_assignment(text)
    if has_private_literal:
        return True
    if private_credential_text(text):
        return True

    # Record labels also occur in camel case, such as accountId.
    label = r"\b(?:sample|example|account|customer|employee|email|name|address|phone|tenant|user|record)(?:[-_ ]?(?:id|number|name|record))?\s*[:=]"
    has_record_label = re.search(label, text, re.IGNORECASE) is not None
    return has_record_label or private_sample_text(text)


def private_sample_text(text: str) -> bool:
    """Return whether a value includes sample prose or the start of a serialized record.

    Args:
        text: Decoded documentation or server URI. Empty text does not match.
    """
    # Serialized records are private even when the surrounding URI supplies no field label.
    sample = r"\b(?:example|sample)\s+(?:record|value|account)\b|\{\s*[\"']"
    return re.search(sample, text, re.IGNORECASE) is not None


def private_credential_text(text: str, *, label_separators: str = ":=") -> bool:
    """Return whether the text labels a credential value.

    Args:
        text: Decoded documentation or URL text, possibly empty.
        label_separators: Punctuation allowed after a field label. Defaults to colon and equals.
            Pass an empty string when URI assignments are checked separately.
    """
    # URI templates can legitimately assign a runtime value. Colon labels still expose literals.
    separator = rf"[{re.escape(label_separators)}]|" if label_separators else ""
    credential = rf"(?:authorization|cookie|password|secret|session(?:[-_ ]?id)?|token|(?:api|access|private)[-_ ]?key)\s*(?:{separator}\bis\s+)"
    credential_value = r"\b(?:session[-_ ]?(?:token|id)|api[-_ ]?key|password|secret)\s+\S*[0-9_-]\S*"
    patterns = (credential, credential_value)
    matches = (re.search(pattern, text, re.IGNORECASE) for pattern in patterns)
    return any(matches)


def private_literal_text(text: str) -> bool:
    """Return whether a string contains a recognizable credential or private identifier.

    Args:
        text: Decoded text or wire key. An empty string has no match.
    """
    # Authorization syntax and identifier shapes apply to keys as well as prose.
    if contains_basic_credentials(text):
        return True
    authorization = r"\bbearer\s+\S+"
    identifier = r"(?<=\S)@\S|\b[a-f0-9]{24,}\b|\beyJ[\w-]+\.[\w-]+\.[\w-]+|\b\d{3}-\d{2}-\d{4}\b"
    uuid = r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b"
    patterns = (authorization, identifier, uuid)
    matches = (re.search(pattern, text, re.IGNORECASE) for pattern in patterns)
    return any(matches)


def contains_private_assignment(text: str, *, allows_template: Callable[[str], bool] | None = None, separator: AssignmentSeparator = "=") -> bool:
    """Return whether a URI segment or parameter assigns a literal to a private field.

    Args:
        text: URI text, possibly percent-encoded or empty. Encoded colons and equals signs
            count as separators. Encoded braces remain literal.
        allows_template: Confirm a complete raw route, server or callback expression.
            By default every assignment value is literal.
        separator: Assignment separator, equals by default or colon for explicit URL labels.
    """
    # Find boundaries before decoding, since escaped separators belong to the value.
    entries = uri_assignments(text, separator=separator, allows_template=allows_template)
    for entry in entries:
        # An assignment to a public field can retain its literal or template unchanged.
        field = unquote(entry.group("name")).strip()
        if not private_assignment_field(field, separator):
            continue

        # Only the caller can confirm that raw braces stand for a runtime value.
        name = entry.group("template")
        has_declared_template = name is not None and allows_template is not None and allows_template(name)
        if has_declared_template:
            continue
        value = entry.group("value")
        is_undeclared_template = value is None
        has_nonempty_literal = value is not None and bool(unquote(value).strip())
        has_private_value = is_undeclared_template or has_nonempty_literal
        if has_private_value:
            return True
    return False


def private_assignment_field(field: str, separator: AssignmentSeparator) -> bool:
    """Return whether the field name marks a private assignment in its URI context.

    Args:
        field: Decoded assignment name.
        separator: Equals for field assignments or colon for URL labels.
    """
    if separator == "=":
        return private_field(field)

    # A colon can introduce a public action. Credentials and qualified identifiers carry data.
    normalized = re.sub(r"\s+", "_", field)
    qualified = normalized.lower().endswith(("id", "name", "number"))
    is_private_identifier = qualified and private_field(normalized)
    return credential_field(normalized) or is_private_identifier


def uri_assignments(text: str, *, separator: AssignmentSeparator, allows_template: Callable[[str], bool] | None) -> Iterator[re.Match[str]]:
    """Yield assignments in a URI key using the original path and query delimiters.

    Args:
        text: Original or privacy-decoded wire spelling. Braced expressions may contain delimiters.
        separator: Which literal or percent-encoded assignment separator to recognize.
        allows_template: Check whether a complete raw placeholder may contain public property names.
    """
    # A slash or question mark in a query value is data, even after a runtime expression.
    tokens = re.finditer(r"\{[^{}]*\}|(?P<query>\?)", text)
    query_starts = (token.start() for token in tokens if token.group("query"))
    query_start = next(query_starts, None)
    if query_start is None:
        yield from assignment_matches(text, delimiters="/&#;", separator=separator, allows_template=allows_template)
        return
    yield from assignment_matches(text[:query_start], delimiters="/&#;", separator=separator, allows_template=allows_template)
    yield from assignment_matches(text[query_start + 1 :], delimiters="&#", separator=separator, allows_template=allows_template, alternate_starts=";/?")


def assignment_matches(
    section: str, *, delimiters: str, separator: AssignmentSeparator, allows_template: Callable[[str], bool] | None, alternate_starts: str = ""
) -> Iterator[re.Match[str]]:
    """Yield name/value assignments inside one path or query section.

    Args:
        section: Raw URI portion, possibly empty or containing percent escapes.
        delimiters: Characters that separate assignments in this portion.
        separator: Literal assignment separator with an equivalent percent escape.
        allows_template: Check whether a complete placeholder may contain colon-labeled property names.
        alternate_starts: Extra boundaries for inspecting nested or alternate query assignments.
            Defaults to empty. These boundaries do not end a template value.
    """
    # Recognize a template only when it occupies the entire value in its section.
    separators = re.escape(delimiters)
    starts = re.escape(delimiters + alternate_starts)
    encoded_separator = f"{ord(separator):02x}"
    word = rf"(?:[\w-]|%(?!{encoded_separator})[0-9a-f]{{2}})+"
    field_name = rf"{word}(?:[ \t]+{word})?" if separator == ":" else word
    field = rf"(?P<name>{field_name})\s*(?:{separator}|%{encoded_separator})\s*"
    template = rf"\{{(?P<template>[^{{}}\s]+)\}}(?=$|[{separators}])"
    literal = rf"(?P<value>[^{separators}]+)"
    # Look ahead so an alternate separator can start a second inspection inside a value.
    boundary = r"(?<![\w%-])" if separator == ":" else rf"(?:^|[{starts}])"
    assignment = rf"{boundary}(?={field}(?:{template}|{literal}))"
    matches = re.finditer(assignment, section, re.IGNORECASE)
    if separator == ":" and allows_template is not None:
        yield from outside_verified_templates(matches, section, allows_template)
    else:
        yield from matches


def outside_verified_templates(matches: Iterator[re.Match[str]], section: str, allows_template: Callable[[str], bool]) -> Iterator[re.Match[str]]:
    """Yield colon labels that start outside complete verified raw placeholders.

    Args:
        matches: Candidate assignment matches ordered by position.
        section: The URI fragment in which matches were found.
        allows_template: Confirm that a raw placeholder denotes a declared or runtime value.
    """
    # A literal assignment can surround a placeholder, so protect only names inside its braces.
    templates = re.finditer(r"\{([^{}\s]+)\}", section)
    protected = (template for template in templates if allows_template(template.group(1)))
    current = next(protected, None)
    for match in matches:
        start = match.start("name")
        while current is not None and current.end() <= start:
            current = next(protected, None)
        is_inside = current is not None and current.start() < start < current.end()
        if not is_inside:
            yield match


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


def prepare_named_entries(
    entries: Definition, root: Definition, *, context: ObjectContext = "nested", is_private_key: Callable[[str], bool] | None = None
) -> Definition:
    """Preserve names like example or x-auth and prepare their definitions for publication.

    Args:
        entries: Wire names and their associated values. An empty map stays empty.
        root: Original document for checking references and private constraints.
        context: Context of each entry object. Defaults to an ordinary nested object.
        is_private_key: Check a key according to its syntax. Defaults to the wire-key check.

    Raises:
        BrowserError: A key contains private data, or an entry contains an unsafe constraint or private scalar.
    """
    # A schema name can contain a recorded identifier even when its value is a valid definition.
    check_public_wire_keys(entries, location="named entries", is_private_key=is_private_key)
    return {name: prepare_value(item, root, field=name, context=context) for name, item in entries.items()}


def is_name_map(key: str) -> bool:
    """Return whether an object maps wire names to definitions rather than keywords.

    Args:
        key: OpenAPI keyword containing the object.
    """
    return key in {
        "properties",
        "$defs",
        "definitions",
        "schemas",
        "dependentSchemas",
        "dependencies",
        "dependentRequired",
        "parameters",
        "headers",
        "requestBodies",
        "securitySchemes",
        "callbacks",
        "webhooks",
        "pathItems",
        "content",
        "variables",
        "encoding",
        "mapping",
        "scopes",
    }


def prepare_value(value: JSONValue, root: Definition, *, field: str = "", context: ObjectContext = "nested") -> JSONValue:
    """Copy a value recursively or raise BrowserError if a scalar contains private data.

    Args:
        value: Scalar, array or object in the OpenAPI definition.
        root: Validated document for resolving references.
        field: Name supplied by an enclosing map. Defaults to an empty name.
        context: Context of an object value. Defaults to an ordinary nested object.
    """
    # Keep arrays ordered and apply keyword rules only inside definition objects.
    if isinstance(value, list):
        item_field = field if context == "schema_annotation" else ""
        return [prepare_value(item, root, field=item_field, context=context) for item in value]
    if isinstance(value, dict):
        # A credential name also classifies values stored below it in an opaque object.
        is_credential_annotation = context == "schema_annotation" and credential_field(field)
        if is_credential_annotation and annotation_has_scalar(value):
            raise BrowserError("Remove private values from the OpenAPI contract before generation.")
        return prepare_object(value, root, field, context=context)

    # Rewriting executable text would change the generated request.
    contains_private_text = isinstance(value, str) and private_text(value)
    is_private_annotation_value = context == "schema_annotation" and private_field(field)
    if contains_private_text or is_private_annotation_value:
        raise BrowserError("Remove private values from the OpenAPI contract before generation.")
    return value


def annotation_has_scalar(value: JSONValue) -> bool:
    """Return whether opaque annotation data contains a scalar, including null.

    Args:
        value: Parsed annotation value. Empty objects and arrays contain no scalars.
    """
    # Check descendant values so a wrapper cannot hide a stored credential.
    if isinstance(value, dict):
        children = value.values()
    elif isinstance(value, list):
        children = value
    else:
        return True
    child_checks = (annotation_has_scalar(child) for child in children)
    return any(child_checks)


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
        if isinstance(node, (EnumValueNode, EnumValueDefinitionNode)):
            check_graphql_enum(node)
            return None
        if isinstance(node, NameNode):
            if private_literal_text(node.value):
                raise BrowserError("Remove private identifiers from GraphQL names before generation.")
            return None
        if not isinstance(node, StringValueNode):
            return None

        # Only schema documentation may be rewritten. Operations retain their exact syntax.
        directive = enclosing_directive(ancestors) if self.schema else None
        is_documentation = self.schema and (key == "description" or directive == "deprecated")
        if is_documentation:
            description = public_description(node.value)
            return None if description == node.value else StringValueNode(value=description)
        if directive == "specifiedBy":
            if private_url(node.value):
                raise BrowserError("Remove private values from GraphQL scalar documentation URLs before generation.")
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


def check_graphql_enum(node: EnumValueNode | EnumValueDefinitionNode) -> None:
    """Reject an enum symbol that contains a recognizable private literal.

    Args:
        node: Enum literal in an executable input or an enum member in a schema declaration.
    """
    # Enum names are executable symbols and cannot be rewritten without changing the contract.
    symbol = node.value if isinstance(node, EnumValueNode) else node.name.value
    if private_literal_text(symbol):
        raise BrowserError("Remove private identifiers from GraphQL enum values before generation.")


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
