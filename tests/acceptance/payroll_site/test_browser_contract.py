"""Prove local payroll website behavior using real Chromium and independent records."""

import json
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from .support import (
    CALLER_EXPENSE,
    assert_denied,
    assert_valid_pdf,
    authorize_expense,
    complete_sign_in,
    fill_expense,
    is_api_response,
    request_expense_authorization,
    response_value,
    submit_expense,
    submit_without_confirmation,
    watch_requests,
    wire_operations,
)


def test_password_and_mfa_are_both_required(payroll_site, browser_context):
    """A real Chromium user cannot read or create expenses before completing password and MFA."""
    site, protocol = payroll_site, payroll_site.protocol
    original = site.snapshot()
    page = browser_context.new_page()
    page.goto(site.url)

    assert_denied(submit_without_confirmation(browser_context, site, protocol), protocol)
    origin = site.url.rsplit("/", 1)[0]
    before_password = (
        browser_context.request.get(origin + "/api/expenses")
        if protocol == "rest"
        else browser_context.request.post(
            origin + "/graphql",
            data={
                "query": "query Expenses { expenses { items { id } next_cursor } }",
                "operationName": "Expenses",
            },
        )
    )
    assert before_password.status == 401

    page.get_by_label("Username", exact=True).fill(site.secrets["username"])
    page.get_by_label("Password", exact=True).fill(site.secrets["password"])
    page.get_by_role("button", name="Sign in", exact=True).click()
    expect(page.get_by_label("Verification code", exact=True)).to_be_visible()
    assert_denied(submit_without_confirmation(browser_context, site, protocol), protocol)

    page.get_by_label("Verification code", exact=True).fill("incorrect")
    page.get_by_role("button", name="Verify", exact=True).click()
    assert_denied(submit_without_confirmation(browser_context, site, protocol), protocol)

    page.get_by_label("Verification code", exact=True).fill(site.secrets["code"])
    page.get_by_role("button", name="Verify", exact=True).click()
    page.wait_for_url(site.url)
    expect(page.get_by_role("link", name="Submitted expenses", exact=True)).to_be_visible()

    observed = site.snapshot()
    assert observed["expenses"] == original["expenses"]
    assert observed["mutations"] == []
    submit_attempts = [request for request in observed["requests"] if request["operation"] == "SubmitExpense"]
    assert len(submit_attempts) == 3
    assert all(request["authenticated"] is False for request in submit_attempts)


def test_two_expense_pages_lead_to_real_detail_data(payroll_site, signed_in_page):
    """Both pages list backend expenses, and a listed ID opens fields omitted from list responses."""
    site, page, protocol = payroll_site, signed_in_page, payroll_site.protocol
    original = site.snapshot()
    expected_expenses = original["expenses"]
    assert len(expected_expenses) >= 2
    requests = watch_requests(page)

    with page.expect_response(is_api_response) as first_response:
        page.get_by_role("link", name="Submitted expenses", exact=True).click()
    first = response_value(first_response.value, protocol, "expenses")
    first_ids = [record["id"] for record in first["items"]]
    assert first_ids
    assert first["next_cursor"]
    expect(page.locator("[data-expense-id]")).to_have_count(len(first_ids))
    assert page.locator("[data-expense-id]").evaluate_all("rows => rows.map(row => row.dataset.expenseId)") == first_ids

    with page.expect_response(is_api_response) as second_response:
        page.get_by_role("button", name="Next page", exact=True).click()
    second = response_value(second_response.value, protocol, "expenses")
    second_ids = [record["id"] for record in second["items"]]
    assert second_ids
    assert second["next_cursor"] is None
    expect(page.locator("[data-expense-id]")).to_have_count(len(second_ids))
    assert page.locator("[data-expense-id]").evaluate_all("rows => rows.map(row => row.dataset.expenseId)") == second_ids
    assert first_ids + second_ids == [record["id"] for record in expected_expenses]
    assert len(set(first_ids + second_ids)) == len(expected_expenses)
    for summary in first["items"] + second["items"]:
        expected = next(record for record in expected_expenses if record["id"] == summary["id"])
        assert summary == {key: expected[key] for key in summary}
        assert summary["status"] == "submitted"
        assert "description" not in summary
        assert "receipt_reference" not in summary

    listed_id = second_ids[-1]
    expected_detail = next(record for record in expected_expenses if record["id"] == listed_id)
    with page.expect_response(is_api_response) as detail_response:
        page.get_by_role("link", name=f"View expense {listed_id}", exact=True).click()
    assert response_value(detail_response.value, protocol, "expense") == expected_detail
    expect(page.get_by_text(expected_detail["description"], exact=True)).to_be_visible()
    expect(page.get_by_text(expected_detail["receipt_reference"], exact=True)).to_be_visible()

    list_requests = wire_operations(requests, protocol, "Expenses")
    detail_requests = wire_operations(requests, protocol, "Expense")
    assert len(list_requests) == 2
    assert list_requests[1][1]["cursor"] == first["next_cursor"]
    assert len(detail_requests) == 1
    assert detail_requests[0][1]["id"] == listed_id
    observed = site.snapshot()
    assert observed["expenses"] == original["expenses"]
    assert observed["mutations"] == []
    assert not wire_operations(requests, protocol, "SubmitExpense")
    assert not wire_operations(requests, protocol, "AuthorizeExpense")
    if protocol == "rest":
        assert not any(request["path"] == "/graphql" for request in requests)
    else:
        assert all(request["path"] == "/graphql" for request in requests)


