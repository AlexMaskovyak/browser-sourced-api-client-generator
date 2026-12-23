"""Generate callable Python methods and CLI commands from operation contracts."""

import hashlib
import importlib.metadata
import tempfile
from collections.abc import Mapping
from dataclasses import asdict
from pathlib import Path
from typing import Any, TypedDict

from graphql import parse, parse_type
from graphql.language.ast import TypeNode

from .browser import BrowserError
from .discovery_manifest.model import encoded
from .discovery_manifest.records import Kind, Manifest, Service
from .generation import GeneratedProject, package_name_for, publish_tree, render_template, write_json, write_project_readme, write_runtime_files
from .manifest_capture import captured_website
from .operation_contracts import Operation, Variable, compile_operations
from .operation_requests import RequestMethod, RequestStyle, request_styles
from .package_privacy import check_operation_values

PYTHON_SCALARS = {"Boolean": "bool", "Float": "float | int", "ID": "str | int", "Int": "int", "String": "str"}


class SavedParameter(TypedDict):
    """A generated read flag tied to a Python argument and a server field."""

    wire: str
    python: str
    type: str
    required: bool


class SavedRead(TypedDict):
    """The operation and argument metadata used by the saved-session CLI."""

    operation: str
    parameters: list[SavedParameter]


def variable_annotation(type_node: TypeNode, *, nullable: bool = True, python_scalars: Mapping[str, str] = PYTHON_SCALARS) -> str:
    """Describe scalar, list and singleton inputs accepted by the runtime.

    Args:
        type_node: Parsed API variable type.
        nullable: Whether this level of the input permits None.
        python_scalars: Python annotation text keyed by GraphQL scalar name.
    """
    if type_node.kind == "non_null_type":
        return variable_annotation(type_node.type, nullable=False, python_scalars=python_scalars)
    if type_node.kind == "list_type":
        element = variable_annotation(type_node.type, python_scalars=python_scalars)
        singleton = variable_annotation(type_node.type, nullable=False, python_scalars=python_scalars)
        annotation = f"list[{element}] | {singleton}"
    else:
        annotation = python_scalars.get(type_node.name.value, "Any")
    return f"{annotation} | None" if nullable else annotation


def render_variable(variable: Variable) -> str:
    """Type an operation argument without conflating omission and a null value.

    Args:
        variable: Captured variable with its server name, Python name, and omission rule.
    """
    declared_type = parse_type(variable.type)
    annotation = variable_annotation(declared_type)
    default = "" if variable.required else " | Unset = UNSET"
    return f"{variable.parameter}: {annotation}{default}"


def operation_docstring(operation: Operation, download: bool = False) -> str:
    """Describe only behavior known from the captured operation contract.

    A captured document provides names and declared types, not authoritative
    business descriptions. Do not invent meanings for custom input fields.

    Args:
        operation: Captured operation and its declared inputs.
        download: Whether the method returns a PDF instead of a response dictionary.
    """
    action = "Send the GraphQL mutation" if operation.write else "Run the GraphQL query"
    lines = [f"{action} {operation.name}.", ""]
    if operation.write:
        lines.extend(["Requires a client constructed with allow_writes=True.", ""])
    if operation.variables:
        lines.append("Args:")
        for variable in operation.variables:
            requirement = "Required." if variable.required else "Defaults to UNSET, which leaves this variable out of the request."
            if not variable.type.endswith("!"):
                requirement += " Pass None to send null."
            if variable.type.startswith("["):
                requirement += " Accepts a list or a single item."
            lines.append(f"    {variable.parameter}: GraphQL ${variable.name}: {variable.type}. {requirement}")
        lines.append("")
    returns = (
        ["    The selected PDF as bytes, limited to 8 MiB."]
        if download
        else [
            "    The response's data object as a JSON dictionary. Response fields and",
            "    custom input fields are not validated without a server schema.",
        ]
    )
    lines.extend(
        [
            "Returns:",
            *returns,
            "",
            "Raises:",
            "    ValueError: Declared variables are invalid or mutation permission is missing.",
            "    OperationError: The server returns a non-success HTTP status.",
            "    RuntimeError: The response is oversized, invalid JSON or contains GraphQL errors.",
            "    httpx.HTTPError: The HTTP transport fails. Browser login can raise BrowserError.",
            "",
            "No automatic retry occurs. Check the service before retrying an uncertain write.",
        ]
    )
    return '        """' + "\n        ".join(lines) + '\n        """'


