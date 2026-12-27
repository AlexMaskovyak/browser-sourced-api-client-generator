"""Identify observed exchanges without retaining request values or source code."""

import json
import re
from collections.abc import Iterator, Mapping
from datetime import datetime, timezone
from itertools import chain, islice
from typing import Any, NamedTuple, TypeAlias

from .discovery_manifest import sha256

MAX_SCRIPT_REFERENCES = 100
MAX_ARGUMENT_CHARACTERS = 8192
MAX_PATH_SEGMENTS = 32
MICROSECOND_DIGITS = 6
SECOND_FRACTION = re.compile(r"^.+?[Tt ]\d{2}:?\d{2}:?\d{2}[.,](\d+)")
Schema: TypeAlias = dict[str, Any]


class RouteKey(NamedTuple):
    """Identify an operation within one origin, using an empty operation name for REST."""

    origin: str
    path: str
    method: str
    operation_name: str


class SampleStructure(NamedTuple):
    """Keep the value-free fields in the order used for saved exchange identities."""

    query_names: list[str]
    request_shape: Schema
    status: int
    media_type: str
    response_shape: Schema


class ScriptReference(NamedTuple):
    """Locate a masked fetch argument by character offset in a sanitized script URL."""

    source: str
    offset: int
    pattern: str


def exchange_id(endpoint: RouteKey, fingerprint: str) -> str:
    """Return the saved ID on reimport or hash the sample with its resolved route.

    Args:
        endpoint: Origin, route template, method and GraphQL operation name in that order.
        fingerprint: Sample digest or a saved exchange ID prefixed with `saved:`.
    """
    # Replaying a sanitized HAR cannot recover the original timing and request ID.
    if fingerprint.startswith("saved:"):
        return fingerprint.removeprefix("saved:")
    route_and_sample = json.dumps((endpoint, fingerprint))
    return sha256(route_and_sample)


def sample_fingerprint(entry: Mapping[str, object], structure: SampleStructure, started_at: str | None) -> str:
    """Return a digest independent of the route, or a prefixed ID from a sanitized HAR.

    Without timing or a request ID, identical sanitized structures count once.

    Args:
        entry: HAR entry supplying optional timing, request ID and reimport metadata.
        structure: Sorted query names, request shape, status, response media type and
            response shape, all without sample values.
        started_at: Normalized capture time, or None when missing or invalid.
    """
    # Trust an existing identity only in the sanitized HAR format.
    saved_id = entry.get("_exchangeId")
    is_sanitized = entry.get("_sanitized") is True
    has_digest = isinstance(saved_id, str) and re.fullmatch("[0-9a-f]{64}", saved_id) is not None
    if is_sanitized and has_digest:
        return "saved:" + saved_id

    # Use the browser ID to distinguish simultaneous reads when available.
    default_request_id = entry.get("requestId")
    request_id = entry.get("_requestId", default_request_id)
    if type(request_id) not in (str, int):
        request_id = None

    serialized_sample = json.dumps((started_at, request_id, structure), sort_keys=True)
    return sha256(serialized_sample)


def capture_time(timestamp: object, *, fraction_pattern: re.Pattern[str] = SECOND_FRACTION, microsecond_digits: int = MICROSECOND_DIGITS) -> str | None:
    """Return an ISO timestamp with offsets normalized to UTC, or None for missing or invalid input.

    Args:
        timestamp: HAR start time before sanitization.
        fraction_pattern: Capture fractional seconds in group one, default SECOND_FRACTION.
        microsecond_digits: Fraction digits already retained by datetime, default six.

    Raises:
        OverflowError: The UTC conversion crosses the supported date range.
    """
    # Missing or malformed times cannot contribute to the identity.
    if not isinstance(timestamp, str):
        return None
    try:
        instant = datetime.fromisoformat(timestamp)
    except ValueError:
        return None
    # datetime truncates to six digits. Restore finer precision after offset conversion.
    if instant.tzinfo:
        instant = instant.astimezone(timezone.utc)
    normalized = instant.isoformat()
    fraction = fraction_pattern.match(timestamp)
    if not fraction:
        return normalized
    extra_digits = fraction.group(1)[microsecond_digits:].rstrip("0")
    if not extra_digits:
        return normalized

    # Preserve existing hashes for microsecond inputs, including whole seconds.
    seconds = instant.replace(tzinfo=None).isoformat(timespec="microseconds")
    offset = "+00:00" if instant.tzinfo else ""
    return seconds + extra_digits + offset


def unresolved_urls(source: str, location: str, *, limit: int = MAX_SCRIPT_REFERENCES) -> set[ScriptReference]:
    """Return script locations, argument offsets and masked patterns for unverified fetch calls.

    Args:
        source: Bounded JavaScript text to inspect without evaluating expressions.
        location: Sanitized script location without query values.
        limit: Nonnegative reference cap, default 100. Zero or no matches returns an empty set.
    """
    # Bound work even if a single script contains many calls.
    calls = re.finditer(r"\bfetch\s*\(\s*", source)
    bounded_calls = islice(calls, limit)
    offsets = (call.end() for call in bounded_calls)
    references = set()
    for offset in offsets:
        pattern = _masked_fetch_argument(source, offset)
        references.add(ScriptReference(location, offset, pattern))
    return references


def _masked_fetch_argument(source: str, offset: int, *, max_characters: int = MAX_ARGUMENT_CHARACTERS, max_segments: int = MAX_PATH_SEGMENTS) -> str:
    """Return a masked URL path or a placeholder for an expression or incomplete literal.

    Args:
        source: JavaScript containing the fetch call.
        offset: Character position of the first argument.
        max_characters: Positive character cap, default 8192.
        max_segments: Positive segment cap, default 32.
    """
    # Never evaluate expressions or follow escaped literals.
    argument = source[offset : offset + max_characters]
    literal = re.match(r"""(["'`])([^"'\n`\\]*)\1""", argument)
    if not literal:
        return "{expression}"

    # Strip private URL components before exposing the remaining structure.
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
    # Keep only fixed structural tokens and short API versions.
    structural = segment in {"", "api", "{origin}"}
    version = re.fullmatch(r"v[0-9]{1,2}", segment) is not None
    if structural or version:
        return segment
    return "{segment}"


def combine_shapes(previous: Schema | None, observed: Schema) -> Schema:
    """Return a stable union of observed types without declaring sample fields required.

    Args:
        previous: Shape accumulated for this request or response, or None for the first sample.
        observed: New bounded shape for the same operation and media type.
    """
    # Repeated observations do not introduce a union.
    unchanged = previous is None or previous == observed
    if unchanged:
        return observed

    # Canonical order keeps inferred definitions stable across input permutations.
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
    # Flatten earlier unions before deduplication.
    if "anyOf" in schema:
        yield from schema["anyOf"]
    else:
        yield schema
