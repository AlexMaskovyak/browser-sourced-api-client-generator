"""Keep Ariadne's response models when adding saved reads to a browser capture."""

import ast
from pathlib import Path
from typing import Any

from graphql import parse, print_ast
from graphql.language.ast import OperationDefinitionNode

from .browser import BrowserError
from .generation import GeneratedProject, render_template, write_runtime_files
from .operation_contracts import Operation, compile_operations
from .operation_generation import SavedParameter, SavedRead, captured_request_metadata, public_scalar_type, write_saved_session_files
from .operation_requests import RequestStyle


def document_sdk_methods(path: Path, operations: list[OperationDefinitionNode], metadata: dict[str, dict[str, Any]]) -> None:
    """Add operation argument descriptions to Ariadne's generated methods.

    Args:
        path: Generated Client source file.
        operations: The named operations validated against the schema.
        metadata: Mapping from each operation name to its generated SDK method.
    """
    source = path.read_text()
    tree = ast.parse(source)
    client = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Client")
    methods_by_name = {node.name: node for node in client.body if isinstance(node, ast.FunctionDef)}
    insertions: list[tuple[int, str]] = []

    for operation in operations:
        operation_name = operation.name.value
        method = methods_by_name[metadata[operation_name]["method"]]
        if ast.get_docstring(method):
            continue
        _, arguments_by_variable = sdk_read_contract(method)
        descriptions = []
        for variable in operation.variable_definitions or ():
            variable_name = variable.variable.name.value
            argument_name = arguments_by_variable.get(variable_name)
            if argument_name is None:
                continue
            declared_type = print_ast(variable.type)
            required = variable.type.kind == "non_null_type" and variable.default_value is None
            usage = "Required." if required else "Omit to leave this variable out of the request."
            descriptions.append(f"    {argument_name}: Value for ${variable_name} ({declared_type}). {usage}")

        docstring = [f"Run {operation_name} against the API."]
        if descriptions:
            docstring.extend(["", "Args:", *descriptions])
        docstring.extend(["", "Returns:", "    The validated response model."])
        first_statement = method.body[0]
        indentation = " " * first_statement.col_offset
        docstring_source = repr("\n".join(docstring))
        insertions.append((first_statement.lineno - 1, f"{indentation}{docstring_source}\n"))

    # Insert from the bottom so the original AST line numbers remain valid.
    lines = source.splitlines(keepends=True)
    for line_number, insertion in sorted(insertions, reverse=True):
        lines.insert(line_number, insertion)
    path.write_text("".join(lines))


def add_schema_saved_session(
    project: GeneratedProject,
    name: str,
    website: str,
    endpoint: str,
    document: str,
    recorded_operations: tuple[str, ...],
    request_styles: dict[str, RequestStyle],
) -> dict[str, SavedRead]:
    """Add the saved-session entry points without changing the explicit Ariadne SDK.

    Args:
        project: Staged Ariadne SDK.
        name: Installed command name.
        website: Recorded sign-in page.
        endpoint: Recorded API address.
        document: Operations validated against the selected schema.
        recorded_operations: Source documents that retain the original request text.
        request_styles: Observed HTTP conventions indexed by operation name.
    """
    package = project.package_name
    module = project.directory / package
    sdk_tree = ast.parse((module / "client.py").read_text())
    sdk_class = next(node for node in sdk_tree.body if isinstance(node, ast.ClassDef) and node.name == "Client")
    methods_by_name = {node.name: node for node in sdk_class.body if isinstance(node, ast.FunctionDef)}
    saved_reads: dict[str, SavedRead] = {}
    sdk_queries: dict[str, str] = {}

    try:
        operations = compile_operations((document,))
    except ValueError as error:
        raise BrowserError(str(error)) from None
    captured_reads = recorded_contracts(recorded_operations)
    for operation in operations:
        normalized_document = print_ast(parse(operation.document))
        captured_operation = captured_reads.get(operation.name)
        if captured_operation is not None and print_ast(parse(captured_operation.document)) == normalized_document:
            operation = captured_operation

        metadata = project.operations[operation.name]
        style = request_styles.get(operation.name, RequestStyle())
        project.operations[operation.name] = captured_request_metadata(operation, style) | metadata
        if operation.write:
            continue
        method = methods_by_name[metadata["method"]]
        query, arguments = sdk_read_contract(method)
        sdk_queries[operation.name] = query
        if print_ast(parse(query)) != normalized_document:
            # Ariadne can add selections required by its response types, such
            # as __typename for a discriminated union.
            project.operations[operation.name]["document"] = query
        flags = scalar_read_flags(operation, arguments)
        if flags is not None and method.name not in {"login", "close"}:
            saved_reads[method.name] = {"operation": operation.name, "parameters": flags}
    if not sdk_queries:
        return {}
    for filename in ("operation_runtime.py", "operation_contracts.py"):
        (module / filename).write_text(Path(__file__).with_name(filename).read_text())
    write_runtime_files(project)
    (module / "_saved_client.py").write_text(render_template("schema_saved_client.py.tmpl"))
    init = module / "__init__.py"
    source = init.read_text()
    if "from .client import Client" not in source:
        raise BrowserError("Could not locate the generated GraphQL client export.")
    init.write_text(source.replace("from .client import Client", "from ._saved_client import Client"))
    write_saved_session_files(project.directory, module, name, package, website, endpoint, saved_reads, schema_queries=sdk_queries)
    return saved_reads


