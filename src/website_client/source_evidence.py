"""Identify observed exchanges without retaining request values or source code."""

import json
import re
from collections.abc import Iterator, Mapping
from datetime import datetime, timezone
from itertools import chain, islice
from typing import Any, TypeAlias

from .discovery_manifest import sha256

RouteKey: TypeAlias = tuple[str, str, str, str]
Schema: TypeAlias = dict[str, Any]


def exchange_id(endpoint: RouteKey, fingerprint: str) -> str:
    """Return the saved ID on reimport or hash the sample with its resolved route.

    Args:
        endpoint: Origin, route template, method and GraphQL operation name in that order.
        fingerprint: Sample digest or a saved exchange ID prefixed with `saved:`.
    """
    if fingerprint.startswith("saved:"):
        return fingerprint.removeprefix("saved:")
    route_and_sample = json.dumps((endpoint, fingerprint))
    return sha256(route_and_sample)


def sample_fingerprint(entry: Mapping[str, object], structure: tuple[list[str], Schema, int, str, Schema]) -> str:
    """Return a digest independent of the route, or a prefixed ID from a sanitized HAR.

    Without timing or a request ID, identical sanitized structures count once.

    Args:
        entry: HAR entry supplying optional timing, request ID and reimport metadata.
        structure: Sorted query names, request shape, status, response media type and
            response shape, all without sample values.
    """
    saved_id = entry.get("_exchangeId")
    if entry.get("_sanitized") is True and isinstance(saved_id, str) and re.fullmatch("[0-9a-f]{64}", saved_id):
        return "saved:" + saved_id

    started_at = _capture_time(entry.get("startedDateTime"))
    default_request_id = entry.get("requestId")
    request_id = entry.get("_requestId", default_request_id)
    if type(request_id) not in (str, int):
        request_id = None

    serialized_sample = json.dumps((started_at, request_id, structure), sort_keys=True)
    return sha256(serialized_sample)


def _capture_time(timestamp: object) -> str | None:
    """Return an ISO timestamp with offsets normalized to UTC, or None for missing or invalid input.

    Args:
        timestamp: HAR start time before sanitization.
    """
    if not isinstance(timestamp, str):
        return None
    try:
        instant = datetime.fromisoformat(timestamp)
    except ValueError:
        return None
    if instant.tzinfo:
        instant = instant.astimezone(timezone.utc)
    return instant.isoformat()


def unresolved_urls(source: str, location: str, *, limit: int = 100) -> set[tuple[str, int, str]]:
    """Return script locations, argument offsets and masked patterns for unverified fetch calls.

    Args:
        source: Bounded JavaScript text to inspect without evaluating expressions.
        location: Sanitized script location without query values.
        limit: Maximum number of references to keep from one script.
    """
    calls = re.finditer(r"\bfetch\s*\(\s*", source)
    bounded_calls = islice(calls, limit)
    offsets = (call.end() for call in bounded_calls)
    return {(location, offset, _masked_fetch_argument(source, offset)) for offset in offsets}


def _masked_fetch_argument(source: str, offset: int, *, max_characters: int = 8192, max_segments: int = 32) -> str:
    """Return a masked URL path or a placeholder for an expression or incomplete literal.

    Args:
        source: JavaScript containing the fetch call.
        offset: Character position of the first argument.
        max_characters: Maximum argument length to inspect.
        max_segments: Maximum number of path segments to show.
    """
    argument = source[offset : offset + max_characters]
    literal = re.match(r"""(["'`])([^"'\n`\\]*)\1""", argument)
    if not literal:
        return "{expression}"

    path, *_ = re.split(r"[?#]", literal[2], maxsplit=1)
    masked_origin = re.sub(r"^https?://[^/]*", "{origin}", path)
    segments = masked_origin.split("/", max_segments)
    visible_segments = islice(segments, max_segments)
    masked_segments = (_masked_segment(segment) for segment in visible_segments)
    return "/".join(masked_segments)


def _masked_segment(segment: str) -> str:
    """Keep only route structure and replace any other text with a placeholder.

    Args:
        segment: One part of a URL path after removing query values and the host.
    """
    if segment in {"", "api", "{origin}"} or re.fullmatch(r"v[0-9]{1,2}", segment):
        return segment
    return "{segment}"


def combine_shapes(previous: Schema | None, observed: Schema) -> Schema:
    """Return a stable union of observed types without declaring sample fields required.

    Args:
        previous: Shape accumulated for this request or response, or None for the first sample.
        observed: New bounded shape for the same operation and media type.
    """
    if previous is None or previous == observed:
        return observed

    previous_shapes = _variants(previous)
    observed_shapes = _variants(observed)
    variants = chain(previous_shapes, observed_shapes)
    by_structure = {json.dumps(variant, sort_keys=True): variant for variant in variants}
    ordered_keys = sorted(by_structure)
    return {"anyOf": [by_structure[key] for key in ordered_keys]}


def _variants(schema: Schema) -> Iterator[Schema]:
    """Yield each alternative once per occurrence, or the schema itself for a single shape.

    Args:
        schema: Inferred shape that may already combine multiple samples.
    """
    if "anyOf" in schema:
        yield from schema["anyOf"]
    else:
        yield schema