def test_paystub_rows_download_their_original_distinct_pdfs(payroll_site, signed_in_page):
    """Two actual paystub rows each download their own valid PDF bytes through Chromium."""
    site, page, protocol = payroll_site, signed_in_page, payroll_site.protocol
    original = site.snapshot()
    expected_paystubs = original["paystubs"]
    assert len(expected_paystubs) >= 2
    requests = watch_requests(page)

    with page.expect_response(is_api_response) as list_response:
        page.get_by_role("link", name="Paystubs", exact=True).click()
    returned_paystubs = response_value(list_response.value, protocol, "paystubs")["items"]
    assert returned_paystubs == expected_paystubs
    expect(page.locator("[data-paystub-id]")).to_have_count(len(expected_paystubs))
    row_ids = page.locator("[data-paystub-id]").evaluate_all("rows => rows.map(row => row.dataset.paystubId)")
    assert row_ids == [record["id"] for record in expected_paystubs]

    downloaded = []
    for row_id in row_ids[:2]:
        row = page.locator(f'[data-paystub-id="{row_id}"]')
        with page.expect_download() as download_event:
            row.get_by_role("link", name="Download PDF", exact=True).click()
        download = download_event.value
        assert download.failure() is None
        actual_bytes = download.path().read_bytes()
        assert actual_bytes == original["pdfs"][row_id]
        assert_valid_pdf(actual_bytes)
        downloaded.append(actual_bytes)
        actual_downloads = [request for request in requests if request["path"] == f"/api/paystubs/{row_id}/pdf"]
        assert len(actual_downloads) == 1
        assert actual_downloads[0]["method"] == "GET"

    assert downloaded[0] != downloaded[1]
    assert len(wire_operations(requests, protocol, "Paystubs")) == 1
    if protocol == "graphql":
        lookups = wire_operations(requests, protocol, "PaystubDownload")
        assert [variables["id"] for _, variables in lookups] == row_ids[:2]
    else:
        assert not any(request["path"] == "/graphql" for request in requests)
    observed = site.snapshot()
    pdf_reads = [request for request in observed["requests"] if request["path"].endswith("/pdf")]
    assert len(pdf_reads) == 2
    assert all(request["authenticated"] and request["status"] == 200 for request in pdf_reads)
    assert observed["expenses"] == original["expenses"]
    assert observed["mutations"] == []


