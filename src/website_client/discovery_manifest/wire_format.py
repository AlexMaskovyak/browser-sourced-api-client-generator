"""Version 1 manifest constants, canonical JSON, hashes and HTTPS endpoints."""

import hashlib
import json
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from ..browser import BrowserError, origin

FORMAT = "website-client-discovery"
VERSION = 1
MAX_BUNDLE_BYTES = 64 * 1024 * 1024
MAX_ARTIFACT_BYTES = 32 * 1024 * 1024
PRODUCER = {"name": "website-client", "version": "0.1.0"}
SCHEMA_PATH = Path(__file__).parent.parent / "schemas" / "discovery-bundle-v1.schema.json"


def encoded(value: object) -> str:
    """Return canonical JSON with stable key order and one trailing newline.

    Args:
        value: JSON-compatible data to serialize. Numeric values must be finite.
    """
    return json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False) + "\n"


def sha256(text: str) -> str:
    """Return the lowercase hexadecimal SHA-256 digest of UTF-8 text.

    Args:
        text: Exact document content or identity text to hash.
    """
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def endpoint_url(url: str) -> str:
    """Return an HTTPS endpoint with a lowercase host and '/' for an empty path.

    Args:
        url: API address. The default HTTPS port is omitted from the result.

    Raises:
        BrowserError: The URL is invalid or contains query values.
    """
    origin(url)
    parsed = urlsplit(url)
    if parsed.query:
        raise BrowserError("Service endpoints cannot include query values.")
    authority = parsed.hostname.lower()
    if ":" in authority:
        authority = "[" + authority + "]"
    if parsed.port and parsed.port != 443:
        authority += ":" + str(parsed.port)
    return urlunsplit(("https", authority, parsed.path or "/", "", ""))
