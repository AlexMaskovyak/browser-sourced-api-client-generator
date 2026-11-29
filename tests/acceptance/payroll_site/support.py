"""Inspect actual browser traffic and independent backend state."""

import json
import re
from urllib.parse import parse_qs, urlsplit

from graphql import get_operation_ast, parse

CALLER_EXPENSE = {
    "merchant": "Independent acceptance stationery",
    "amount": "47.35",
    "currency": "USD",
    "description": "Caller supplied notebooks for payroll verification",
}

SUBMIT_DOCUMENT = """
mutation SubmitExpense($expense: ExpenseInput!, $confirmation_token: String) {
  submitExpense(expense: $expense, confirmation_token: $confirmation_token) {
    id status merchant amount currency description receipt_reference
  }
}
"""


def complete_sign_in(page, site):
    """Authenticate a separate real Chromium session through password and MFA."""
    page.goto(site.url)
    page.get_by_label("Username", exact=True).fill(site.secrets["username"])
    page.get_by_label("Password", exact=True).fill(site.secrets["password"])
    page.get_by_role("button", name="Sign in", exact=True).click()
    page.get_by_label("Verification code", exact=True).fill(site.secrets["code"])
    page.get_by_role("button", name="Verify", exact=True).click()
    page.wait_for_url(site.url)


def watch_requests(page):
    """Keep wire requests separate from the backend's self-reported operation log."""
    requests = []

    def record(request):
        """Copy request information while the real browser still owns the request."""
        target = urlsplit(request.url)
        if target.path.startswith("/api/") or target.path == "/graphql":
            requests.append(
                {
                    "method": request.method,
                    "url": request.url,
                    "path": target.path,
                    "body": request.post_data,
                }
            )

    page.on("request", record)
    return requests


def wire_operations(requests, protocol, operation):
    """Select an operation by its actual HTTP path or parsed GraphQL document."""
    if protocol == "graphql":
        matching = []
        for request in requests:
            if request["path"] != "/graphql":
                continue
            assert request["method"] == "POST"
            payload = json.loads(request["body"])
            document = parse(payload["query"])
            selected = get_operation_ast(document, payload.get("operationName"))
            assert selected is not None
            if selected.name and selected.name.value == operation:
                expected_kind = "mutation" if operation in {"SubmitExpense", "AuthorizeExpense"} else "query"
                assert selected.operation.value == expected_kind
                matching.append((request, payload.get("variables", {})))
        return matching

    matching = []
    for request in requests:
        path, method = request["path"], request["method"]
        if operation == "Expenses" and method == "GET" and path == "/api/expenses":
            matching.append(
                (
                    request,
                    {key: values[0] for key, values in parse_qs(urlsplit(request["url"]).query).items()},
                )
            )
        elif operation == "Expense" and method == "GET" and path.startswith("/api/expenses/"):
            matching.append((request, {"id": path.rsplit("/", 1)[1]}))
        elif operation == "Paystubs" and method == "GET" and path == "/api/paystubs":
            matching.append((request, {}))
        elif operation == "AuthorizeExpense" and method == "POST" and path == "/api/expense-authorizations":
            matching.append((request, json.loads(request["body"])))
        elif operation == "SubmitExpense" and method == "POST" and path == "/api/expenses":
            matching.append((request, json.loads(request["body"])))
    return matching


def is_api_response(response):
    """Recognize list/detail JSON without treating normal page loads as API evidence."""
    path = urlsplit(response.url).path
    return path == "/graphql" or path.startswith("/api/")


def response_value(response, protocol, field):
    """Return successful JSON data from the actual operation's response."""
    assert response.status == 200
    payload = response.json()
    if protocol == "graphql":
        assert "errors" not in payload, payload
        return payload["data"][field]
    return payload


def fill_expense(page):
    """Enter values chosen by the caller, independently of fixture seed records."""
    page.get_by_role("link", name="New expense", exact=True).click()
    for label, field in (
        ("Merchant", "merchant"),
        ("Amount", "amount"),
        ("Currency", "currency"),
        ("Description", "description"),
    ):
        page.get_by_label(label, exact=True).fill(CALLER_EXPENSE[field])
    page.get_by_role("button", name="Review expense", exact=True).click()
    page.get_by_role("dialog", name="Confirm expense submission", exact=True).wait_for()


def submit_without_confirmation(context, site, protocol):
    """Attempt the real write endpoint with caller data and no confirmation authorization."""
    return submit_expense(context, site, protocol, CALLER_EXPENSE)


def submit_expense(context, site, protocol, expense, confirmation_token=None):
    """Send caller data to the real write operation, optionally presenting a captured grant."""
    origin = site.url.rsplit("/", 1)[0]
    arguments = {"expense": expense}
    if confirmation_token is not None:
        arguments["confirmation_token"] = confirmation_token
    if protocol == "rest":
        return context.request.post(origin + "/api/expenses", data=arguments)
    return context.request.post(
        origin + "/graphql",
        data={
            "query": SUBMIT_DOCUMENT,
            "operationName": "SubmitExpense",
            "variables": arguments,
        },
    )


def authorize_expense(context, site, protocol):
    """Obtain a fresh grant for one exact caller expense in the current browser session."""
    response = request_expense_authorization(context, site, protocol, confirmed=True)
    assert response.status == 200
    payload = response.json()
    if protocol == "rest":
        return payload["confirmation_token"]
    assert "errors" not in payload
    return payload["data"]["authorizeExpense"]["confirmation_token"]


def request_expense_authorization(context, site, protocol, *, confirmed):
    """Send the caller's explicit confirmation decision to the actual authorization operation."""
    origin = site.url.rsplit("/", 1)[0]
    if protocol == "rest":
        return context.request.post(origin + "/api/expense-authorizations", data={"expense": CALLER_EXPENSE, "confirmed": confirmed})
    return context.request.post(
        origin + "/graphql",
        data={
            "operationName": "AuthorizeExpense",
            "query": "mutation AuthorizeExpense($expense: ExpenseInput!, $confirmed: Boolean!) { authorizeExpense(expense: $expense, confirmed: $confirmed) { confirmation_token } }",
            "variables": {"expense": CALLER_EXPENSE, "confirmed": confirmed},
        },
    )


def assert_denied(response, protocol):
    """Require an actual authorization error, allowing ordinary GraphQL error envelopes."""
    if protocol == "rest" or response.status != 200:
        assert response.status in {401, 403}, response.text()
        return
    payload = response.json()
    assert payload.get("errors"), payload
    assert not (payload.get("data") or {}).get("submitExpense"), payload
    codes = {error.get("extensions", {}).get("code") for error in payload["errors"]}
    assert codes & {"UNAUTHENTICATED", "FORBIDDEN"}, payload


def assert_valid_pdf(pdf):
    """Check a complete PDF file, including its cross-reference offsets and page objects."""
    assert pdf.startswith(b"%PDF-")
    assert pdf.rstrip().endswith(b"%%EOF")
    assert all(name in pdf for name in (b"/Catalog", b"/Pages", b"/Page", b"/Contents"))
    pointer = re.search(rb"startxref\s+(\d+)\s+%%EOF\s*$", pdf)
    assert pointer, "PDF requires a final cross-reference offset"
    offset = int(pointer.group(1))
    assert pdf[offset:].startswith(b"xref"), "startxref must address the real cross-reference table"
    entries = re.findall(rb"(?m)^(\d{10}) \d{5} n\s*$", pdf[offset:])
    assert entries
    for entry in entries:
        object_offset = int(entry)
        assert re.match(rb"\d+ \d+ obj\b", pdf[object_offset:]), "PDF object offset must address an actual object"