def test_cancel_and_signed_in_unconfirmed_submission_do_not_create_expenses(payroll_site, signed_in_page, browser_context):
    """Canceling sends no write, declining confirmation issues no grant, and unconfirmed submission is denied."""
    site, page, protocol = payroll_site, signed_in_page, payroll_site.protocol
    original = site.snapshot()
    requests = watch_requests(page)

    fill_expense(page)
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(page.get_by_role("dialog", name="Confirm expense submission", exact=True)).not_to_be_visible()
    assert not wire_operations(requests, protocol, "AuthorizeExpense")
    assert not wire_operations(requests, protocol, "SubmitExpense")
    after_cancel = site.snapshot()
    assert after_cancel["expenses"] == original["expenses"]
    assert after_cancel["mutations"] == []

    declined_authorization = request_expense_authorization(browser_context, site, protocol, confirmed=False)
    assert_denied(declined_authorization, protocol)
    declined_payload = declined_authorization.json()
    assert declined_payload.get("confirmation_token") is None
    declined_grant = (declined_payload.get("data") or {}).get("authorizeExpense") or {}
    assert declined_grant.get("confirmation_token") is None
    after_decline = site.snapshot()
    assert after_decline["expenses"] == original["expenses"]
    assert after_decline["mutations"] == []

    rejected = submit_without_confirmation(browser_context, site, protocol)
    assert_denied(rejected, protocol)
    observed = site.snapshot()
    assert observed["expenses"] == original["expenses"]
    assert observed["mutations"] == []
    attempted_writes = [request for request in observed["requests"] if request["operation"] == "SubmitExpense"]
    assert len(attempted_writes) == 1
    assert attempted_writes[0]["authenticated"] is True


def test_one_explicit_confirmation_creates_one_caller_expense_and_replay_is_denied(payroll_site, signed_in_page, browser_context):
    """A final browser confirmation persists one caller expense, which reads back intact and cannot be replayed."""
    site, page, protocol = payroll_site, signed_in_page, payroll_site.protocol
    original = site.snapshot()
    requests = watch_requests(page)
    fill_expense(page)
    assert site.snapshot()["mutations"] == []
    assert not wire_operations(requests, protocol, "AuthorizeExpense")
    assert not wire_operations(requests, protocol, "SubmitExpense")

    page.get_by_role("button", name="Confirm submission", exact=True).click()
    expect(page.get_by_role("dialog", name="Confirm expense submission", exact=True)).not_to_be_visible()
    page.wait_for_load_state("networkidle")
    observed = site.snapshot()
    assert len(observed["expenses"]) == len(original["expenses"]) + 1
    assert len(observed["mutations"]) == 1
    created = observed["mutations"][0]
    assert {field: created[field] for field in CALLER_EXPENSE} == CALLER_EXPENSE
    assert created["status"] == "submitted"
    assert created["id"] not in {record["id"] for record in original["expenses"]}
    assert next(record for record in observed["expenses"] if record["id"] == created["id"]) == created

    authorizations = wire_operations(requests, protocol, "AuthorizeExpense")
    submissions = wire_operations(requests, protocol, "SubmitExpense")
    assert len(authorizations) == 1
    assert len(submissions) == 1
    assert authorizations[0][1]["expense"] == CALLER_EXPENSE
    assert authorizations[0][1]["confirmed"] is True
    submitted_request, submitted_arguments = submissions[0]
    assert submitted_arguments["expense"] == CALLER_EXPENSE
    assert submitted_arguments["confirmation_token"]

    origin = site.url.rsplit("/", 1)[0]
    if protocol == "rest":
        returned = browser_context.request.get(origin + "/api/expenses/" + created["id"])
        assert returned.status == 200
        assert returned.json() == created
    else:
        returned = browser_context.request.post(
            origin + "/graphql",
            data={
                "operationName": "Expense",
                "query": "query Expense($id: ID!) { expense(id: $id) { id status merchant amount currency description receipt_reference } }",
                "variables": {"id": created["id"]},
            },
        )
        assert returned.status == 200
        assert returned.json() == {"data": {"expense": created}}

    replayed = browser_context.request.post(submitted_request["url"], data=json.loads(submitted_request["body"]))
    assert_denied(replayed, protocol)
    after_replay = site.snapshot()
    assert after_replay["expenses"] == observed["expenses"]
    assert after_replay["mutations"] == [created]
    outgoing_write_attempts = [request for request in after_replay["requests"] if request["operation"] == "SubmitExpense"]
    assert len(outgoing_write_attempts) == 2
    assert all(request["authenticated"] is True for request in outgoing_write_attempts)


