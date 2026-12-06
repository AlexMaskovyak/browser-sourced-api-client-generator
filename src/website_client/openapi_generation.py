"""Guard generated OpenAPI writes and name public reads inferred from traffic."""

import ast
import hashlib
import re
from collections.abc import Collection
from pathlib import Path

from .browser import BrowserError
from .operation_contracts import method_name

TEMPLATES = Path(__file__).with_name("templates")
OPERATION_SUFFIX_HEX_CHARACTERS = 8


def configure_openapi_writes(project, package, operations):
    """Keep upstream constructors and HTTP code while guarding both write paths."""
    module = project / package
    add_client_write_option(module / "client.py")
    (module / "_openapi_request.py").write_text((TEMPLATES / "openapi_request.py.tmpl").read_text())
    for operation in operations.values():
        if operation["write"]:
            path = project.joinpath(*operation["module"].split(".")).with_suffix(".py")
            guard_endpoint_request_builders(path)


def add_client_write_option(path):
    """Add keyword-only permission to both upstream attrs clients or reject changes."""
    source = path.read_text()
    classes = [node for node in ast.parse(source).body if isinstance(node, ast.ClassDef) and node.name in {"Client", "AuthenticatedClient"}]
    fields = [field for node in classes for field in node.body if isinstance(field, ast.AnnAssign) and isinstance(field.target, ast.Name)]
    base_fields = [field for field in fields if field.target.id == "_base_url"]
    if len(classes) != 2 or len(base_fields) != 2 or any(field.target.id == "allow_writes" for field in fields):
        raise BrowserError("Upstream OpenAPI client classes changed; no client was published.")
    lines = source.splitlines(keepends=True)
    permission_field = (TEMPLATES / "openapi_client_fields.py.tmpl").read_text()
    for field in sorted(base_fields, key=lambda node: node.lineno, reverse=True):
        lines.insert(field.lineno - 1, permission_field)
    path.write_text("from attrs.validators import instance_of\n" + "".join(lines))


def guard_endpoint_request_builders(path):
    """Wrap actual sync and async builder calls without changing their arguments."""
    source = path.read_text()
    functions = [
        node
        for node in ast.parse(source).body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in {"sync_detailed", "asyncio_detailed"}
    ]
    calls = [
        node
        for function in functions
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_get_kwargs"
    ]
    if len(functions) != 2 or len(calls) != 2:
        raise BrowserError("Upstream OpenAPI request builders changed; no client was published.")
    lines = source.splitlines(keepends=True)
    for call in sorted(calls, key=lambda node: (node.lineno, node.col_offset), reverse=True):
        line_index = call.func.lineno - 1
        line = lines[line_index]
        end = call.func.end_col_offset
        if line[end : end + 1] != "(":
            raise BrowserError("Upstream OpenAPI request call syntax changed; no client was published.")
        remaining = line[end + 1 :]
        separator = ("," if remaining.startswith("\n") else ", ") if call.args or call.keywords else ""
        lines[line_index] = line[: call.func.col_offset] + "_openapi_request.build_request(_get_kwargs, client" + separator + remaining
    path.write_text("from ... import _openapi_request\n" + "".join(lines))


def request_keyword_expressions(function: ast.FunctionDef) -> dict[str, ast.expr]:
    """Read the SDK request dictionary from the parsed Python source.

    Args:
        function: The SDK's `_get_kwargs` function as a Python syntax tree.

    Returns:
        Literal keys from the first dictionary that has both `method` and `url`,
        mapped to their unevaluated Python expressions. Return an empty mapping
        when no dictionary has both keys.
    """
    for dictionary in ast.walk(function):
        if not isinstance(dictionary, ast.Dict):
            continue
        fields = {
            key.value: value
            for key, value in zip(dictionary.keys, dictionary.values, strict=True)
            if isinstance(key, ast.Constant) and isinstance(key.value, str)
        }
        if "method" in fields and "url" in fields:
            return fields
    return {}


def request_path_template(url: ast.expr | None) -> str | None:
    """Read a literal URL or the template in the SDK's generated format call.

    Args:
        url: SDK request builder's URL expression.
    """
    match url:
        case ast.Constant(value=str() as path):
            return path
        case ast.Call(func=ast.Attribute(value=ast.Constant(value=str() as path), attr="format"), args=[]):
            return path
    return None


def inferred_read_name(path: str, used_names: Collection[str], *, operation_suffix_hex_characters: int = OPERATION_SUFFIX_HEX_CHARACTERS) -> str:
    """Name a literal GET route consistently and distinguish colliding spellings.

    Args:
        path: Literal observed GET path.
        used_names: Read method names already assigned in the generated client.
        operation_suffix_hex_characters: Number of hexadecimal characters in the operation-name suffix.
    """
    base_name = method_name("get_" + re.sub(r"[^a-zA-Z0-9_]+", "_", path).strip("_"))
    if base_name in used_names:
        suffix = hashlib.sha256(("GET " + path).encode()).hexdigest()[:operation_suffix_hex_characters]
        return f"{base_name}_{suffix}"
    return base_name
