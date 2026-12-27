"""Inventory declared writes without submitting forms or executing source."""

import ast
import hashlib
import json
import re
from collections.abc import Iterator
from itertools import islice
from urllib.parse import urljoin

from graphql import parse, print_ast
from playwright.sync_api import Page

from .discovery import FIELD, MAX_CAPTURE_BODY_BYTES, operation
from .exploration_policy import safe_address
from .operation_contracts import MAX_DOCUMENT_TOKENS
from .source_evidence import unresolved_urls

MAX_FORMS = 30
MAX_FIELDS = 100
MAX_MODULES = 30
MAX_MODULE_BYTES = MAX_CAPTURE_BODY_BYTES
MAX_SOURCE_BYTES = 8 * MAX_CAPTURE_BODY_BYTES
MAX_DOCUMENTS_PER_MODULE = 100
MAX_VALIDATION_ATTRIBUTE_CHARACTERS = 200
# Only literal source strings are decoded. Interpolated templates and executable
# expressions are not evaluated or guessed.
LITERAL = r'("(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`)'
GRAPHQL_LITERAL = re.compile(r"(?:\bbody\s*:\s*|\b(?:gql|graphql)\s*)" + LITERAL, re.S)


def inspect_forms(
    page: Page,
    *,
    max_forms: int = MAX_FORMS,
    max_fields: int = MAX_FIELDS,
    field_pattern: re.Pattern[str] = FIELD,
    max_attribute_characters: int = MAX_VALIDATION_ATTRIBUTE_CHARACTERS,
) -> tuple[list[dict[str, object]], bool]:
    """Return form declarations and whether the page exceeds the form limit.

    Each declaration includes field constraints, field truncation and effective
    submitter settings. Pages without forms return an empty list and False.
    Inspection never reads values or submits a form.

    Args:
        page: Browser page to inspect.
        max_forms: Maximum number of forms to inspect on this page.
        max_fields: Maximum number of controls to inspect per form.
        field_pattern: Pattern for field names safe to include in the report.
        max_attribute_characters: Maximum characters retained per validation attribute.
    """
    forms = page.locator('form, [role="form"]')
    result = []
    truncated = forms.count() > max_forms
    for index in range(min(forms.count(), max_forms)):
        form = forms.nth(index)
        native_form = form.locator("xpath=self::form").count() > 0
        method = (form.get_attribute("method") or ("get" if native_form else "unknown")).upper()
        encoding = _form_encoding(form.get_attribute("enctype"))
        fields = form.locator("input, select, textarea, button")
        row = {
            "action": safe_address(urljoin(page.url, form.get_attribute("action") or page.url)),
            "method": method,
            "enctype": encoding,
            "source": "declared_form",
            "executed": False,
            "apiContractVerified": False,
            "fields": [],
            "submitters": [],
            "fieldsTruncated": fields.count() > max_fields,
        }
        field_count = 0
        for element in ("input", "select", "textarea", "button"):
            elements = form.locator(element)
            for field_index in range(min(elements.count(), max_fields - field_count)):
                field_count += 1
                field = elements.nth(field_index)
                name = field.get_attribute("name")
                if element == "button" or field.get_attribute("type") in {
                    "submit",
                    "image",
                }:
                    row["submitters"].append(
                        {
                            "type": field.get_attribute("type") or "submit",
                            "action": safe_address(
                                urljoin(
                                    page.url,
                                    field.get_attribute("formaction") or form.get_attribute("action") or page.url,
                                )
                            ),
                            "method": (field.get_attribute("formmethod") or method).upper(),
                            "enctype": _form_encoding(field.get_attribute("formenctype"), inherited=encoding),
                            "executed": False,
                        }
                    )
                if not name:
                    continue
                attributes = {
                    key: field.get_attribute(key)
                    for key in (
                        "type",
                        "accept",
                        "minlength",
                        "maxlength",
                        "min",
                        "max",
                        "step",
                    )
                }
                row["fields"].append(
                    {
                        "name": name if field_pattern.fullmatch(name) else "[field name omitted]",
                        "element": element,
                        **{key: value[:max_attribute_characters] for key, value in attributes.items() if value is not None},
                        "required": field.get_attribute("required") is not None,
                        "multiple": field.get_attribute("multiple") is not None,
                        "disabled": field.get_attribute("disabled") is not None,
                    }
                )
                # Never read input values, selected options or hidden tokens.
        result.append(row)
    return result, truncated