@pytest.mark.parametrize("payroll_site", ["graphql"], indirect=True)
def test_graphql_rejects_invalid_documents_instead_of_dispatching_operation_labels(payroll_site, signed_in_page, browser_context):
    """The GraphQL site validates documents, so a known operation name cannot disguise an invalid field."""
    original = payroll_site.snapshot()
    response = browser_context.request.post(
        payroll_site.url.rsplit("/", 1)[0] + "/graphql",
        data={
            "operationName": "Expenses",
            "query": "query Expenses { fieldThatDoesNotExist }",
        },
    )
    assert response.status in {200, 400}
    payload = response.json()
    assert payload.get("errors")
    assert "data" not in payload or payload["data"] is None
    assert payroll_site.snapshot()["expenses"] == original["expenses"]
    assert payroll_site.snapshot()["mutations"] == []


def test_confirmation_is_bound_to_expense_values_and_the_confirming_session(payroll_site, signed_in_page, browser_context):
    """A grant cannot authorize changed caller data or a second independently signed-in browser session."""
    site, protocol = payroll_site, payroll_site.protocol
    original = site.snapshot()
    token = authorize_expense(browser_context, site, protocol)

    separate_context = browser_context.browser.new_context()
    try:
        complete_sign_in(separate_context.new_page(), site)
        cross_session = submit_expense(separate_context, site, protocol, CALLER_EXPENSE, token)
        assert_denied(cross_session, protocol)
    finally:
        separate_context.close()

    fresh_token = authorize_expense(browser_context, site, protocol)
    changed_expense = {**CALLER_EXPENSE, "amount": "947.35"}
    mismatched_values = submit_expense(browser_context, site, protocol, changed_expense, fresh_token)
    assert_denied(mismatched_values, protocol)
    observed = site.snapshot()
    assert observed["expenses"] == original["expenses"]
    assert observed["mutations"] == []
    attempts = [request for request in observed["requests"] if request["operation"] == "SubmitExpense"]
    assert len(attempts) == 2
    assert all(request["authenticated"] for request in attempts)


def test_dashboard_scripts_expose_only_the_sites_own_api_protocol(payroll_site, signed_in_page, browser_context):
    """Dashboard scripts load one protocol adapter, and the other site's adapter is unavailable over HTTP."""
    site, page, protocol = payroll_site, signed_in_page, payroll_site.protocol
    own_adapter = f"/assets/payroll-{protocol}.js"
    other_protocol = "graphql" if protocol == "rest" else "rest"
    other_adapter = f"/assets/payroll-{other_protocol}.js"
    loaded_scripts = []

    def record_script(response):
        """Keep the actual script responses the dashboard loads during navigation."""
        if response.request.resource_type == "script":
            loaded_scripts.append(response)

    page.on("response", record_script)
    page.goto(site.url)
    page.wait_for_load_state("networkidle")
    loaded_paths = [urlsplit(response.url).path for response in loaded_scripts]
    assert own_adapter in loaded_paths
    assert other_adapter not in loaded_paths
    assert all(response.status == 200 for response in loaded_scripts)
    actual_sources = "\n".join(response.text() for response in loaded_scripts)
    if protocol == "rest":
        assert "/api/expenses" in actual_sources
        assert "/graphql" not in actual_sources
        assert "query Expenses" not in actual_sources
        assert "mutation SubmitExpense" not in actual_sources
    else:
        assert "/graphql" in actual_sources
        assert "/api/expenses" not in actual_sources
        assert "/api/expense-authorizations" not in actual_sources

    other_response = browser_context.request.get(site.url.rsplit("/", 1)[0] + other_adapter)
    assert other_response.status == 404
    assert site.snapshot()["mutations"] == []