def generate_operation_client(manifest: Manifest, target: Service, output: str | Path, name: str, lineage: dict[str, Any]) -> dict[str, Any]:
    """Publish a standalone SDK from one service's captured operation documents.

    Compile and validate every document before writing a temporary project.
    Publication refuses an existing output; authentication is never copied from
    the manifest into the SDK. Request conventions come from captured evidence.

    Args:
        manifest: Captured operation documents and request evidence.
        target: Selected API service from the normalized manifest.
        output: New directory where the finished package is published.
        name: Distribution and installed command name.
        lineage: Evidence linking the output to its source manifest.
    """
    artifacts = {item.id: item for item in manifest.artifacts}
    documents = tuple(artifacts[ref] for ref in target.operation_artifacts)
    if any(item.kind is not Kind.GRAPHQL_OPERATIONS for item in documents):
        raise BrowserError("Operation client requires operation documents.")
    try:
        # Compile all inputs together so conflicting names or Python aliases fail
        # before any project is published. The compiler keeps fragments source-local.
        operations = compile_operations(tuple(item.content for item in documents))
    except ValueError as error:
        raise BrowserError(str(error)) from None
    package = package_name_for(name)
    styles = request_styles(manifest, target.endpoint)
    metadata, methods = {}, []
    for operation in operations:
        check_operation_values(parse(operation.document))
        # An imported document has no observed HTTP verb. POST is the explicit
        # default; a captured GET mutation is invalid rather than silently repaired.
        style = styles.get(operation.name, RequestStyle())
        if operation.write and style.method is RequestMethod.GET:
            raise BrowserError("A captured mutation cannot be generated as GET.")
        metadata[operation.name] = captured_request_metadata(operation, style)
        if style.download is not None:
            if (
                operation.write
                or len(operation.variables) != 1
                or operation.variables[0].name != style.download["variable"]
                or operation.variables[0].type != "ID!"
            ):
                raise BrowserError("Download metadata does not match the query's selected-record variable.")
            metadata[operation.name]["download"] = style.download
            metadata[operation.name]["description"] = "Download selected PDF bytes using the observed query and same-origin GET."

        # Keyword-only arguments allow required variables after optional ones.
        # UNSET preserves omission, including non-null variables with server defaults;
        # None would instead send an explicit GraphQL null and can change behavior.
        parameters = [render_variable(item) for item in operation.variables]
        signature = "self" + (", *, " + ", ".join(parameters) if parameters else "")
        arguments = "{" + ", ".join(repr(item.parameter) + ": " + item.parameter for item in operation.variables) + "}"
        methods.append(
            render_template(
                "operations_method.py.tmpl",
                method=operation.method,
                signature=signature,
                docstring=operation_docstring(operation, download=style.download is not None),
                return_type="bytes" if style.download is not None else "dict[str, Any]",
                arguments=arguments,
                operation_name=repr(operation.name),
            )
        )
    with tempfile.TemporaryDirectory(prefix="website-client-operations-") as directory:
        # Build a standalone package in staging. Runtime modules are copied as
        # source, so the installed SDK never imports or depends on this generator.
        project = Path(directory) / "project"
        module = project / package
        module.mkdir(parents=True)
        (module / "__init__.py").write_text(render_template("operations_init.py.tmpl"))
        (module / "client.py").write_text(render_template("operations_client.py.tmpl", methods="\n".join(methods)))
        for filename in ("operation_contracts.py", "operation_runtime.py"):
            (module / filename).write_text(Path(__file__).with_name(filename).read_text())
        website = captured_website(manifest, target)
        (project / "pyproject.toml").write_text(render_template("operations_pyproject.toml.tmpl", name=name, package=package))
        generated = GeneratedProject(project, package, metadata, "browser-sourced-api-client-generator")
        write_runtime_files(generated)
        public_ops = {}
        if website:
            public_ops = write_public_operation_files(project, module, name, package, website, target.endpoint, operations)
        sources = project / "operations"
        sources.mkdir()
        for operation in operations:
            (sources / (operation.method + ".graphql")).write_text(operation.document)
        write_instructions = render_template("graphql_write_readme.md.tmpl", package=package) if any(operation.write for operation in operations) else ""
        (project / "README.md").write_text(
            render_template("operations_readme.md.tmpl") + write_instructions + download_documentation(operations, metadata, package, name)
        )
        write_project_readme(
            generated,
            name,
            saved_session=saved_session_documentation(public_ops, package, name),
            recorded_endpoint=True,
            browser_login=bool(website),
        )
        # Source hashes describe what was generated. They cannot establish server
        # compatibility, and operation documents cannot validate unknown server types.
        report = {
            "generator": generated.generator_name,
            "generatorVersion": importlib.metadata.version(generated.generator_name),
            "generationMode": "operation-documents",
            "schemaValidated": False,
            "responseModels": "JSON dictionaries",
            "operations": [item.name for item in operations],
            "operationsSha256": hashlib.sha256(encoded(metadata).encode()).hexdigest(),
            "operationDocumentSha256": {item.name: hashlib.sha256(item.document.encode()).hexdigest() for item in operations},
            "liveVerified": False,
            "lineage": lineage,
            "limitations": ["Unknown custom input fields and response types require an optional schema or service validation."],
        }
        write_json(project / "generation.json", report)
        publish_tree(project, output)
        return report


