"""Describe supported public reads using verified upstream argument names."""

from __future__ import annotations

import ast
import json
import re
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from string import Template
from typing import TYPE_CHECKING, Any

from .login_pagination import CONTINUATION, CURSOR_ARGUMENT
from .openapi_generation import inferred_read_name, request_keyword_expressions, request_path_template

if TYPE_CHECKING:
    from .generation import GeneratedProject


SCALAR_TYPES = {"string": "str", "integer": "int", "number": "float", "boolean": "bool"}
EXAMPLES = {"string": "'value'", "integer": "1", "number": "1.0", "boolean": "True"}
TEMPLATES = Path(__file__).with_name("templates")
PATH_PARAMETER = re.compile(r"\{([^{}]+)\}")


@dataclass(frozen=True)
class Parameter:
    """The same scalar argument under its HTTP field name and Python name."""

    wire: str
    python: str
    type: str
    required: bool
    description: str = ""
    location: str = "query"


@dataclass(frozen=True)
class PublicOperation:
    """A verified SDK read exposed through the saved-session package."""

    name: str
    path: str
    module: str
    parameters: tuple[Parameter, ...]
    annotation: str
    imports: tuple[str, ...]
    pagination: tuple[Parameter, str] | None = None


def template(filename: str, *, template_directory: Path = TEMPLATES, **values: str) -> str:
    """Return a complete source or README fragment from a bundled template.

    Args:
        filename: Name of the template file.
        template_directory: Directory holding the package templates.
        **values: Replacement text keyed by placeholder name.

    Raises:
        KeyError: The caller omitted a required template value.
    """
    return Template((template_directory / filename).read_text()).substitute(values)


def describe_operation(
    project: GeneratedProject,
    path: str,
    identifier: str,
    parameters: list[dict[str, Any]],
    *,
    allow_path_parameters: bool = False,
    scalar_types: Mapping[str, str] = SCALAR_TYPES,
    path_parameter_pattern: re.Pattern[str] = PATH_PARAMETER,
) -> PublicOperation | None:
    """Map supported path and query arguments to verified SDK names, or return None.

    Args:
        project: Staged SDK with the upstream request builders.
        path: Recorded API route for this GET.
        identifier: Name of the generated SDK operation.
        parameters: OpenAPI parameter descriptions for the route.
        allow_path_parameters: Whether a published operation has a recorded API base.
        scalar_types: Python annotation text keyed by OpenAPI scalar type.
        path_parameter_pattern: Pattern that captures the name inside each path placeholder.
    """
    if not identifier.isidentifier() or identifier.startswith("_") or identifier in {"login", "close"}:
        return None
    declared = {}
    for parameter in parameters:
        location = parameter.get("in")
        scalar = parameter.get("schema", {}).get("type")
        required_path = allow_path_parameters and location == "path" and parameter.get("required") is True
        if scalar not in scalar_types or (location != "query" and not required_path):
            return None
        declared[location, parameter["name"]] = parameter
    if len(declared) != len(parameters):
        return None

    module = project.operations[identifier]["module"]
    module_path = (project.directory / Path(*module.split("."))).with_suffix(".py")
    tree = ast.parse(module_path.read_text())
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    builder = functions["_get_kwargs"]
    function = functions["sync_detailed"]
    sdk_arguments = {argument.arg for argument in [*function.args.args, *function.args.kwonlyargs]} - {"client"}
    mapping = {("query", wire): name for wire, name in query_mapping(builder).items()}
    has_path_parameters = any(location == "path" for location, _ in declared)
    # The installed CLI uses these options for help and explicit connections.
    if has_path_parameters and sdk_arguments & {"help", "url"}:
        return None
    if has_path_parameters:
        url = request_keyword_expressions(builder).get("url")
        path_arguments = path_mapping(url, path, path_parameter_pattern=path_parameter_pattern)
        mapping.update({("path", wire): name for wire, name in path_arguments.items()})

    if set(mapping) != set(declared) or set(mapping.values()) != sdk_arguments or len(mapping) != len(sdk_arguments):
        return None
    if "self" in sdk_arguments:
        return None
    sdk_path_types = {argument.arg: ast.unparse(argument.annotation) for argument in function.args.args if argument.annotation is not None}
    expected_path_types = {mapping[key]: scalar_types[parameter["schema"]["type"]] for key, parameter in declared.items() if key[0] == "path"}
    if sdk_path_types != expected_path_types:
        return None

    mapped = tuple(
        Parameter(
            wire,
            mapping[location, wire],
            parameter["schema"]["type"],
            parameter.get("required", False),
            description=" ".join((parameter.get("description") or parameter["schema"].get("description") or "").split()),
            location=location,
        )
        for (location, wire), parameter in declared.items()
    )
    response_type = function.returns.slice
    imports = tuple(sorted({node.id for node in ast.walk(response_type) if isinstance(node, ast.Name)}))
    return PublicOperation(identifier, path, module, mapped, ast.unparse(response_type), imports)


