"""Validate real service definitions without resolving external references."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import yaml
from graphql import build_client_schema, build_schema, print_schema, validate_schema
from openapi_spec_validator import validate as validate_openapi

from .browser import BrowserError

if TYPE_CHECKING:
    from .discovery_manifest.wire_format import JSONValue

MAX_API_DOCUMENT_BYTES = 8 * 1024 * 1024
# Bound recursive reference inspection before calling the schema validator.
MAX_REFERENCE_NESTING_DEPTH = 80


def read_document(path):
    """Read a UTF-8 definition within the file-size limit, hiding filesystem diagnostics."""
    try:
        path = Path(path)
        if path.stat().st_size > MAX_API_DOCUMENT_BYTES:
            raise ValueError()
        text = path.read_text(encoding="utf-8")
        return text
    except Exception:
        raise BrowserError("Definition could not be read or exceeds the 8 MiB limit.") from None


def no_external_refs(value, depth=0):
    """Reject nonlocal $ref values and excessive nesting before schema validation."""
    if depth > MAX_REFERENCE_NESTING_DEPTH:
        raise BrowserError("Definition exceeds the supported nesting limit.")
    if isinstance(value, dict):
        if "$ref" in value and (not isinstance(value["$ref"], str) or not value["$ref"].startswith("#/")):
            raise BrowserError("Bundle external references into the definition before importing it.")
        for item in value.values():
            no_external_refs(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            no_external_refs(item, depth + 1)


def openapi_document(value):
    """Parse and validate OpenAPI 3.0/3.1 without permitting external reference resolution."""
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


def openapi_operations(spec: dict[str, JSONValue]) -> list[dict[str, JSONValue]]:
    """Return the declared path operations in document order.

    Args:
        spec: Validated OpenAPI document. A missing or empty path map returns an empty list.
    """
    paths = spec.get("paths", {})
    path_items = (item for name, item in paths.items() if name.startswith("/") and isinstance(item, dict))
    return [operation for item in path_items for operation in openapi_path_operations(item)]


def openapi_path_operations(path_item: dict[str, JSONValue]) -> Iterator[dict[str, JSONValue]]:
    """Yield operations for the HTTP methods declared on one path item.

    Args:
        path_item: Validated path item, which may contain only metadata or parameters.
    """
    # Path metadata and extensions cannot define an HTTP method.
    methods = {"get", "post", "put", "patch", "delete", "head", "options", "trace"}
    operations = (operation for method, operation in path_item.items() if method in methods and isinstance(operation, dict))
    yield from operations


def graphql_schema(value):
    """Validate complete SDL or introspection JSON and return normalized schema text."""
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