def _form_encoding(declared: str | None, *, inherited: str | None = None) -> str:
    """Return the canonical HTML encoding, defaulting invalid declarations to URL encoding.

    Args:
        declared: The enctype or formenctype attribute, or None when absent.
        inherited: Form encoding used only when a submitter omits its override.
    """
    if declared is None and inherited is not None:
        return inherited

    keyword = (declared or "").lower()
    if keyword in {"multipart/form-data", "text/plain"}:
        return keyword
    return "application/x-www-form-urlencoded"


def extract_documents(source: str, *, max_module_bytes: int = MAX_MODULE_BYTES) -> list[str]:
    """Return normalized literal GraphQL documents without executing JavaScript.

    Args:
        source: Script text containing possible operation declarations.
        max_module_bytes: Nonnegative UTF-8 byte limit, default 1 MiB. Larger scripts return an empty list.
    """
    # Enforce the public extractor budget before parsing literals.
    module_bytes = len(source.encode())
    if module_bytes > max_module_bytes:
        return []
    return _literal_documents(source)


def _literal_documents(
    source: str,
    *,
    literal_pattern: re.Pattern[str] = GRAPHQL_LITERAL,
    max_documents: int = MAX_DOCUMENTS_PER_MODULE,
    max_tokens: int = MAX_DOCUMENT_TOKENS,
) -> list[str]:
    """Return parsed documents from a size-checked script, skipping interpolation and malformed literals.

    Args:
        source: Script text already checked against the module size limit.
        literal_pattern: Pattern with a quoted literal in group one, default GRAPHQL_LITERAL.
        max_documents: Nonnegative candidate limit, default 100.
        max_tokens: Positive parser token limit per candidate, default 20,000.
    """
    # Count malformed candidates against the same budget as valid ones.
    result = []
    candidates = literal_pattern.finditer(source)
    bounded_candidates = islice(candidates, max_documents)
    for match in bounded_candidates:
        raw = match.group(1)
        try:
            if raw.startswith("`"):
                if "${" in raw:
                    continue
                value = raw[1:-1].replace("\\`", "`")
            elif raw.startswith('"'):
                value = json.loads(raw)
            else:
                value = ast.literal_eval(raw)
            document = parse(value, max_tokens=max_tokens)
            result.append(print_ast(document))
        except Exception:
            continue
    return result


