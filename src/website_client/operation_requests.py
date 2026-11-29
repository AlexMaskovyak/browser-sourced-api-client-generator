"""Interpret captured request metadata without retaining query values or headers."""

import json
from dataclasses import dataclass, replace
from enum import StrEnum

from .browser import BrowserError, application_page_url, origin
from .discovery_manifest.model import observed_endpoint
from .discovery_manifest.records import Kind, Manifest
from .operation_runtime import DEFAULT_POST_FIELDS, DownloadContract, validate_post_fields


class RequestMethod(StrEnum):
    """HTTP verbs supported by captured GraphQL queries; mutations must use POST."""

    GET = "GET"
    POST = "POST"


@dataclass(frozen=True, slots=True)
class RequestStyle:
    """HTTP conventions observed for one named operation at an exact endpoint.

    Without capture evidence, use POST with operationName in the JSON body only.
    observed distinguishes that default from a convention seen on the wire.
    post_fields keeps only observed standard body names, including omissions."""

    method: RequestMethod = RequestMethod.POST
    operation_name_in_url: bool = False
    observed: bool = False
    download: dict | None = None
    post_fields: tuple[str, ...] = DEFAULT_POST_FIELDS
    browser_pages: tuple[str, ...] | None = None
    browser_start: str | None = None
    shell_url_supported: bool = False

    def __post_init__(self):
        """Keep raw JSON strings and truthy substitutes outside the typed contract."""
        if (
            type(self.method) is not RequestMethod
            or type(self.operation_name_in_url) is not bool
            or type(self.observed) is not bool
            or type(self.shell_url_supported) is not bool
        ):
            raise BrowserError("Invalid operation request style.")
        try:
            validate_post_fields(self.post_fields)
        except ValueError as error:
            raise BrowserError(str(error)) from None
        if self.download is not None:
            DownloadContract.from_dict(self.download)


def request_styles(manifest: Manifest, endpoint: str) -> dict[str, RequestStyle]:
    """Read sanitized discovery reports into operation-specific HTTP conventions.

    Match the exact endpoint, retain query parameter names only and prefer observed
    POST when both GET and POST exist. Ignore reports for other services. No header
    values, query values or authentication state become generation inputs here."""
    styles = {}
    download_observations = {}
    page_observations = {}
    sign_in_starts = {}
    exact_query_parameters = {}
    for document in manifest.artifacts:
        if document.kind is not Kind.REPORT or document.name != "discovery.json":
            continue
        try:
            report = json.loads(document.content)
        except Exception:
            raise BrowserError("Captured request report is not valid JSON.") from None
        # This is a JSON-format adapter. Business logic consumes RequestStyle.
        if not isinstance(report, dict) or not isinstance(report.get("endpoints", []), list):
            raise BrowserError("Captured request report has invalid endpoints.")
        for item in report.get("endpoints", []):
            if not isinstance(item, dict):
                raise BrowserError("Captured request metadata must be an object.")
            operation = item.get("graphql") or {}
            if not isinstance(operation, dict):
                raise BrowserError("Captured GraphQL metadata must be an object.")
            name = operation.get("name")
            if not isinstance(name, str) or item.get("method") not in {"GET", "POST"}:
                continue
            try:
                address = observed_endpoint(item["origin"] + item["path"])
            except (KeyError, TypeError, BrowserError):
                continue
            if address != endpoint:
                continue
            parameters = item.get("queryParameters", [])
            if not isinstance(parameters, list) or any(type(key) is not str for key in parameters):
                raise BrowserError("Captured query parameter names must be strings.")
            download = item.get("download") if operation.get("kind") == "query" else None
            download_observations.setdefault(name, []).append(download)
            pages = captured_browser_pages(report, item) if download is None and item["method"] == "POST" else None
            page_observations.setdefault(name, []).append(pages)
            exact_query_parameters.setdefault(name, []).append(not (set(parameters) - {"operationName"}))
            start = application_page_url(report.get("loginStart")) if pages else None
            if start and origin(start) == origin(pages[0]):
                sign_in_starts.setdefault(name, set()).add(start)
            fields = operation.get("postFields", list(DEFAULT_POST_FIELDS))
            if type(fields) is not list:
                raise BrowserError("Captured POST field names must be a list.")
            candidate = RequestStyle(
                RequestMethod(item["method"]),
                "operationName" in parameters,
                True,
                download,
                tuple(fields),
            )
            prior = styles.get(name)
            # A query can be observed using both verbs. Prefer POST so generated
            # variables are not placed in URLs when a working POST was captured.
            if prior is None or candidate.method is RequestMethod.POST:
                styles[name] = candidate
    for name, observations in download_observations.items():
        if any(value != observations[0] for value in observations):
            styles[name] = replace(styles[name], download=None)
    for name, observations in page_observations.items():
        pages = observations[0]
        if pages is not None and all(value == pages for value in observations):
            starts = sign_in_starts.get(name, set())
            styles[name] = replace(
                styles[name],
                browser_pages=pages,
                browser_start=next(iter(starts)) if len(starts) == 1 else None,
                shell_url_supported=all(exact_query_parameters[name]),
            )
    return styles


def captured_browser_pages(report, endpoint):
    """Accept a single safe, same-origin initiating page and confirmed landing in a browser report."""
    if report.get("source") != "browser":
        return None
    landing = application_page_url(report.get("loginLanding"))
    pages = endpoint.get("applicationPages")
    if landing is None or not isinstance(pages, list) or len(pages) != 1:
        return None
    view = application_page_url(pages[0])
    if view is None or origin(view) != origin(landing):
        return None
    redirect_document = endpoint.get("applicationRedirectDocument")
    if redirect_document is None:
        return landing, view
    redirect_document = application_page_url(redirect_document)
    if redirect_document is None or origin(redirect_document) != origin(landing):
        return None
    return landing, view, redirect_document


def sanitized_graphql_body(declaration):
    """Encode sanitized capture metadata as compact UTF-8 JSON with observed standard fields.

    The caller supplies a sanitized operation declaration. Captured variable values
    never enter this body; only an empty variables object can be published.
    """
    values = {"operationName": declaration["name"], "query": declaration["document"], "variables": {}}
    fields = tuple(declaration.get("postFields", DEFAULT_POST_FIELDS))
    validate_post_fields(fields)
    return json.dumps({field: values[field] for field in fields}, ensure_ascii=False, separators=(",", ":"))
