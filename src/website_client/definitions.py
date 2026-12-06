"""Validate real service definitions without resolving external references."""

import json
from pathlib import Path
from typing import Any

import yaml
from graphql import build_client_schema, build_schema, print_schema, validate_schema
from openapi_spec_validator import validate as validate_openapi

from .browser import BrowserError

MAX_API_DOCUMENT_BYTES = 8 * 1024 * 1024
# Bound recursive reference inspection before calling the schema validator.
MAX_REFERENCE_NESTING_DEPTH = 80


def read_document(path: str | Path, *, max_document_bytes: int = MAX_API_DOCUMENT_BYTES) -> str:
    """Read and return a local UTF-8 API definition.

    Args:
        path: Path to the definition file.
        max_document_bytes: Maximum file size, in bytes.

    Raises:
        BrowserError: The file could not be decoded or read within the size limit.
    """
    try:
        document = Path(path)
        if document.stat().st_size > max_document_bytes:
            raise BrowserError(f"Definition exceeds the {max_document_bytes:,}-byte limit.")
        return document.read_text(encoding="utf-8")
    except BrowserError:
        raise
    except Exception:
        raise BrowserError("Definition could not be read. Supply a readable UTF-8 file.") from None


def no_external_refs(value: object, depth: int = 0, *, max_nesting_depth: int = MAX_REFERENCE_NESTING_DEPTH) -> None:
    """Reject nonlocal references before handing a document to the OpenAPI validator.

    Args:
        value: Parsed document, or the current value inside it during recursion.
        depth: Number of levels below the document root.
        max_nesting_depth: Maximum depth at which to check a value.

    Raises:
        BrowserError: A reference points outside the document, or its nesting
            exceeds the supported depth.
    """
    if depth > max_nesting_depth:
        raise BrowserError("Definition exceeds the supported nesting limit.")
    if isinstance(value, dict):
        if "$ref" in value and (not isinstance(value["$ref"], str) or not value["$ref"].startswith("#/")):
            raise BrowserError("Bundle external references into the definition before importing it.")
        for item in value.values():
            no_external_refs(item, depth + 1, max_nesting_depth=max_nesting_depth)
    elif isinstance(value, list):
        for item in value:
            no_external_refs(item, depth + 1, max_nesting_depth=max_nesting_depth)


def openapi_document(value: object) -> dict[str, Any]:
    """Return a validated OpenAPI 3.0 or 3.1 document.

    Args:
        value: JSON or YAML document text, or the parsed mapping.

    Returns:
        The OpenAPI mapping, keyed by field names such as `paths` and `servers`.

    Raises:
        BrowserError: The definition is invalid or refers to another document.
    """
    try:
        if isinstance(value, str):
            value = yaml.safe_load(value)
        if not isinstance(value, dict) or not str(value.get("openapi", "")).startswith(("3.0.", "3.1.")):
            raise BrowserError("Supply an OpenAPI 3.0 or 3.1 definition.")
        no_external_refs(value)
        validate_openapi(value)
        return value
    except BrowserError:
        raise
    except Exception:
        raise BrowserError("OpenAPI definition is invalid. Validate or bundle the source document first.") from None


def openapi_operations(spec: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the declared HTTP operations in document order.

    Args:
        spec: Parsed OpenAPI document with route entries in its `paths` mapping.

    Returns:
        Operation records, each with the fields declared for its HTTP method at
        that route. Returns an empty list when no route declares a method.
    """
    methods = {"get", "post", "put", "patch", "delete", "head", "options", "trace"}
    route_definitions = (definition for path, definition in spec.get("paths", {}).items() if path.startswith("/"))
    return [operation for route in route_definitions for method, operation in route.items() if method in methods]


def graphql_schema(value: object) -> str:
    """Return normalized GraphQL schema language text with a final newline.

    Args:
        value: Schema language text, complete introspection JSON, or a parsed
            introspection result.

    Raises:
        BrowserError: The input does not describe a valid complete schema.
    """
    try:
        if isinstance(value, str):
            if value.lstrip().startswith("{"):
                value = json.loads(value)
            else:
                schema = build_schema(value)
        if isinstance(value, dict):
            if value.get("errors"):
                raise ValueError()
            data = value.get("data", value)
            if not isinstance(data, dict) or not isinstance(data.get("__schema"), dict):
                raise ValueError()
            schema = build_client_schema(data)
        if validate_schema(schema):
            raise ValueError()
        return print_schema(schema) + "\n"
    except Exception:
        raise BrowserError("Supply a valid complete GraphQL schema or successful introspection response. Operations alone are not a schema.") from None
