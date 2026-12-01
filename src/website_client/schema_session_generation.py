"""Keep Ariadne's response models when adding saved reads to a browser capture."""

import ast
from pathlib import Path

from graphql import parse, print_ast

from .browser import BrowserError
from .generation import render_template, write_runtime_files
from .operation_contracts import compile_operations
from .operation_generation import captured_request_metadata, public_scalar_type, write_saved_session_files
from .operation_requests import RequestStyle


def add_schema_saved_session(project, name, website, endpoint, document, recorded_operations, request_styles):
    """Add the saved-session entry points without changing the explicit Ariadne SDK."""
    package = project.package_name
    module = project.directory / package
    tree = ast.parse((module / "client.py").read_text())
    client = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Client")
    methods = {node.name: node for node in client.body if isinstance(node, ast.FunctionDef)}
    public_ops, queries = {}, {}
    try:
        operations = compile_operations((document,))
    except ValueError as error:
        raise BrowserError(str(error)) from None
    recorded = recorded_contracts(recorded_operations)
    for operation in operations:
        original = recorded.get(operation.name)
        if original is not None and print_ast(parse(original.document)) == print_ast(parse(operation.document)):
            operation = original
        metadata = project.operations[operation.name]
        style = request_styles.get(operation.name, RequestStyle())
        project.operations[operation.name] = captured_request_metadata(operation, style) | metadata
        if operation.write:
            continue
        method = methods[metadata["method"]]
        query, arguments = sdk_read_contract(method)
        queries[operation.name] = query
        if print_ast(parse(query)) != print_ast(parse(operation.document)):
            # Ariadne can add selections required by its response types, such
            # as __typename for a discriminated union.
            project.operations[operation.name]["document"] = query
        flags = scalar_read_flags(operation, arguments)
        if flags is not None and method.name not in {"login", "close"}:
            public_ops[method.name] = {"operation": operation.name, "parameters": flags}
    if not queries:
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
    write_saved_session_files(project.directory, module, name, package, website, endpoint, public_ops, schema_queries=queries)
    return public_ops


def recorded_contracts(documents):
    """Keep original request text when its fragments can be compiled independently."""
    if not documents:
        return {}
    try:
        return {operation.name: operation for operation in compile_operations(documents)}
    except ValueError:
        # Schema normalization can resolve fragments spread across multiple
        # imported documents. In that case use the validated combined document.
        return {}


def sdk_read_contract(method):
    """Read Ariadne's emitted operation text and variable-to-argument mapping."""
    query = None
    arguments = {}
    for node in method.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "query":
            call = node.value
            if isinstance(call, ast.Call) and len(call.args) == 1 and isinstance(call.args[0], ast.Constant):
                query = call.args[0].value
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "variables" and isinstance(node.value, ast.Dict):
            arguments = {
                key.value: value.id
                for key, value in zip(node.value.keys, node.value.values, strict=True)
                if isinstance(key, ast.Constant) and isinstance(value, ast.Name)
            }
    if not isinstance(query, str):
        raise BrowserError("Could not locate the generated GraphQL query.")
    return query, arguments


def scalar_read_flags(operation, arguments):
    """Expose flags only where the upstream variable names and scalar types are known."""
    flags = []
    for variable in operation.variables:
        scalar = public_scalar_type(variable.type)
        parameter = arguments.get(variable.name)
        if scalar is None or parameter is None:
            return None
        flags.append({"wire": variable.name, "python": parameter, "type": scalar, "required": variable.required})
    return flags
