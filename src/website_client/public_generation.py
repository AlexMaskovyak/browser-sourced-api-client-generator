"""Describe supported public reads using verified upstream argument names."""

from __future__ import annotations

import ast
import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from string import Template
from typing import TYPE_CHECKING, Any

from .login_pagination import CONTINUATION, CURSOR_ARGUMENT
from .openapi_generation import inferred_read_name

if TYPE_CHECKING:
    from .generation import GeneratedProject


SCALAR_TYPES = {"string": "str", "integer": "int", "number": "float", "boolean": "bool"}
EXAMPLES = {"string": "'value'", "integer": "1", "number": "1.0", "boolean": "True"}
TEMPLATES = Path(__file__).with_name("templates")


@dataclass(frozen=True)
class Parameter:
    wire: str
    python: str
    type: str
    required: bool
    description: str = ""


@dataclass(frozen=True)
class PublicOperation:
    name: str
    path: str
    module: str
    parameters: tuple[Parameter, ...]
    annotation: str
    imports: tuple[str, ...]
    pagination: tuple[Parameter, str] | None = None


def template(filename, **values):
    """Substitute required values into a bundled source or README template."""
    return Template((TEMPLATES / filename).read_text()).substitute(values)


def describe_operation(
    project: GeneratedProject, path: str, identifier: str, parameters: list[dict[str, Any]], *, scalar_types: Mapping[str, str] = SCALAR_TYPES
) -> PublicOperation | None:
    """Map a supported scalar-query operation to verified SDK names, or return None.

    Args:
        project: Staged SDK with the upstream request builders.
        path: Recorded API route for this GET.
        identifier: Name of the generated SDK operation.
        parameters: OpenAPI parameter descriptions for the route.
        scalar_types: Python annotation text keyed by OpenAPI scalar type.
    """
    if not identifier.isidentifier() or identifier.startswith("_") or identifier in {"login", "close"}:
        return None
    if any(parameter.get("in") != "query" or parameter.get("schema", {}).get("type") not in scalar_types for parameter in parameters):
        return None
    module = project.operations[identifier]["module"]
    module_path = (project.directory / Path(*module.split("."))).with_suffix(".py")
    tree = ast.parse(module_path.read_text())
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    mapping = query_mapping(functions["_get_kwargs"])
    function = functions["sync_detailed"]
    sdk_arguments = {argument.arg for argument in function.args.kwonlyargs} - {"client"}
    declared_query_names = {parameter["name"] for parameter in parameters}
    if set(mapping) != declared_query_names or set(mapping.values()) != sdk_arguments:
        return None
    mapped = tuple(
        Parameter(
            parameter["name"],
            mapping[parameter["name"]],
            parameter["schema"]["type"],
            parameter.get("required", False),
            " ".join((parameter.get("description") or parameter["schema"].get("description") or "").split()),
        )
        for parameter in parameters
    )
    response_type = function.returns.slice
    imports = tuple(sorted({node.id for node in ast.walk(response_type) if isinstance(node, ast.Name)}))
    return PublicOperation(identifier, path, module, mapped, ast.unparse(response_type), imports)


def query_mapping(function):
    """Read literal wire query keys assigned by the upstream request builder."""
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


def public_operations(project: GeneratedProject, spec: dict[str, Any], *, browser_manifest: bool = False) -> list[PublicOperation]:
    """Select GET operations with JSON object responses supported by the typed public interface.

    Args:
        project: Staged OpenAPI SDK.
        spec: Parsed definition of the selected API.
        browser_manifest: Whether inferred reads should use names based on their routes.
    """
    selected = []
    used_names = set()
    inferred = browser_manifest and spec.get("x-discovery-inferred")
    endpoints = {
        operation["httpPath"]: name for name, operation in project.operations.items() if operation["httpMethod"] == "GET" and operation["httpPath"] is not None
    }
    for path, item in sorted(spec.get("paths", {}).items()):
        identifier = endpoints.get(path)
        if identifier is None:
            continue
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
        )
        if described is None:
            continue
        name = inferred_read_name(path, used_names) if inferred else described.name
        used_names.add(name)
        selected.append(replace(described, name=name, pagination=pagination_fields(described, spec, schema)))
    return selected


def pagination_fields(operation, spec, schema):
    """Identify an unambiguous optional cursor and collection continuation from inferred schema evidence."""
    if len(operation.parameters) != 1:
        return None
    parameter = operation.parameters[0]
    if parameter.required or parameter.type != "string" or not CURSOR_ARGUMENT.fullmatch(parameter.wire):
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
        if CONTINUATION.fullmatch(name) and "string" in [*types, *variants]:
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
    docstring = [f"Read GET {operation.path} using the recorded API and private login profile."]
    if required_first:
        docstring.extend(["", "Args:"])
        for parameter in required_first:
            detail = parameter.description or f"Value for the `{parameter.wire}` query parameter."
            if not parameter.required:
                detail += " Omit to leave this parameter out of the request."
            docstring.append(f"    {parameter.python}: {detail}")
    docstring.extend(["", "Returns:", f"    The parsed response model ({operation.annotation})."])
    return template(
        "public_method.py.tmpl",
        name=operation.name,
        signature=signature,
        annotation=operation.annotation,
        arguments=arguments,
        quoted_name=repr(operation.name),
        docstring=repr("\n".join(docstring)),
    )


def render_parameter(parameter: Parameter, *, scalar_types: Mapping[str, str] = SCALAR_TYPES) -> str:
    """Declare one scalar argument, preserving omission for optional values.

    Args:
        parameter: Verified mapping from an API query parameter to its Python argument.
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


def write_public_readme(project, name, website, operations):
    """Write typed-read examples and retain upstream instructions for any remaining operations."""
    python_examples = []
    cli_examples = []
    pagination_examples = []
    for operation in operations:
        if operation.pagination:
            parameter, continuation = operation.pagination
            pagination_examples.append(
                template(
                    "public_pagination_readme.md.tmpl",
                    package=project.package_name,
                    operation=operation.name,
                    parameter=parameter.python,
                    continuation=repr(continuation),
                    command=repr(name),
                    cli_operation=repr(operation.name.replace("_", "-")),
                    cli_flag=repr("--" + parameter.python.replace("_", "-")),
                )
            )
            continue
        arguments = ", ".join(parameter.python + "=" + EXAMPLES[parameter.type] for parameter in operation.parameters)
        python_examples.append(f"result = client.{operation.name}({arguments})")
        parameter_flags = (render_example_flag(parameter) for parameter in operation.parameters)
        flags = " ".join(parameter_flags)
        cli_examples.append(f"{name} {operation.name.replace('_', '-')} {flags}".rstrip())
    ordinary_examples = ""
    if python_examples:
        ordinary_examples = template(
            "public_examples_readme.md.tmpl",
            package=project.package_name,
            name=name,
            python_examples="\n".join(python_examples),
            cli_examples="\n".join(cli_examples),
        )
    readme = project.directory / "README.md"
    previous = readme.read_text()
    readme.write_text(
        template(
            "public_readme.md.tmpl",
            package=project.package_name,
            name=name,
            website=website,
            usage_examples="\n\n".join(section.rstrip() for section in [ordinary_examples, *pagination_examples] if section),
        )
    )
    if set(project.operations) - {operation.name for operation in operations}:
        readme.write_text(readme.read_text() + "\n# Other upstream endpoint commands\n\n" + previous)


def render_example_flag(parameter):
    """Pair the generated CLI flag with an example value for its scalar type."""
    flag = "--" + parameter.python.replace("_", "-")
    value = EXAMPLES[parameter.type].strip("'").lower()
    return f"{flag} {value}"
