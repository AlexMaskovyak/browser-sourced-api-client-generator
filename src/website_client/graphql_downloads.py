"""Correlate private GraphQL URL values with successful PDF requests before redaction."""

import hashlib
import json
import re
from urllib.parse import quote, urljoin, urlsplit

from graphql import parse


def safe_download_url(endpoint, value):
    """Resolve a plain same-origin path without credentials, routing queries or fragments."""
    if type(value) is not str or not value or any(character in value for character in "\\\r\n\t"):
        return None
    try:
        parsed = urlsplit(urljoin(endpoint, value))
        source = urlsplit(endpoint)
        if (parsed.scheme, parsed.hostname, parsed.port) != (source.scheme, source.hostname, source.port):
            return None
    except ValueError:
        return None
    if parsed.username or parsed.password or parsed.query or parsed.fragment or not parsed.path.startswith("/"):
        return None
    if any(segment in {".", ".."} for segment in value.split("/")):
        return None
    return parsed.geturl()


class DownloadCapture:
    """Keep bounded hashes for correlation and publish only a selected-record path contract."""

    def __init__(self):
        """Start with no candidate queries or successful PDF destinations."""
        self.queries = []
        self.pdfs = set()

    def observe(self, declaration, payload, body, status, url, method, media_type, endpoint, response_headers=()):
        """Inspect raw values once and retain no URL, record value or PDF content."""
        if not 200 <= status < 300:
            return
        if (
            method == "GET"
            and media_type == "application/pdf"
            and status == 200
            and not any(header.get("name", "").lower() == "content-range" for header in response_headers)
        ):
            destination = safe_download_url(url, url)
            if destination:
                self.pdfs.add(hashlib.sha256(destination.encode()).digest())
        self._observe_query(declaration, payload, body, url, endpoint)

    def _observe_query(self, declaration, payload, body, url, endpoint):
        """Find selected-record scalar URL fields without retaining their private values."""
        if not declaration or declaration["kind"] != "query" or not declaration["document"] or not isinstance(body, dict) or body.get("errors"):
            return
        document = parse(declaration["document"])
        if len(document.definitions) != 1:
            return
        selected = document.definitions[0]
        roots = selected.selection_set.selections
        variables = payload.get("variables")
        if type(variables) is str:
            if len(variables.encode()) > 1024 * 1024:
                return
            try:
                variables = json.loads(variables)
            except (ValueError, RecursionError):
                return
        if len(roots) != 1 or roots[0].kind != "field" or not isinstance(variables, dict):
            return
        root = roots[0]
        if root.selection_set is None or len(root.selection_set.selections) != 1 or len(root.arguments) != 1 or root.arguments[0].value.kind != "variable":
            return
        variable = root.arguments[0].value.name.value
        if declaration["variables"] != {variable: "ID!"} or type(variables.get(variable)) is not str:
            return
        record = variables[variable]
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", record):
            return
        response_root = root.alias.value if root.alias else root.name.value
        data = body.get("data")
        result = data.get(response_root) if isinstance(data, dict) else None
        if not isinstance(result, dict):
            return
        field = root.selection_set.selections[0]
        if field.kind != "field" or field.selection_set is not None:
            return
        response_field = field.alias.value if field.alias else field.name.value
        destination = safe_download_url(url, result.get(response_field))
        if destination is None:
            return
        contract = selected_record_route(destination, record, variable, [response_root, response_field])
        if contract is not None:
            self.queries.append((hashlib.sha256(destination.encode()).digest(), endpoint, contract))

    def publish(self):
        """Publish only one unambiguous contract corroborated by an actual successful PDF GET."""
        for _, endpoint, _ in self.queries:
            endpoint.pop("download", None)
        candidates = {}
        for digest, endpoint, contract in self.queries:
            candidates.setdefault(id(endpoint), []).append((digest, endpoint, contract))
        for observations in candidates.values():
            endpoint = observations[0][1]
            contracts = [contract for _, _, contract in observations]
            corroborated = any(digest in self.pdfs for digest, _, _ in observations)
            if corroborated and all(contract == contracts[0] for contract in contracts):
                endpoint["download"] = contracts[0]


def selected_record_route(destination, record, variable, response_path):
    """Describe only a plain static route with exactly one selected-record segment."""
    segments = urlsplit(destination).path.split("/")
    if segments.count(quote(record, safe="")) != 1:
        return None
    index = segments.index(record)
    static_segments = segments[1:index] + segments[index + 1 :]
    if not static_segments or any(not re.fullmatch(r"[A-Za-z][A-Za-z_-]{0,31}", item) for item in static_segments):
        return None
    return {
        "responsePath": response_path,
        "variable": variable,
        "pathPrefix": "/".join(segments[:index]) + "/",
        "pathSuffix": "/" + "/".join(segments[index + 1 :]) if index + 1 < len(segments) else "",
    }