def path_mapping(url: ast.expr | None, path: str, *, path_parameter_pattern: re.Pattern[str] = PATH_PARAMETER) -> dict[str, str]:
    """Match OpenAPI path parameter names to generated Python argument names.

    Args:
        url: Parsed URL expression from the SDK's request builder.
        path: OpenAPI path template with the original placeholder names.
        path_parameter_pattern: Pattern that captures the name inside each path placeholder.

    Returns:
        A dictionary keyed by the OpenAPI parameter name, with the corresponding
        Python argument name as its value. For example, if the SDK fills
        `/collections/{collection-id}` with the Python argument `collection_id`,
        the result is `{"collection-id": "collection_id"}`. Return an empty
        dictionary when the path has no parameters or the SDK expression cannot
        be matched to the declared path.
    """
    sdk_path = request_path_template(url)
    if not isinstance(url, ast.Call) or sdk_path is None:
        return {}
    declared_route_shape = path_parameter_pattern.sub("{}", path)
    sdk_route_shape = path_parameter_pattern.sub("{}", sdk_path)
    if declared_route_shape != sdk_route_shape:
        return {}

    declared_placeholders = path_parameter_pattern.findall(path)
    sdk_placeholders = path_parameter_pattern.findall(sdk_path)
    argument_by_sdk_placeholder = _quoted_format_arguments(url)
    if set(argument_by_sdk_placeholder) != set(sdk_placeholders):
        return {}

    placeholder_pairs = zip(declared_placeholders, sdk_placeholders, strict=True)
    return {declared: argument_by_sdk_placeholder[generated] for declared, generated in placeholder_pairs}


def _quoted_format_arguments(url: ast.Call) -> dict[str, str]:
    """Read the SDK argument name for each quoted URL format placeholder.

    Args:
        url: The SDK's parsed URL format call.

    Returns:
        A mapping from each format keyword to the Python argument it quotes.
        Return an empty mapping if a keyword does not use `quote(str(argument), safe="")`.
    """
    argument_by_placeholder = {}
    for keyword in url.keywords:
        if keyword.arg is None:
            return {}
        match keyword.value:
            case ast.Call(
                func=ast.Name(id="quote"),
                args=[ast.Call(func=ast.Name(id="str"), args=[ast.Name(id=name)], keywords=[])],
                keywords=[ast.keyword(arg="safe", value=ast.Constant(value=""))],
            ):
                argument_by_placeholder[keyword.arg] = name
            case _:
                return {}
    return argument_by_placeholder


def query_mapping(function: ast.FunctionDef) -> dict[str, str]:
    """Read literal wire query keys assigned by the upstream request builder.

    Args:
        function: Parsed SDK function that prepares request keyword arguments.

    Returns:
        HTTP query names mapped to Python argument names. Returns an empty
        mapping when the builder contains no literal query assignments.
    """
    mapping = {}
    for node in ast.walk(function):
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Name):
            continue
        for target in node.targets:
            if (
                isinstance(target, ast.Subscript)
                and isinstance(target.value, ast.Name)
                and target.value.id == "params"
                and isinstance(target.slice, ast.Constant)
                and isinstance(target.slice.value, str)
            ):
                mapping[target.slice.value] = node.value.id
    return mapping


def public_operations(
    project: GeneratedProject,
    spec: dict[str, Any],
    *,
    browser_manifest: bool = False,
    path_parameter_pattern: re.Pattern[str] = PATH_PARAMETER,
) -> list[PublicOperation]:
    """Select GET operations with JSON object responses supported by the typed public interface.

    Args:
        project: Staged OpenAPI SDK.
        spec: Parsed definition of the selected API.
        browser_manifest: Whether discovery recorded the API base for saved reads.
        path_parameter_pattern: Pattern used to match SDK and OpenAPI path placeholders.
    """
    selected = []
    used_names = set()
    inferred = browser_manifest and spec.get("x-discovery-inferred")
    allow_path_parameters = browser_manifest and not inferred
    endpoints = defaultdict(list)
    for name, operation in project.operations.items():
        route = operation["httpPath"]
        if operation["httpMethod"] == "GET" and route is not None:
            endpoints[path_parameter_pattern.sub("{}", route)].append(name)

    for path, item in sorted(spec.get("paths", {}).items()):
        candidates = endpoints.get(path_parameter_pattern.sub("{}", path), [])
        if len(candidates) != 1:
            continue
        (identifier,) = candidates
        operation = item.get("get", {})
        response = operation.get("responses", {}).get("200", {})
        schema = response.get("content", {}).get("application/json", {}).get("schema", {})
        if schema.get("type") != "object" and not schema.get("$ref"):
            continue
        described = describe_operation(
            project,
            path,
            identifier,
            item.get("parameters", []) + operation.get("parameters", []),
            allow_path_parameters=allow_path_parameters,
            path_parameter_pattern=path_parameter_pattern,
        )
        if described is None:
            continue
        name = inferred_read_name(path, used_names) if inferred else described.name
        used_names.add(name)
        selected.append(replace(described, name=name, pagination=pagination_fields(described, spec, schema)))
    return selected


