"""Identify observed exchanges without retaining request values or source code."""

import json
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from .discovery_manifest import sha256


def exchange_id(endpoint: tuple[str, ...], fingerprint: str) -> str:
    """Bind a sample fingerprint to the resolved route, or preserve an imported exchange ID.

    Args:
        endpoint: Origin, route template, method and operation name.
        fingerprint: Canonical sample digest or a validated saved ID with a prefix.
    """
    if fingerprint.startswith("saved:"):
        return fingerprint.removeprefix("saved:")
    return sha256(json.dumps((endpoint, fingerprint)))


def sample_fingerprint(entry: Mapping[str, object], structure: tuple[object, ...]) -> str:
    """Return a stable digest for one timed request, falling back to its sanitized structure.

    Args:
        entry: Original HAR entry with optional capture time and request identifier.
        structure: Query names, body shapes, status and media type without sample values.
    """
    saved = entry.get("_exchangeId")
    if entry.get("_sanitized") is True and isinstance(saved, str) and re.fullmatch("[0-9a-f]{64}", saved):
        return "saved:" + saved
    started = entry.get("startedDateTime")
    try:
        instant = datetime.fromisoformat(started) if isinstance(started, str) else None
    except ValueError:
        instant = None
    if instant and instant.tzinfo:
        instant = instant.astimezone(timezone.utc)
    identifier = entry.get("_requestId", entry.get("requestId"))
    if type(identifier) not in (str, int):
        identifier = None
    identity = (instant.isoformat() if instant else None, identifier, structure)
    return sha256(json.dumps(identity, sort_keys=True))


def unresolved_urls(source: str, location: str, *, limit: int = 100) -> set[tuple[str, int, str]]:
    """Return script locations, character offsets and unverified fetch URL patterns.

    Args:
        source: Bounded JavaScript text to inspect without evaluating expressions.
        location: Sanitized script location without query values.
        limit: Maximum number of references to keep from one script.
    """
    result = set()
    for match in re.finditer(r"\bfetch\s*\(\s*", source):
        offset = match.end()
        literal = re.match(r"""(["'`])([^"'\n`\\]*)\1""", source[offset : offset + 8192])
        pattern = "{expression}"
        if literal:
            path = re.split(r"[?#]", literal[2], maxsplit=1)[0]
            path = re.sub(r"^https?://[^/]*", "{origin}", path)
            segments = path.split("/", 32)[:32]
            pattern = "/".join(segment if re.fullmatch(r"api|v[0-9]{1,2}|\{origin\}|", segment) else "{segment}" for segment in segments)
        result.add((location, offset, pattern))
        if len(result) >= limit:
            break
    return result


def combine_shapes(previous: dict[str, Any] | None, observed: dict[str, Any]) -> dict[str, Any]:
    """Return a stable union of observed types without declaring sample fields required.

    Args:
        previous: Shape accumulated for this request or response, or None for the first sample.
        observed: New bounded shape for the same operation and media type.
    """
    if previous is None or previous == observed:
        return observed
    alternatives = {}
    for schema in (previous, observed):
        for variant in schema.get("anyOf", [schema]):
            alternatives[json.dumps(variant, sort_keys=True)] = variant
    return {"anyOf": [alternatives[key] for key in sorted(alternatives)]}
