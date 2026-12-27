"""Generate typed source with upstream tools and package a standalone client."""

import ast
import hashlib
import importlib.metadata
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Collection, Mapping
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from string import Template
from typing import Any

import tomlkit
from graphql import DocumentNode, GraphQLSchema, build_schema, parse, print_ast, validate
from graphql.language.ast import OperationDefinitionNode
from openapi_python_client.strings import ClassName

from .browser import BrowserError
from .definitions import graphql_schema, openapi_operations, read_document
from .discovery import new_output
from .openapi_generation import configure_openapi_writes, request_keyword_expressions, request_path_template
from .operation_requests import RequestStyle
from .package_privacy import check_operation_values, package_openapi, package_schema

GENERATOR_TIMEOUT_SECONDS = 120
PRIVATE_DIRECTORY_MODE = 0o700
PRIVATE_FILE_MODE = 0o600
JSON_INDENT_SPACES = 2
READ_ONLY_HTTP_METHODS = {"GET", "HEAD", "OPTIONS"}
TEMPLATE_DIRECTORY = Path(__file__).with_name("templates")
RUNTIME_SOURCES = {
    "_cli.py": "client_cli.py",
    "browser.py": "browser.py",
    "dashboard_links.js": "dashboard_links.js",
    "browser_fetch.js": "browser_fetch.js",
    "session_http.py": "session_http.py",
    "session_handoff.py": "session_handoff.py",
    "native_page_read.py": "native_page_read.py",
    "http_response.py": "http_response.py",
}


@dataclass(frozen=True)
class GeneratedProject:
    """A staged SDK and its command metadata before exclusive publication.

    Backends own generated request code; shared packaging adds browser transport,
    CLI entry points and reports after backend generation succeeds."""

    directory: Path
    package_name: str
    operations: dict
    generator_name: str


def write_json(path, value):
    """Write stable, indented JSON with a final newline for reviewable output."""
    path.write_text(json.dumps(value, indent=JSON_INDENT_SPACES) + "\n")


def render_template(filename, **values):
    """Render a packaged project template with validated distribution and module names."""
    template = Template((TEMPLATE_DIRECTORY / filename).read_text())
    return template.substitute(values)


def package_name_for(name):
    """Validate a distribution name and derive its importable Python package name."""
    if not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", name):
        raise BrowserError("--name must use lowercase letters, numbers and single hyphens, " "starting with a letter.")
    package = name.replace("-", "_")
    if not package.isidentifier():
        raise BrowserError("Invalid generated Python package name.")
    return package


def run_generator(module, arguments, cwd):
    """Keep upstream diagnostics private; publish only a complete generation."""
    result = subprocess.run(
        [sys.executable, "-m", module, *arguments],
        cwd=cwd,
        capture_output=True,
        timeout=GENERATOR_TIMEOUT_SECONDS,
    )
    if result.returncode:
        raise BrowserError("Upstream generation failed. Check the validated definition and " "supported upstream features; no client was published.")


