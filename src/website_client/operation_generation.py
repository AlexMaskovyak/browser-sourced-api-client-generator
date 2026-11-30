"""Generate callable Python methods and CLI commands from operation contracts."""

import hashlib
import importlib.metadata
import json
import tempfile
from dataclasses import asdict
from pathlib import Path

from .browser import BrowserError, origin
from .discovery_manifest.model import encoded
from .discovery_manifest.records import Kind, Manifest, Service
from .generation import GeneratedProject, package_name_for, publish_tree, render_template, write_json, write_project_readme, write_runtime_files
from .operation_contracts import compile_operations
from .operation_requests import RequestMethod, RequestStyle, request_styles


def operation_docstring(operation, download=False):
    """Describe only behavior known from the captured operation contract.

    A captured document provides names and declared types, not authoritative
    business descriptions. Do not invent meanings for custom input fields.
    """
    action = "Send the GraphQL mutation" if operation.write else "Run the GraphQL query"
    lines = [f"{action} {operation.name}.", ""]
    if operation.write:
        lines.extend(["Requires a client constructed with allow_writes=True.", ""])
    if operation.variables:
        lines.append("Args:")
        for variable in operation.variables:
            requirement = "Required." if variable.required else "Defaults to UNSET, leaving the variable for the server to resolve."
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


def generate_operation_client(manifest: Manifest, target: Service, output, name, lineage):
    """Publish a standalone SDK from one service's captured operation documents.

    Compile and validate every document before writing a temporary project.
    Publication refuses an existing output; authentication is never copied from
    the manifest into the SDK. Request conventions come from captured evidence.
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
        # An imported document has no observed HTTP verb. POST is the explicit
        # default; a captured GET mutation is invalid rather than silently repaired.
        style = styles.get(operation.name, RequestStyle())
        if operation.write and style.method is RequestMethod.GET:
            raise BrowserError("A captured mutation cannot be generated as GET.")
        metadata[operation.name] = {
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
        parameters = [item.parameter + ": Any" + ("" if item.required else " = UNSET") for item in operation.variables]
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
        website = captured_website(manifest)
        (project / "pyproject.toml").write_text(render_template("operations_pyproject.toml.tmpl", name=name, package=package))
        generated = GeneratedProject(project, package, metadata, "browser-sourced-api-client-generator")
        write_runtime_files(generated)
        if website:
            write_public_operation_files(project, module, name, package, website, target.endpoint, operations)
        sources = project / "operations"
        sources.mkdir()
        for operation in operations:
            (sources / (operation.method + ".graphql")).write_text(operation.document)
        (project / "README.md").write_text(
            render_template("operations_readme.md.tmpl", package=package)
            + handoff_documentation(operations, metadata, package, name)
            + download_documentation(operations, metadata, package, name)
        )
        write_project_readme(generated, name)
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


def handoff_documentation(operations, metadata, package, command):
    """Show both installed entry points using the first operation eligible for handoff."""
    for operation in operations:
        item = metadata[operation.name]
        if operation.kind != "query" or operation.variables or item["httpMethod"] != "POST" or "download" in item:
            continue
        return render_template("graphql_handoff_readme.md.tmpl", package=package, command=command, operation=operation.name, method=operation.method)
    return ""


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


def captured_website(manifest: Manifest) -> str | None:
    """Return the validated sign-in website URL when browser discovery reports agree."""
    websites = []
    for document in manifest.artifacts:
        if document.kind is not Kind.REPORT or document.name != "discovery.json":
            continue
        try:
            report = json.loads(document.content)
        except Exception:
            continue
        if not isinstance(report, dict) or report.get("source") != "browser":
            continue
        website = report.get("website")
        if not isinstance(website, str):
            return None
        try:
            origin(website)
        except BrowserError:
            return None
        websites.append(website)
    if not websites or any(value != websites[0] for value in websites):
        return None
    return websites[0]


def public_scalar_type(graphql_type: str) -> str | None:
    """Map standard GraphQL scalar variable types to public CLI argument types."""
    base = graphql_type.rstrip("!")
    return {"String": "string", "ID": "string", "Int": "integer", "Float": "number", "Boolean": "boolean"}.get(base)


def write_public_operation_files(project: Path, module: Path, name: str, package: str, website: str, endpoint: str, operations):
    """Bundle login, private profile storage, and normalized public CLI support."""
    import tomlkit

    for filename in ("runtime_profile.py", "public_runtime.py", "public_cli.py"):
        (module / filename).write_text(Path(__file__).with_name(filename).read_text())
    (module / "_login.py").write_text(render_template("login_client.py.tmpl", website=repr(website)))
    pyproject = project / "pyproject.toml"
    parsed = tomlkit.parse(pyproject.read_text())
    parsed["project"]["scripts"][name] = f"{package}.public_cli:entrypoint"
    pyproject.write_text(tomlkit.dumps(parsed))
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
    write_json(module / "_public.json", {"website": website, "endpoint": endpoint, "operations": public_ops})