class FrontendContracts:
    def __init__(self, connection, discovery, allowed_origin):
        """Initialize bounded same-origin script tracking and GraphQL declaration collection."""
        self.connection = connection
        self.discovery = discovery
        self.allowed_origin = allowed_origin
        self.pending = {}
        self.ready = []
        self.modules = []
        self.bytes_read = 0
        self.omitted = 0

    def event(self, method, params):
        """Queue completed same-origin script responses without reading bodies in the callback."""
        from .browser import origin

        identifier = params.get("requestId")
        if method == "Network.responseReceived":
            response = params.get("response", {})
            try:
                if params.get("type") != "Script" or origin(response["url"]) != self.allowed_origin:
                    return
                if len(self.modules) + len(self.pending) + len(self.ready) >= MAX_MODULES:
                    self.omitted += 1
                    return
                self.pending[identifier] = response["url"]
            except Exception:
                return
        elif method == "Network.loadingFinished" and identifier in self.pending:
            self.ready.append((identifier, self.pending.pop(identifier)))
        elif method == "Network.loadingFailed":
            if self.pending.pop(identifier, None) is not None:
                self.omitted += 1

    def drain(self, *, max_module_bytes: int = MAX_MODULE_BYTES, max_source_bytes: int = MAX_SOURCE_BYTES) -> None:
        """Read bounded completed scripts and export literal named GraphQL declarations.

        Record masked fetch hints separately from observed traffic. Count an omission
        for each unreadable, encoded or oversized module without retrying it.

        Args:
            max_module_bytes: Nonnegative byte limit per script, default 1 MiB.
            max_source_bytes: Nonnegative cumulative byte limit across drains, default 8 MiB.
        """
        # Read outside network callbacks because synchronous commands can stall requests.
        completed, self.ready = self.ready, []
        for identifier, url in completed:
            try:
                source = self._read_script(identifier, max_module_bytes, max_source_bytes)
                self._record_script(source, url)
            except Exception:
                self.omitted += 1

    def _read_script(self, identifier: str, max_module_bytes: int, max_source_bytes: int) -> str:
        """Read one browser response and charge its UTF-8 size to the cumulative budget.

        Propagate browser errors and raise ValueError for encoded, nontext or oversized bodies.

        Args:
            identifier: Browser request ID for a completed same-origin script.
            max_module_bytes: Nonnegative size limit for this response in bytes.
            max_source_bytes: Nonnegative total byte limit for accepted responses.
        """
        # Encoded bodies cannot be inspected as JavaScript text.
        body = self.connection.call("Network.getResponseBody", {"requestId": identifier})
        source = body.get("body", "")
        unreadable = body.get("base64Encoded") or not isinstance(source, str)
        if unreadable:
            raise ValueError("Expected a text script")

        # Charge only accepted modules and use the same budget for both extractors.
        module_bytes = len(source.encode())
        total_bytes = self.bytes_read + module_bytes
        exceeds_budget = module_bytes > max_module_bytes or total_bytes > max_source_bytes
        if exceeds_budget:
            raise ValueError("Script exceeds the capture budget")
        self.bytes_read = total_bytes
        return source

    def _record_script(self, source: str, url: str) -> None:
        """Save masked fetch hints and unexecuted GraphQL declarations for one module.

        Args:
            source: Text accepted by the script budget.
            url: Original script URL, sanitized before export.
        """
        # Hints need a source location without query values.
        script_url = safe_address(url)
        location, _, _ = script_url.partition("?")
        references = unresolved_urls(source, location)
        self.discovery.unresolved_urls.update(references)

        # Keep declarations separate from operations seen on the network.
        declarations = self._declared_operations(source, url)
        operations = list(declarations)
        self.modules.append({"url": script_url, "operations": operations})

    def _declared_operations(self, source: str, url: str) -> Iterator[dict[str, object]]:
        """Yield named GraphQL declarations and record each exportable document's source URL.

        Skip anonymous definitions and unsupported operations without sending requests.

        Args:
            source: Script already checked against both byte limits.
            url: Original script URL retained for later source sanitization.
        """
        # Parse only static literals. The caller has already enforced the module limit.
        documents = _literal_documents(source)
        for text in documents:
            definitions = parse(text).definitions
            operations = (definition for definition in definitions if definition.kind == "operation_definition")
            names = (definition.name.value for definition in operations if definition.name is not None)
            for name in names:
                declaration = operation({"query": text, "operationName": name})
                if not declaration:
                    continue

                # A recognized operation can still lack an exportable document.
                document = declaration["document"]
                if document:
                    document_bytes = document.encode()
                    digest = hashlib.sha256(document_bytes).hexdigest()
                    self.discovery.documents[digest] = document
                    locations = self.discovery.document_declarations.setdefault(digest, set())
                    locations.add(url)

                yield {
                    "name": declaration["name"],
                    "kind": declaration["kind"],
                    "variables": declaration["variables"],
                    "source": "frontend_declaration",
                    "executed": False,
                    "endpointVerified": False,
                    "documentExported": document is not None,
                }
