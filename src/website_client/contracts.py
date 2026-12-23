"""Inventory declared writes without submitting forms or executing source."""

import ast
import hashlib
import json
import re
from urllib.parse import urljoin

from graphql import parse, print_ast
from playwright.sync_api import Page

from .discovery import FIELD, MAX_CAPTURE_BODY_BYTES, operation
from .exploration_policy import safe_address
from .operation_contracts import MAX_DOCUMENT_TOKENS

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


def extract_documents(source):
    """Parse bounded literal GraphQL strings from source without executing JavaScript.

    Skip interpolated templates and invalid documents; return normalized documents
    from the supported gql/graphql and body literal patterns only.
    """
    if len(source.encode()) > MAX_MODULE_BYTES:
        return []
    result = []
    for match in list(GRAPHQL_LITERAL.finditer(source))[:MAX_DOCUMENTS_PER_MODULE]:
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
            document = parse(value, max_tokens=MAX_DOCUMENT_TOKENS)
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

    def drain(self):
        """Read bounded completed scripts and export literal named GraphQL declarations.

        Track declaration locations separately from observed executions; oversized, encoded
        or unreadable modules increment omissions rather than becoming verified contracts.
        Read bodies here because body commands inside network callbacks can stall requests.
        """
        completed, self.ready = self.ready, []
        for identifier, url in completed:
            try:
                body = self.connection.call("Network.getResponseBody", {"requestId": identifier})
                source = body.get("body", "")
                if (
                    body.get("base64Encoded")
                    or not isinstance(source, str)
                    or len(source.encode()) > MAX_MODULE_BYTES
                    or self.bytes_read + len(source.encode()) > MAX_SOURCE_BYTES
                ):
                    raise ValueError()
                self.bytes_read += len(source.encode())
                documents = extract_documents(source)
                names = []
                for text in documents:
                    for definition in parse(text).definitions:
                        if definition.kind != "operation_definition" or definition.name is None:
                            continue
                        item = operation({"query": text, "operationName": definition.name.value})
                        if item:
                            names.append(
                                {
                                    "name": item["name"],
                                    "kind": item["kind"],
                                    "variables": item["variables"],
                                    "source": "frontend_declaration",
                                    "executed": False,
                                    "endpointVerified": False,
                                    "documentExported": item["document"] is not None,
                                }
                            )
                            if item["document"]:
                                self.discovery.documents[hashlib.sha256(item["document"].encode()).hexdigest()] = item["document"]
                                digest = hashlib.sha256(item["document"].encode()).hexdigest()
                                self.discovery.document_declarations.setdefault(digest, set()).add(url)
                self.modules.append({"url": safe_address(url), "operations": names})
            except Exception:
                self.omitted += 1
