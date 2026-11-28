"""Inventory declared writes without submitting forms or executing source."""

import ast
import hashlib
import json
import re
from urllib.parse import urljoin

from graphql import parse, print_ast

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


def inspect_forms(page):
    """Inventory bounded form declarations and validation attributes without reading values.

    Return declarations plus a form-limit flag; no form or submitter is executed, and
    field truncation is reported separately for each form.
    """
    forms = page.locator('form, [role="form"]')
    result = []
    truncated = forms.count() > MAX_FORMS
    for index in range(min(forms.count(), MAX_FORMS)):
        form = forms.nth(index)
        native_form = form.locator("xpath=self::form").count() > 0
        method = (
            form.get_attribute("method") or ("get" if native_form else "unknown")
        ).upper()
        fields = form.locator("input, select, textarea, button")
        row = {
            "action": safe_address(
                urljoin(page.url, form.get_attribute("action") or page.url)
            ),
            "method": method,
            "enctype": form.get_attribute("enctype")
            or "application/x-www-form-urlencoded",
            "source": "declared_form",
            "executed": False,
            "apiContractVerified": False,
            "fields": [],
            "submitters": [],
            "fieldsTruncated": fields.count() > MAX_FIELDS,
        }
        field_count = 0
        for element in ("input", "select", "textarea", "button"):
            elements = form.locator(element)
            for field_index in range(min(elements.count(), MAX_FIELDS - field_count)):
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
                                    field.get_attribute("formaction")
                                    or form.get_attribute("action")
                                    or page.url,
                                )
                            ),
                            "method": (
                                field.get_attribute("formmethod") or method
                            ).upper(),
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
                        "name": name
                        if FIELD.fullmatch(name)
                        else "[field name omitted]",
                        "element": element,
                        **{
                            key: value[:MAX_VALIDATION_ATTRIBUTE_CHARACTERS]
                            for key, value in attributes.items()
                            if value is not None
                        },
                        "required": field.get_attribute("required") is not None,
                        "multiple": field.get_attribute("multiple") is not None,
                        "disabled": field.get_attribute("disabled") is not None,
                    }
                )
                # Never read input values, selected options or hidden tokens.
        result.append(row)
    return result, truncated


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
                if (
                    params.get("type") != "Script"
                    or origin(response["url"]) != self.allowed_origin
                ):
                    return
                if (
                    len(self.modules) + len(self.pending) + len(self.ready)
                    >= MAX_MODULES
                ):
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
                body = self.connection.call(
                    "Network.getResponseBody", {"requestId": identifier}
                )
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
                        if (
                            definition.kind != "operation_definition"
                            or definition.name is None
                        ):
                            continue
                        item = operation(
                            {"query": text, "operationName": definition.name.value}
                        )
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
                                self.discovery.documents[
                                    hashlib.sha256(
                                        item["document"].encode()
                                    ).hexdigest()
                                ] = item["document"]
                                digest = hashlib.sha256(item["document"].encode()).hexdigest()
                                self.discovery.document_declarations.setdefault(digest, set()).add(url)
                self.modules.append({"url": safe_address(url), "operations": names})
            except Exception:
                self.omitted += 1
