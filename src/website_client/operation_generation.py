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

    Returns:
        The published report with generated operation names, document hashes and source evidence.

    Raises:
        BrowserError: The documents, request styles or destination cannot be used safely.
    """
    # Check every selected document before rendering any request or writing a project.
    operations = checked_service_operations(manifest, target)
    package = package_name_for(name)
    styles = request_styles(manifest, target.endpoint)
    website = captured_website(manifest, target)

    # Keep all generated files private until the project and report are complete.
    with tempfile.TemporaryDirectory(prefix="website-client-operations-") as directory:
        project = Path(directory) / "project"
        generated = stage_operation_package(project, name, package, operations, styles)
        write_operation_guides(generated, name, operations, website, target.endpoint)
        report = operation_report(generated, operations, lineage)
        write_json(project / "generation.json", report)
        publish_tree(project, output)
        return report


def checked_service_operations(manifest: Manifest, target: Service) -> tuple[Operation, ...]:
    """Return compiled operations or raise BrowserError for invalid or private requests.

    Args:
        manifest: Captured definitions indexed by their manifest identifiers.
        target: Service selecting one or more operation documents.
    """
    # Resolve the selected documents before checking their kinds.
    artifacts = {item.id: item for item in manifest.artifacts}
    documents = tuple(artifacts[ref] for ref in target.operation_artifacts)
    invalid_kinds = (item.kind is not Kind.GRAPHQL_OPERATIONS for item in documents)
    has_other_definitions = any(invalid_kinds)
    if has_other_definitions:
        raise BrowserError("Operation client requires operation documents.")

    # Compile together to detect conflicting names while preserving source-local fragments.
    sources = tuple(item.content for item in documents)
    try:
        operations = compile_operations(sources)
    except ValueError as error:
        raise BrowserError(str(error)) from None

    # Check the exact request text shared by the runtime, metadata and published documents.
    for operation in operations:
        document = parse(operation.document)
        check_operation_values(document)
    return operations


def stage_operation_package(project: Path, name: str, package: str, operations: tuple[Operation, ...], styles: Mapping[str, RequestStyle]) -> GeneratedProject:
    """Write a standalone SDK and return its staged location and request metadata.

    Args:
        project: New private directory for the package.
        name: Distribution and installed command name.
        package: Python import name.
        operations: Compiled and checked queries and mutations in publication order.
        styles: Observed request conventions by operation name. Unobserved operations use POST.

    Raises:
        BrowserError: Captured request evidence contradicts an operation.
    """
    # Derive both the callable methods and their runtime data from the same request conventions.
    metadata = {}
    methods = []
    for operation in operations:
        style = styles.get(operation.name, RequestStyle())
        metadata[operation.name] = checked_request_metadata(operation, style)
        methods.append(render_operation_method(operation, download=style.download is not None))

    # Copy runtime sources so installed clients never import the generator.
    module = project / package
    module.mkdir(parents=True)
    (module / "__init__.py").write_text(render_template("operations_init.py.tmpl"))
    (module / "client.py").write_text(render_template("operations_client.py.tmpl", methods="\n".join(methods)))
    for filename in ("operation_contracts.py", "operation_runtime.py"):
        (module / filename).write_text(Path(__file__).with_name(filename).read_text())
    (project / "pyproject.toml").write_text(render_template("operations_pyproject.toml.tmpl", name=name, package=package))
    generated = GeneratedProject(project, package, metadata, "browser-sourced-api-client-generator")
    write_runtime_files(generated)

    # Ship the checked documents alongside the runtime for inspection.
    sources = project / "operations"
    sources.mkdir()
    for operation in operations:
        (sources / (operation.method + ".graphql")).write_text(operation.document)
    return generated


def checked_request_metadata(operation: Operation, style: RequestStyle) -> dict[str, Any]:
    """Return request metadata with optional download instructions or raise BrowserError on conflicts.

    Args:
        operation: Compiled query or mutation.
        style: Captured HTTP conventions and optional PDF download evidence.
    """
    # Never repair an observed GET mutation by silently changing its HTTP verb.
    mutation_over_get = operation.write and style.method is RequestMethod.GET
    if mutation_over_get:
        raise BrowserError("A captured mutation cannot be generated as GET.")
    metadata = captured_request_metadata(operation, style)
    if style.download is None:
        return metadata

    # The PDF workflow must identify exactly one selected record.
    single_input = len(operation.variables) == 1
    selected_id = single_input and operation.variables[0].name == style.download["variable"]
    valid_download = not operation.write and selected_id and operation.variables[0].type == "ID!"
    if not valid_download:
        raise BrowserError("Download metadata does not match the query's selected-record variable.")
    metadata["download"] = style.download
    metadata["description"] = "Download selected PDF bytes using the observed query and same-origin GET."
    return metadata


def render_operation_method(operation: Operation, *, download: bool) -> str:
    """Return the Python method source for a checked operation.

    Args:
        operation: Named operation with variables in declaration order.
        download: True for a PDF method returning bytes, False for a JSON response.
    """
    # Keyword-only inputs preserve variable order when optional inputs come first.
    parameters = (render_variable(item) for item in operation.variables)
    signature = "self, *, " + ", ".join(parameters) if operation.variables else "self"
    bindings = (f"{item.parameter!r}: {item.parameter}" for item in operation.variables)
    arguments = "{" + ", ".join(bindings) + "}"
    return render_template(
        "operations_method.py.tmpl",
        method=operation.method,
        signature=signature,
        docstring=operation_docstring(operation, download=download),
        return_type="bytes" if download else "dict[str, Any]",
        arguments=arguments,
        operation_name=repr(operation.name),
    )


def write_operation_guides(generated: GeneratedProject, name: str, operations: tuple[Operation, ...], website: str | None, endpoint: str) -> None:
    """Write the saved-session interface when available and the README for the staged package.

    Args:
        generated: Staged SDK containing checked request metadata.
        name: Installed command name.
        operations: Published queries and mutations sorted by operation name.
        website: Recorded login address or None for an imported document.
        endpoint: Selected API address for saved-session calls.
    """
    # Only observed websites support the browser sign-in workflow.
    project = generated.directory
    package = generated.package_name
    public_ops = {}
    if website:
        public_ops = write_public_operation_files(project, project / package, name, package, website, endpoint, operations)

    # Include write and download instructions only when the client exposes those operations.
    write_flags = (operation.write for operation in operations)
    has_writes = any(write_flags)
    write_instructions = render_template("graphql_write_readme.md.tmpl", package=package) if has_writes else ""
    downloads = download_documentation(operations, generated.operations, package, name)
    instructions = render_template("operations_readme.md.tmpl") + write_instructions + downloads
    (project / "README.md").write_text(instructions)
    saved_session = saved_session_documentation(public_ops, package, name)
    write_project_readme(generated, name, saved_session=saved_session, recorded_endpoint=True, browser_login=bool(website))


def operation_report(generated: GeneratedProject, operations: tuple[Operation, ...], lineage: dict[str, Any]) -> dict[str, Any]:
    """Return generator details, request digests and verification limits for the published report.

    Args:
        generated: Staged SDK containing the request metadata used at runtime.
        operations: Checked documents used for the per-operation hashes.
        lineage: Evidence linking the output to its source manifest.
    """
    # Hash the generated requests without claiming schema or live server validation.
    metadata = encoded(generated.operations).encode()
    digests = {item.name: hashlib.sha256(item.document.encode()).hexdigest() for item in operations}
    return {
        "generator": generated.generator_name,
        "generatorVersion": importlib.metadata.version(generated.generator_name),
        "generationMode": "operation-documents",
        "schemaValidated": False,
        "responseModels": "JSON dictionaries",
        "operations": [item.name for item in operations],
        "operationsSha256": hashlib.sha256(metadata).hexdigest(),
        "operationDocumentSha256": digests,
        "liveVerified": False,
        "lineage": lineage,
        "limitations": ["Unknown custom input fields and response types require an optional schema or service validation."],
    }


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