def saved_session_documentation(public_ops: dict[str, SavedRead], package: str, name: str) -> str:
    """Show an installed read with its actual CLI flags and Python arguments.

    Args:
        public_ops: Saved reads indexed by their Python method names.
        package: Python import name.
        name: Installed command name.
    """
    if not public_ops:
        return ""
    method = min(public_ops, key=lambda key: sum(parameter["required"] for parameter in public_ops[key]["parameters"]))
    required = [parameter["python"] for parameter in public_ops[method]["parameters"] if parameter["required"]]
    command = method.replace("_", "-")
    argument_instructions = ""
    if required:
        argument_instructions = (
            f"Replace each angle-bracket placeholder with the value you want to read. Run `{name} {command} --help` for the input types. "
            "For Python, assign the corresponding values to the variables used in the call.\n\n"
        )
    return (
        render_template(
            "saved_graphql_readme.md.tmpl",
            name=name,
            command=command,
            package=package,
            method=method,
            cli_arguments="".join(f" --{parameter.replace('_', '-')} '<{parameter}>'" for parameter in required),
            python_arguments=", ".join(f"{parameter}={parameter}" for parameter in required),
            argument_instructions=argument_instructions,
        )
        + "\n"
    )


def captured_request_metadata(operation: Operation, style: RequestStyle) -> dict[str, Any]:
    """Package the observed request document and wire conventions for an installed read.

    Args:
        operation: Compiled query or mutation and its declared inputs.
        style: Observed HTTP method, query routing and body fields.
    """
    return {
        "kind": "graphql-operation",
        "method": operation.method,
        "httpMethod": style.method.value,
        "operationNameInUrl": style.operation_name_in_url,
        "requestStyleObserved": style.observed,
        "postFields": list(style.post_fields),
        "write": operation.write,
        "document": operation.document,
        "variables": [asdict(item) for item in operation.variables],
        "description": "Captured GraphQL " + operation.kind + "; complete schema not required.",
    }


def download_documentation(operations, metadata, package, command):
    """Describe evidenced PDF methods with their actual installed names and required inputs."""
    sections = []
    for operation in operations:
        download = metadata[operation.name].get("download")
        if download is None:
            continue
        parameter = next(item.parameter for item in operation.variables if item.name == download["variable"])
        sections.append(
            render_template(
                "graphql_pdf_readme.md.tmpl",
                method=operation.method,
                parameter=parameter,
                package=package,
                command=command,
                operation=operation.name,
            )
        )
    return "".join(sections)


def public_scalar_type(graphql_type: str) -> str | None:
    """Map standard GraphQL scalar variable types to public CLI argument types.

    Args:
        graphql_type: Declared variable type, including its nullability marker.
    """
    base = graphql_type.rstrip("!")
    return {"String": "string", "ID": "string", "Int": "integer", "Float": "number", "Boolean": "boolean"}.get(base)


def write_public_operation_files(
    project: Path, module: Path, name: str, package: str, website: str, endpoint: str, operations: tuple[Operation, ...]
) -> dict[str, SavedRead]:
    """Write the saved-session runtime and return the read metadata used by the CLI.

    Args:
        project: Staged package root.
        module: Directory for the importable package.
        name: Installed command name.
        package: Python import name.
        website: Recorded sign-in page.
        endpoint: Recorded API address.
        operations: Compiled operation contracts to expose.
    """
    public_ops = {}
    for operation in operations:
        if operation.write or operation.method in {"login", "close"}:
            continue
        parameters = []
        supported = True
        for variable in operation.variables:
            scalar = public_scalar_type(variable.type)
            if scalar is None:
                supported = False
                break
            parameters.append({"wire": variable.name, "python": variable.parameter, "type": scalar, "required": variable.required})
        if supported:
            public_ops[operation.method] = {"operation": operation.name, "parameters": parameters}
    write_saved_session_files(project, module, name, package, website, endpoint, public_ops)
    return public_ops


def write_saved_session_files(
    project: Path,
    module: Path,
    name: str,
    package: str,
    website: str,
    endpoint: str,
    operations: dict[str, SavedRead],
    *,
    schema_queries: dict[str, str] | None = None,
) -> None:
    """Package the shared saved-session CLI, login and profile metadata.

    Args:
        project: Staged package root containing its build metadata.
        module: Directory for the importable package.
        name: Installed command name.
        package: Python import name.
        website: Recorded sign-in page.
        endpoint: Recorded API address.
        operations: Saved reads and their argument descriptions.
        schema_queries: Optional operation text emitted by the typed SDK.
    """
    import tomlkit

    for filename in ("runtime_profile.py", "public_runtime.py", "public_cli.py"):
        (module / filename).write_text(Path(__file__).with_name(filename).read_text())
    (module / "_login.py").write_text(render_template("login_client.py.tmpl", website=repr(website)))
    pyproject = project / "pyproject.toml"
    parsed = tomlkit.parse(pyproject.read_text())
    parsed["project"]["scripts"][name] = f"{package}.public_cli:entrypoint"
    dependencies = parsed["project"]["dependencies"]
    for dependency in ("filelock>=3.16,<4", "platformdirs>=4,<5"):
        name_prefix = dependency.split(">", 1)[0] + ">"
        if not any(value.startswith(name_prefix) for value in dependencies):
            dependencies.append(dependency)
    pyproject.write_text(tomlkit.dumps(parsed))
    metadata = {"website": website, "endpoint": endpoint, "operations": operations}
    if schema_queries is not None:
        metadata["schemaQueries"] = schema_queries
    write_json(module / "_public.json", metadata)