def recorded_contracts(documents: tuple[str, ...]) -> dict[str, Operation]:
    """Keep original request text when its fragments can be compiled independently.

    Args:
        documents: Original captured operation documents.
    """
    if not documents:
        return {}
    try:
        return {operation.name: operation for operation in compile_operations(documents)}
    except ValueError:
        # Schema normalization can resolve fragments spread across multiple
        # imported documents. In that case use the validated combined document.
        return {}


def sdk_read_contract(method: ast.FunctionDef) -> tuple[str, dict[str, str]]:
    """Read Ariadne's emitted operation text and variable-to-argument mapping.

    Args:
        method: Parsed SDK client method containing query and argument assignments.
    """
    execute = next(
        (node for node in ast.walk(method) if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "execute"),
        None,
    )
    if execute is None:
        raise BrowserError("Could not locate the generated GraphQL execution call.")
    execution_inputs = {keyword.arg: keyword.value for keyword in execute.keywords}
    local_values: dict[str, ast.expr] = {}

    # Ariadne renames a local when an API argument already uses its name.
    # Follow the values passed to execute rather than assuming local names.
    for statement in method.body:
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1 and isinstance(statement.targets[0], ast.Name):
            local_values[statement.targets[0].id] = statement.value
        if isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name) and statement.value is not None:
            local_values[statement.target.id] = statement.value

    query_input = execution_inputs.get("query")
    query_expression = local_values.get(query_input.id) if isinstance(query_input, ast.Name) else query_input
    if isinstance(query_expression, ast.Call) and len(query_expression.args) == 1:
        query_expression = query_expression.args[0]
    if not isinstance(query_expression, ast.Constant) or not isinstance(query_expression.value, str):
        raise BrowserError("Could not locate the generated GraphQL query.")

    variables_input = execution_inputs.get("variables")
    variables = local_values.get(variables_input.id) if isinstance(variables_input, ast.Name) else variables_input
    arguments = {}
    if isinstance(variables, ast.Dict):
        arguments = {
            key.value: value.id
            for key, value in zip(variables.keys, variables.values, strict=True)
            if isinstance(key, ast.Constant) and isinstance(key.value, str) and isinstance(value, ast.Name)
        }
    return query_expression.value, arguments


def scalar_read_flags(operation: Operation, arguments: dict[str, str]) -> list[SavedParameter] | None:
    """Expose flags only where the upstream variable names and scalar types are known.

    Args:
        operation: Compiled operation with declared variable types.
        arguments: Mapping from server-side variable names to SDK parameter names.
    """
    flags = []
    for variable in operation.variables:
        scalar = public_scalar_type(variable.type)
        parameter = arguments.get(variable.name)
        if scalar is None or parameter is None:
            return None
        flags.append({"wire": variable.name, "python": parameter, "type": scalar, "required": variable.required})
    return flags
