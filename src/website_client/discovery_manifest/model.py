"""Construct manifest entries and canonical content identities."""

from urllib.parse import urlsplit, urlunsplit

from .wire_format import FORMAT, MAX_ARTIFACT_BYTES, MAX_MANIFEST_BYTES, PRODUCER, SCHEMA_PATH, VERSION, ManifestJSON, encoded, endpoint_url, sha256

__all__ = [
    "FORMAT",
    "MAX_ARTIFACT_BYTES",
    "MAX_MANIFEST_BYTES",
    "PRODUCER",
    "SCHEMA_PATH",
    "VERSION",
    "digest",
    "encoded",
    "endpoint_url",
    "observed_endpoint",
    "sha256",
]


def digest(manifest: ManifestJSON) -> str:
    """Return the SHA-256 digest of a source manifest's canonical JSON.

    Args:
        manifest: A version 1 manifest dictionary, such as the result of Manifest.to_dict().
    """
    return sha256(encoded(manifest))


def observed_endpoint(url: str) -> str:
    """Return a canonical HTTPS endpoint pattern for an observed request.

    Args:
        url: Observed request URL.

    Returns:
        An HTTPS URL that retains nondefault ports and omits the query string
        and fragment. Likely identifiers become path parameters. For example,
        https://example.test:8443/orders/42?view=summary becomes
        https://example.test:8443/orders/{id_2}. A GraphQL URL such as
        https://example.test/graphql?operation=List keeps its /graphql path.

    Raises:
        BrowserError: The result cannot be represented as a valid HTTPS endpoint.
        ValueError: The address cannot be parsed or its path is used for authentication.
    """
    from ..discovery import route

    parsed = urlsplit(url)
    address_without_query_or_fragment = urlunsplit(parsed._replace(query="", fragment=""))
    base, path, _parameters = route(address_without_query_or_fragment)
    return endpoint_url(base + path)