def generated_request_route(tree: ast.Module) -> tuple[str | None, str | None]:
    """Return the SDK request builder's verb and its literal or parameterized route.

    Args:
        tree: Parsed SDK endpoint module containing the request builder.
    """
    request_builder = next((node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_get_kwargs"), None)
    if request_builder is None:
        return None, None
    fields = request_keyword_expressions(request_builder)
    method = fields.get("method")
    http_method = method.value if isinstance(method, ast.Constant) and isinstance(method.value, str) else None
    return http_method, request_path_template(fields.get("url"))


def operation_metadata(project: Path, package: str, *, read_only_http_methods: Collection[str] = READ_ONLY_HTTP_METHODS) -> dict[str, dict[str, Any]]:
    """Inspect generated OpenAPI endpoint modules to build the CLI operation inventory.

    Read the verb for write guards and the route template for matching typed reads.
    Endpoint modules remain the sole request builders.

    Args:
        project: Staged package root.
        package: Import name of the generated SDK.
        read_only_http_methods: HTTP methods classified as reads.
    """
    operations = {}
    for path in sorted((project / package / "api").rglob("*.py")):
        tree = ast.parse(path.read_text())
        has_endpoint = any(isinstance(item, ast.FunctionDef) and item.name == "sync_detailed" for item in tree.body)
        if not has_endpoint:
            continue

        method, request_path = generated_request_route(tree)
        if method is None or path.stem in operations:
            raise BrowserError("Generated operation names or methods are ambiguous. " "Review the OpenAPI operation identifiers.")
        method = method.upper()
        module = ".".join(path.relative_to(project).with_suffix("").parts)
        operations[path.stem] = {
            "kind": "openapi",
            "module": module,
            "httpMethod": method,
            "httpPath": request_path,
            "write": method not in read_only_http_methods,
            "description": method + " endpoint",
        }

    return operations


def configure_openapi_package(project: Path, name: str, package: str, *, public_client: bool = False) -> None:
    """Add the selected runtime to upstream Poetry metadata, preserving its SDK setup.

    openapi-python-client owns the build settings and endpoint dependencies. Adapt
    its parsed TOML only after selecting public Python methods, so the final command
    and extra runtime dependencies are declared once. A formatting-preserving
    writer retains upstream comments and unrelated dependency/script entries.

    Args:
        project: Staged package root.
        name: Distribution and installed command name.
        package: Python import name.
        public_client: Whether the package exposes saved-session methods.
    """
    metadata_path = project / "pyproject.toml"
    metadata = tomlkit.parse(metadata_path.read_text())
    poetry = metadata["tool"]["poetry"]
    dependencies = poetry["dependencies"]
    # Browser login uses Playwright in both package variants.
    dependencies["playwright"] = ">=1.58,<2"
    dependencies["graphql-core"] = ">=3.2,<3.4"
    if public_client:
        # The public client locates a private session profile and locks it during reads.
        dependencies["filelock"] = ">=3.20,<4"
        dependencies["platformdirs"] = ">=4,<5"
    if "scripts" not in poetry:
        poetry["scripts"] = tomlkit.table()
    cli_module = "public_cli" if public_client else "_cli"
    poetry["scripts"][name] = f"{package}.{cli_module}:entrypoint"
    metadata_path.write_text(tomlkit.dumps(metadata))


def openapi_generator_input(spec):
    """Append a PDF byte-decoding fallback without changing supported alternatives.

    Upstream selects the first supported response media type. Appending its
    supported binary equivalent keeps JSON/text selection and the published
    contract intact, while allowing a PDF-only response to generate strictly.
    """
    prepared = deepcopy(spec)
    responses = list(prepared.get("components", {}).get("responses", {}).values())
    for operation in openapi_operations(prepared):
        responses.extend(operation.get("responses", {}).values())
    for response in responses:
        if not isinstance(response, dict):
            continue
        content = response.get("content", {})
        pdf = content.get("application/pdf", {})
        pdf_schema = pdf.get("schema", {})
        if isinstance(pdf_schema, dict) and pdf_schema.get("type") == "string" and pdf_schema.get("format") == "binary":
            content.setdefault("application/octet-stream", deepcopy(pdf))
    return prepared


def openapi_class_overrides(spec: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Give an OpenAPI model a unique Python name if it shadows the omission sentinel.

    Args:
        spec: Validated OpenAPI definition passed to the upstream generator.

    Returns:
        Class-name overrides keyed by the upstream generator's normalized names.
    """
    schemas = spec.get("components", {}).get("schemas", {})
    model_names = {ClassName(schema_name, "field_") for schema_name in schemas}
    if "Unset" not in model_names:
        return {}

    # Endpoint modules import the omission sentinel under the name Unset.
    replacement_name = "UnsetModel"
    suffix = 2
    while replacement_name in model_names:
        replacement_name = f"UnsetModel{suffix}"
        suffix += 1
    return {"Unset": {"class_name": replacement_name}}


def generate_openapi_project(stage: Path, name: str, package: str, spec: dict[str, Any]) -> GeneratedProject:
    """Run openapi-python-client and inspect its SDK in private staging.

    Reject backend warnings and disable post-generation shell hooks. Publication
    is the caller's responsibility after metadata extraction succeeds.

    Args:
        stage: Private workspace for the prepared definition and generated project.
        name: Distribution name passed to the upstream generator.
        package: Import name for the generated Python package.
        spec: Validated OpenAPI definition prepared for distribution.

    Returns:
        Staged SDK and its operation metadata, empty for a login-only client.

    Raises:
        BrowserError: The backend reports warnings or fails to produce declared endpoints.
    """
    # Only the backend sees the additional PDF response type.
    definition_path = stage / "openapi.json"
    configuration_path = stage / "config.json"
    project = stage / "project"
    backend_spec = openapi_generator_input(spec)
    write_json(definition_path, backend_spec)
    write_json(
        configuration_path,
        {
            "project_name_override": name,
            "package_name_override": package,
            "class_overrides": openapi_class_overrides(spec),
            # The wrapper supplies its own runtime; no shell hooks are needed.
            "post_hooks": [],
        },
    )

    # Treat every warning as a failure before packaging partial output.
    run_generator(
        "openapi_python_client",
        [
            "generate",
            "--path",
            str(definition_path),
            "--output-path",
            str(project),
            "--config",
            str(configuration_path),
            "--meta",
            "poetry",
            "--fail-on-warning",
        ],
        stage,
    )

    # Match the staged SDK to the public definition before publishing the contract.
    operations = operation_metadata(project, package)
    configure_openapi_writes(project, package, operations)
    missing_endpoints = not operations and bool(openapi_operations(spec))
    if missing_endpoints:
        raise BrowserError("No callable OpenAPI operations were generated for the declared endpoints.")
    write_json(project / "openapi.json", spec)
    return GeneratedProject(project, package, operations, "openapi-python-client")


def generate_openapi_client(
    output: str | Path,
    name: str,
    source: str,
    *,
    website: str | None = None,
    api_base_url: str | None = None,
    lineage: dict[str, Any] | None = None,
    linked_page: str | None = None,
) -> dict[str, Any]:
    """Generate and publish one SDK for an OpenAPI document of any endpoint count.

    Args:
        output: New directory where the finished package is published.
        name: Distribution and installed command name.
        source: Original OpenAPI 3.0 or 3.1 JSON or YAML.
        website: Sign-in address. None by default for a standalone SDK.
        api_base_url: Recorded API address. None by default to use the website.
        lineage: Source manifest evidence. None by default for direct generation.
        linked_page: Path for a single linked read. None by default for ordinary SDK instructions.

    Returns:
        Published report with the source digest, generator version and operation names.

    Raises:
        BrowserError: The destination exists, the definition is unsafe or invalid, or generation fails.
    """
    # All renderers share the prepared definition. Only the digest uses the original text.
    output = new_output(output)
    package = package_name_for(name)
    spec = package_openapi(source)
    with tempfile.TemporaryDirectory(prefix="website-client-generation-") as directory:
        project = generate_openapi_project(Path(directory), name, package, spec)
        write_openapi_runtime(project, name, website, linked_page)

        # Select the installed command before writing the report and publishing the staged tree.
        public_client = add_public_client(project, name, spec, website, api_base_url)
        configure_openapi_package(project.directory, name, package, public_client=public_client)
        report = write_generation_report(project, source, lineage=lineage)
        publish_tree(project.directory, output)
        return report


def write_openapi_runtime(project: GeneratedProject, name: str, website: str | None, linked_page: str | None) -> None:
    """Install the staged runtime and write instructions for the selected login workflow.

    Args:
        project: Staged SDK, possibly without callable endpoints.
        name: Distribution and installed command name.
        website: Sign-in URL or None for caller-supplied login.
        linked_page: Recorded page path for a single operation or None for ordinary SDK usage.
    """
    # Even a client with no recorded operations must retain its login command.
    write_runtime_files(project)
    if project.operations:
        write_project_readme(project, name)
    add_browser_login(project, website, name)
    if linked_page is None:
        return

    # A linked read needs just its concrete request guide.
    operation = next(iter(project.operations))
    instructions = render_template(
        "linked_page_readme.md.tmpl",
        website=website,
        shell_website=shlex.quote(website),
        path=linked_page,
        name=name,
        operation=operation,
    )
    (project.directory / "README.md").write_text(instructions)


def add_public_client(project: GeneratedProject, name: str, spec: dict[str, Any], website: str | None, api_base_url: str | None) -> bool:
    """Package supported website reads; return whether the public CLI is available.

    Args:
        project: Staged OpenAPI SDK.
        name: Installed command name.
        spec: Prepared OpenAPI document describing the available reads.
        website: Recorded sign-in page, if available.
        api_base_url: Selected API base address. Pass None for a same-site dashboard.

    Returns:
        True after writing saved-session sources and instructions. False without a sign-in URL or supported read.
    """
    if not website:
        return False
    from .public_generation import public_operations, write_public_readme, write_public_sources

    # Only recorded APIs may use inferred browser routes.
    from_browser = api_base_url is not None
    operations = public_operations(project, spec, browser_manifest=from_browser)
    if not operations:
        return False

    # Use the same operation list for Python, CLI help and README examples.
    write_public_sources(project, website, api_base_url or website, operations)
    write_public_readme(project, name, website, operations)
    return True


def add_browser_login(project: GeneratedProject, website: str | None, name: str) -> None:
    """Add the browser launcher and its instructions to the generated project.

    Args:
        project: Staged OpenAPI package to receive the launcher.
        website: Recorded HTTPS sign-in address, or None to require the caller's URL.
        name: Installed command name for this package.
    """
    login_module = render_template("login_client.py.tmpl", website=repr(website))
    root = project.directory
    (root / project.package_name / "_login.py").write_text(login_module)
    launcher = render_template("login_launcher.py.tmpl", package=project.package_name)
    (root / "client.py").write_text(launcher)
    # Install the SDK and its declared dependencies using the existing setup command.
    (root / "requirements.txt").write_text(".\n")
    distribution = importlib.metadata.distribution("browser-sourced-api-client-generator")
    license_file = next(entry for entry in distribution.files or () if entry.name == "LICENSE" and ".dist-info/" in str(entry))
    (root / "LICENSE").write_text(license_file.read_text())
    readme = root / "README.md"
    # An API operation can already own the CLI name "login". In that case the
    # package module runs browser sign-in from either an installed wheel or source.
    login_command = f"{name} login"
    if "login" in project.operations:
        login_command = f"python3 -m {project.package_name}._login login"
    instructions = render_template("login_readme.md.tmpl", login_command=login_command)
    endpoint_guide = readme.read_text() if project.operations else ("This OpenAPI definition contains zero endpoints. Browser login is available.\n")
    readme.write_text(instructions + "\n" + endpoint_guide)


@dataclass(frozen=True)
class ValidatedOperations:
    """A checked document and its named queries and mutations in source order."""

    document: DocumentNode
    operations: list[OperationDefinitionNode]


def validated_graphql_operations(schema: GraphQLSchema, operations_path: Path) -> ValidatedOperations:
    """Return a validated document with its named queries and mutations in source order.

    Args:
        schema: Complete schema used for both type validation and privacy checks.
        operations_path: Local file containing the client operations.

    Raises:
        BrowserError: The document is unreadable, invalid, anonymous or contains subscriptions.
    """
    # Hide parser diagnostics because they can quote private input.
    query_text = read_document(operations_path)
    try:
        document = parse(query_text)
        validation_errors = validate(schema, document)
        if validation_errors:
            raise ValueError()

        # Only named operations can be exposed by the synchronous CLI.
        selected = [item for item in document.definitions if isinstance(item, OperationDefinitionNode)]
        unsupported_operations = (item.name is None or item.operation.value == "subscription" for item in selected)
        cannot_generate = not selected or any(unsupported_operations)
        if cannot_generate:
            raise ValueError()
        return ValidatedOperations(document=document, operations=selected)
    except Exception:
        raise BrowserError("GraphQL operations must be named, valid against the schema, " "and queries or mutations.") from None


def graphql_operation_metadata(selected: list[OperationDefinitionNode]) -> dict[str, dict[str, Any]]:
    """Map validated operations to Ariadne method names and explicit write flags.

    Args:
        selected: Named operations passed to the uncustomized Ariadne generator.
    """
    from ariadne_codegen.utils import process_name

    operations = {
        item.name.value: {
            "kind": "graphql",
            "method": process_name(item.name.value, convert_to_snake_case=True),
            "write": item.operation.value == "mutation",
            "description": "GraphQL " + item.operation.value,
        }
        for item in selected
    }
    method_names = {item["method"] for item in operations.values()}
    if len(method_names) != len(operations):
        raise BrowserError("GraphQL operation names collide as Python method names.")
    return operations


def write_graphql_configuration(stage, project, package, schema_sdl, document):
    """Write local schema, operation and Ariadne configuration files into staging."""
    schema_path = stage / "schema.graphql"
    operations_path = stage / "operations.graphql"
    configuration_path = stage / "config.toml"
    schema_path.write_text(schema_sdl)
    operations_path.write_text(print_ast(document))
    codegen_settings = {
        "schema_path": str(schema_path),
        "queries_path": str(operations_path),
        "target_package_name": package,
        "target_package_path": str(project),
        "async_client": False,
        "multipart_uploads": False,
        "include_comments": "none",
    }
    configuration_path.write_text(tomlkit.dumps({"tool": {"ariadne-codegen": codegen_settings}}))
    return configuration_path


def generate_graphql_project(stage: Path, name: str, package: str, source: str, operations_path: Path | None) -> GeneratedProject:
    """Build a schema-backed synchronous GraphQL SDK through Ariadne in private staging.

    Validate the supplied schema and operations before invoking Ariadne. The schema
    supplies the response model types. Subscriptions cannot run through this synchronous CLI.

    Args:
        stage: Private build directory.
        name: Distribution and installed command name.
        package: Python import name.
        source: GraphQL schema text.
        operations_path: File containing named queries or mutations. None is rejected.

    Returns:
        Staged SDK with method metadata for the validated operations.

    Raises:
        BrowserError: A definition is missing, invalid, unsafe or unsupported by the backend.
    """
    if not operations_path:
        raise BrowserError("GraphQL generation requires --operations as well as --graphql-schema.")
    # Both validation and the privacy visitor need the same declared input types.
    normalized_schema = graphql_schema(source)
    schema_sdl = package_schema(normalized_schema)
    schema = build_schema(schema_sdl)
    validated = validated_graphql_operations(schema, operations_path)
    check_operation_values(validated.document, schema=schema)

    # Only validated public inputs can reach the backend and the published copies.
    project = stage / "project"
    project.mkdir()
    configuration_path = write_graphql_configuration(stage, project, package, schema_sdl, validated.document)
    run_generator(
        "ariadne_codegen",
        ["--config", str(configuration_path)],
        stage,
    )

    # Attach documentation only to methods emitted for the selected operations.
    operations = graphql_operation_metadata(validated.operations)
    from .schema_session_generation import document_sdk_methods

    document_sdk_methods(project / package / "client.py", validated.operations, operations)
    (project / "pyproject.toml").write_text(render_template("graphql_pyproject.toml.tmpl", name=name, package=package))
    (project / "schema.graphql").write_text(schema_sdl)
    (project / "operations.graphql").write_text(print_ast(validated.document) + "\n")
    return GeneratedProject(project, package, operations, "ariadne-codegen")


def write_runtime_files(project: GeneratedProject, *, runtime_sources: Mapping[str, str] = RUNTIME_SOURCES) -> None:
    """Copy only the standalone runtime, never the generator implementation.

    Args:
        project: Staged SDK with its package path and generated operation metadata.
        runtime_sources: Generated runtime filenames paired with their source filenames.
    """
    target = project.directory / project.package_name
    target.joinpath("py.typed").write_text("")
    for output_name, source_name in runtime_sources.items():
        target.joinpath(output_name).write_text(Path(__file__).with_name(source_name).read_text())
    write_json(target / "_operations.json", project.operations)


def write_project_readme(
    project: GeneratedProject, name: str, *, saved_session: str = "", recorded_endpoint: bool = False, browser_login: bool = False
) -> None:
    """Prepend install and command instructions for the interfaces this package exposes.

    Args:
        project: Staged SDK whose README receives the usage instructions.
        name: Installed command name.
        saved_session: Rendered instructions for the saved-session read, if available.
        recorded_endpoint: Whether the reader can find the API address in the generation report.
        browser_login: Whether login is reserved for the sign-in command.
    """
    readme = project.directory / "README.md"
    upstream_readme = readme.read_text() if readme.exists() else ""
    openapi = project.generator_name == "openapi-python-client"
    commands = "".join(f"- `{operation}`\n" for operation in sorted(project.operations) if operation != "login" or not browser_login)
    if openapi:
        endpoint_instructions = (
            "For an OpenAPI command, copy the service base URL from `servers[].url` in "
            "`openapi.json`. If it is relative or missing, get the full base URL from the service's API documentation."
        )
    elif recorded_endpoint:
        endpoint_instructions = (
            "Use the full GraphQL endpoint, including its path. Copy `lineage.service.endpoint` from the generated "
            "`generation.json`. That is the selected service's `services[].endpoint` in the input manifest. "
            "If you received only the wheel, ask the person who generated it for that endpoint."
        )
    else:
        endpoint_instructions = "Get the full GraphQL endpoint, including its path, from the service's API documentation or the service owner."
    if saved_session:
        endpoint_instructions = (
            "Use these commands only when you want to supply the API address explicitly. "
            "The saved-session read above already uses the recorded endpoint.\n\n" + endpoint_instructions
        )
    saved_note = (
        " When the top-level help labels a command “Reads remote data,” it " "also works with a saved session and operation arguments alone."
        if saved_session
        else ""
    )
    introduction = render_template(
        "client_readme.md.tmpl",
        name=name,
        saved_session=saved_session,
        saved_note=saved_note,
        commands=commands,
        endpoint_instructions=endpoint_instructions,
    )
    openapi_examples = (render_template("openapi_usage_readme.md.tmpl") + "\n") if openapi else ""
    readme.write_text(introduction + openapi_examples + upstream_readme)


def write_generation_report(project, source, operations_source=None, lineage=None):
    """Record source hashes, backend version and validation scope without claiming live use."""
    report = {
        "generator": project.generator_name,
        "generatorVersion": importlib.metadata.version(project.generator_name),
        "definitionSha256": hashlib.sha256(source.encode()).hexdigest(),
        "operations": list(project.operations),
        "liveVerified": False,
    }
    if project.generator_name == "ariadne-codegen":
        report.update(generationMode="graphql-schema", schemaValidated=True)
    else:
        report.update(generationMode="openapi", definitionValidated=True)
    if operations_source is not None:
        report["operationsSha256"] = hashlib.sha256(operations_source.encode()).hexdigest()
        report["generatedOperationsSha256"] = hashlib.sha256((project.directory / "operations.graphql").read_bytes()).hexdigest()
    if lineage is not None:
        report["lineage"] = lineage
    write_json(project.directory / "generation.json", report)
    return report


def publish_tree(source, output):
    """Create private output exclusively; preserve existing files on failure."""
    output = new_output(output)
    output.mkdir(mode=PRIVATE_DIRECTORY_MODE)
    try:
        for path in sorted(source.rglob("*")):
            if path.is_symlink():
                raise ValueError()
            target = output / path.relative_to(source)
            if path.is_dir():
                target.mkdir(mode=PRIVATE_DIRECTORY_MODE)
            else:
                descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, PRIVATE_FILE_MODE)
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(path.read_bytes())
    except Exception:
        raise BrowserError("Client publication was incomplete. " "Inspect the new output directory before retrying.") from None


def generate(
    output: str | Path,
    name: str = "service-client",
    openapi: str | Path | None = None,
    schema: str | Path | None = None,
    operations: str | Path | None = None,
    lineage: dict[str, Any] | None = None,
    *,
    website: str | None = None,
    api_endpoint: str | None = None,
    observed_request_styles: dict[str, RequestStyle] | None = None,
    recorded_operations: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Generate a schema-backed client, then publish it into a new directory.

    Read local OpenAPI or GraphQL definitions, invoke the selected backend in private
    staging and add shared runtime files. Existing output is never overwritten.
    Operation-only generation is dispatched separately by pipeline.generate_from_manifest.

    Args:
        output: New directory where the finished package is published.
        name: Distribution and installed command name.
        openapi: File containing an OpenAPI specification.
        schema: File containing a GraphQL schema.
        operations: File containing the selected GraphQL operations.
        lineage: Evidence linking the output to its source manifest.
        website: Recorded sign-in page, if available.
        api_endpoint: Recorded API address used after sign-in.
        observed_request_styles: HTTP conventions observed for named operations.
        recorded_operations: Original operation documents used to preserve captured request text.
    """
    if openapi:
        return generate_openapi_client(output, name, read_document(openapi), lineage=lineage)

    output = new_output(output)
    package = package_name_for(name)
    source = read_document(schema)
    operations_source = read_document(operations) if operations else None
    with tempfile.TemporaryDirectory(prefix="website-client-generation-") as directory:
        stage = Path(directory)
        if operations_source is not None:
            operations = stage / "input-operations.graphql"
            operations.write_text(operations_source, encoding="utf-8")
        project = generate_graphql_project(stage, name, package, source, operations)
        write_runtime_files(project)
        saved_session = ""
        if website and api_endpoint:
            from .operation_generation import saved_session_documentation
            from .schema_session_generation import add_schema_saved_session

            reads = add_schema_saved_session(project, name, website, api_endpoint, operations_source, recorded_operations, observed_request_styles or {})
            saved_session = saved_session_documentation(reads, package, name)
        write_project_readme(project, name, saved_session=saved_session, recorded_endpoint=lineage is not None, browser_login=bool(saved_session))
        report = write_generation_report(project, source, operations_source, lineage)
        publish_tree(project.directory, output)
        return report