def pagination_fields(
    operation: PublicOperation,
    spec: dict[str, Any],
    schema: dict[str, Any],
    *,
    cursor_argument_pattern: re.Pattern[str] = CURSOR_ARGUMENT,
    continuation_field_pattern: re.Pattern[str] = CONTINUATION,
) -> tuple[Parameter, str] | None:
    """Identify an optional query cursor and collection continuation when both are unambiguous.

    Args:
        operation: Generated public read with verified operation arguments.
        spec: Source OpenAPI document, used to resolve response references.
        schema: Schema for the operation's JSON response.
        cursor_argument_pattern: Pattern for query argument names that represent a cursor.
        continuation_field_pattern: Pattern for response fields that contain the next-page cursor.

    Returns:
        The cursor argument and response field for the next page, or None if
        there is no supported pair.
    """
    if len(operation.parameters) != 1:
        return None
    parameter = operation.parameters[0]
    has_optional_string_cursor = (
        parameter.location == "query"
        and not parameter.required
        and parameter.type == "string"
        and cursor_argument_pattern.fullmatch(parameter.wire) is not None
    )
    if not has_optional_string_cursor:
        return None
    if not isinstance(schema, dict):
        return None
    visited = set()
    while "$ref" in schema:
        reference = schema["$ref"]
        if not isinstance(reference, str) or reference in visited or not reference.startswith("#/"):
            return None
        visited.add(reference)
        schema = spec
        for segment in reference[2:].split("/"):
            schema = schema.get(segment.replace("~1", "/").replace("~0", "~"), {})
            if not isinstance(schema, dict):
                return None
    properties = schema.get("properties", {})
    if not isinstance(properties, dict) or any(not isinstance(value, dict) for value in properties.values()):
        return None
    if not any(value.get("type") == "array" for value in properties.values()):
        return None
    continuations = []
    for name, value in properties.items():
        types = value.get("type", [])
        types = [types] if isinstance(types, str) else types
        if not isinstance(types, list):
            return None
        alternatives = value.get("anyOf", [])
        if not isinstance(alternatives, list) or any(not isinstance(variant, dict) for variant in alternatives):
            return None
        variants = [variant.get("type") for variant in alternatives]
        if continuation_field_pattern.fullmatch(name) and "string" in [*types, *variants]:
            continuations.append(name)
    if len(continuations) != 1:
        return None
    return parameter, continuations[0]


def render_method(operation: PublicOperation) -> str:
    """Render a typed keyword-only read method that omits unsupplied optional arguments.

    Args:
        operation: Public read with verified Python argument and return types.
    """
    required_first = sorted(operation.parameters, key=lambda parameter: not parameter.required)
    declarations = [render_parameter(parameter) for parameter in required_first]
    signature = ", *, " + ", ".join(declarations) if declarations else ""
    arguments = ", ".join(repr(parameter.python) + ": " + parameter.python for parameter in operation.parameters)
    argument_help = [_render_argument_help(parameter) for parameter in required_first]
    argument_section = ["", "Args:", *argument_help] if argument_help else []
    return_section = ["", "Returns:", f"    The parsed response model ({operation.annotation})."]
    docstring = [f"Read GET {operation.path} using the recorded API and private login profile.", *argument_section, *return_section]
    return template(
        "public_method.py.tmpl",
        name=operation.name,
        signature=signature,
        annotation=operation.annotation,
        arguments=arguments,
        quoted_name=repr(operation.name),
        docstring=repr("\n".join(docstring)),
    )


def _render_argument_help(parameter: Parameter) -> str:
    """Render one docstring line with the argument name, description and omission rule.

    Args:
        parameter: Public argument whose type and name were verified against the SDK.
    """
    detail = parameter.description or f"Value for the `{parameter.wire}` {parameter.location} parameter."
    if not parameter.required:
        detail += " Omit to leave this parameter out of the request."
    return f"    {parameter.python}: {detail}"


def render_parameter(parameter: Parameter, *, scalar_types: Mapping[str, str] = SCALAR_TYPES) -> str:
    """Declare one scalar argument, preserving omission for optional values.

    Args:
        parameter: Verified mapping from an API path or query parameter to its Python argument.
        scalar_types: Python annotation text keyed by OpenAPI scalar type.
    """
    annotation = scalar_types[parameter.type]
    default = "" if parameter.required else " | _ArgumentUnset = _OMITTED"
    return f"{parameter.python}: {annotation}{default}"


def write_public_sources(project: GeneratedProject, website: str, api_base_url: str, operations: list[PublicOperation]) -> None:
    """Install the public runtime, operation inventory and generated Python exports in the project.

    Args:
        project: Staged OpenAPI SDK.
        website: Recorded sign-in page.
        api_base_url: Selected base address for the direct read.
        operations: Supported reads to expose in the Python and CLI interfaces.
    """
    target = project.directory / project.package_name
    for module in ("runtime_profile.py", "public_runtime.py", "public_cli.py"):
        (target / module).write_text(Path(__file__).with_name(module).read_text())
    inventory = {
        operation.name: {
            "module": operation.module,
            "parameters": [asdict(parameter) for parameter in operation.parameters],
        }
        for operation in operations
    }
    (target / "_public.json").write_text(json.dumps({"website": website, "apiBaseUrl": api_base_url, "operations": inventory}, indent=2) + "\n")
    operation_imports = (f"from {operation.module} import {', '.join(operation.imports)}" for operation in operations if operation.imports)
    imports = "\n".join(operation_imports)
    (target / "_public.py").write_text(
        template(
            "public_client.py.tmpl",
            imports=imports,
            methods="\n".join(map(render_method, operations)),
        )
    )
    (target / "__init__.py").write_text(template("public_init.py.tmpl"))


def write_public_readme(
    project: GeneratedProject,
    name: str,
    website: str,
    operations: list[PublicOperation],
    *,
    examples: Mapping[str, str] = EXAMPLES,
) -> None:
    """Replace the staged README with saved-read instructions and examples.

    Args:
        project: Staged project, including its existing endpoint instructions.
        name: Installed package command.
        website: Recorded sign-in page to show in the instructions.
        operations: Reads exposed through the saved-session interface.
        examples: Example Python literal text keyed by OpenAPI scalar type.
    """
    usage_sections = _public_usage_sections(project.package_name, name, operations, examples)
    readme = project.directory / "README.md"
    previous = readme.read_text()
    content = template(
        "public_readme.md.tmpl",
        package=project.package_name,
        name=name,
        website=website,
        usage_examples="\n\n".join(section.rstrip() for section in usage_sections),
    )
    saved_reads = {operation.name for operation in operations}
    if set(project.operations) - saved_reads:
        content += "\n# Other upstream endpoint commands\n\n" + previous
    readme.write_text(content)


def _public_usage_sections(package: str, name: str, operations: list[PublicOperation], examples: Mapping[str, str]) -> list[str]:
    """Render the ordinary read examples followed by one section per paginated read.

    Args:
        package: Python import name for the installed package.
        name: Installed command name.
        operations: Public methods and parameters to show in the README.
        examples: Sample literal text keyed by OpenAPI scalar type.

    Returns:
        README sections in reading order, or an empty list when there are no reads.
    """
    python_examples = []
    cli_examples = []
    pagination_examples = []
    for operation in operations:
        if operation.pagination:
            parameter, continuation = operation.pagination
            pagination_examples.append(
                template(
                    "public_pagination_readme.md.tmpl",
                    package=package,
                    operation=operation.name,
                    parameter=parameter.python,
                    continuation=repr(continuation),
                    command=repr(name),
                    cli_operation=repr(operation.name.replace("_", "-")),
                    cli_flag=repr("--" + parameter.python.replace("_", "-")),
                )
            )
            continue
        arguments = ", ".join(parameter.python + "=" + examples[parameter.type] for parameter in operation.parameters)
        python_examples.append(f"result = client.{operation.name}({arguments})")
        parameter_flags = (render_example_flag(parameter, examples=examples) for parameter in operation.parameters)
        flags = " ".join(parameter_flags)
        cli_examples.append(f"{name} {operation.name.replace('_', '-')} {flags}".rstrip())
    if not python_examples:
        return pagination_examples
    ordinary_examples = template(
        "public_examples_readme.md.tmpl",
        package=package,
        name=name,
        python_examples="\n".join(python_examples),
        cli_examples="\n".join(cli_examples),
    )
    return [ordinary_examples, *pagination_examples]


def render_example_flag(parameter: Parameter, *, examples: Mapping[str, str] = EXAMPLES) -> str:
    """Return the generated CLI flag and a shell example value.

    Args:
        parameter: Verified public argument to show.
        examples: Python example literal text keyed by the parameter's scalar type.
    """
    flag = "--" + parameter.python.replace("_", "-")
    value = examples[parameter.type].strip("'").lower()
    return f"{flag} {value}"
