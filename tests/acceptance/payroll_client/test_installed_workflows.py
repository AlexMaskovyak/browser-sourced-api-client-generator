"""Prove employee workflows through wheels generated from the site's ordinary browser traffic."""

from dataclasses import replace
from uuid import uuid4

import pytest

from tests.acceptance.payroll_site.support import CALLER_EXPENSE

from .support import assert_requests, call, operation_for

pytestmark = pytest.mark.parametrize("interface", ["python", "cli"])


def test_expense_pages_return_current_ordered_records(installed_payroll, isolated_caller_headers, interface):
    """Each installed interface reads both current pages using the first response's own cursor."""
    application, site = installed_payroll, installed_payroll.site
    site.expenses[:] = [replace(record, merchant="Fresh merchant " + uuid4().hex) for record in site.expenses[:4]]
    site.cursors.clear()
    expected = [record.summary() for record in site.expenses]
    offset = len(site.snapshot()["requests"])

    first = call(application, interface, isolated_caller_headers, "Expenses")
    assert first["next_cursor"], "The first expense page must supply a continuation cursor"
    second = call(application, interface, isolated_caller_headers, "Expenses", {"cursor": first["next_cursor"]})

    assert first["items"] == expected[:2]
    assert second["items"] == expected[2:]
    assert second["next_cursor"] is None, "Two pages must exhaust the current expense list"
    requests = assert_requests(application, offset, ["Expenses", "Expenses"])
    assert requests[0]["arguments"].get("cursor") is None
    assert requests[1]["arguments"] == {"cursor": first["next_cursor"]}


def test_expense_detail_uses_an_uncaptured_selected_id(installed_payroll, isolated_caller_headers, interface):
    """An installed detail call returns current full fields for an ID absent from captured detail requests."""
    application, site = installed_payroll, installed_payroll.site
    selected = next(record for record in site.expenses if record.id not in application.captured_expense_ids)
    selected = replace(selected, description="Fresh detail " + uuid4().hex)
    site.expenses[:] = [selected if record.id == selected.id else record for record in site.expenses]
    expected = next(record for record in site.snapshot()["expenses"] if record["id"] == selected.id)
    offset = len(site.snapshot()["requests"])

    actual = call(application, interface, isolated_caller_headers, "Expense", {"id": selected.id})

    assert actual == expected
    requests = assert_requests(application, offset, ["Expense"])
    assert requests[0]["arguments"] == {"id": selected.id}


@pytest.mark.parametrize("installed_payroll", ["rest", "graphql"], indirect=True, scope="module")
def test_unconfirmed_expense_is_denied_without_a_persisted_change(installed_payroll, isolated_caller_headers, interface):
    """A real generated submission operation rejects an unconfirmed write and leaves backend records unchanged."""
    application, site = installed_payroll, installed_payroll.site
    operation_for(application, "SubmitExpense")
    before = site.snapshot()

    result = call(application, interface, isolated_caller_headers, "SubmitExpense", {"expense": CALLER_EXPENSE}, expect_success=False)

    assert result.returncode != 0, "An unconfirmed submission must fail"
    after = site.snapshot()
    assert after["expenses"] == before["expenses"]
    assert after["mutations"] == before["mutations"]
    attempts = after["requests"][len(before["requests"]) :]
    assert attempts == [], "The installed client transmitted an unconfirmed write instead of refusing it locally"
    assert "write requires" in result.stderr.lower(), "The installed interface must explain its missing write confirmation"


@pytest.mark.parametrize("installed_payroll", ["rest", "graphql"], indirect=True, scope="module")
def test_confirmed_expense_creates_exactly_one_record(installed_payroll, isolated_caller_headers, interface):
    """Explicit confirmation creates one caller expense through generated operations and reads it back intact."""
    application, site = installed_payroll, installed_payroll.site
    expense = {**CALLER_EXPENSE, "merchant": "Installed caller " + uuid4().hex}
    before = site.snapshot()

    grant = call(application, interface, isolated_caller_headers, "AuthorizeExpense", {"expense": expense, "confirmed": True}, confirmed=True)
    created = call(
        application,
        interface,
        isolated_caller_headers,
        "SubmitExpense",
        {"expense": expense, "confirmation_token": grant["confirmation_token"]},
        confirmed=True,
    )

    after = site.snapshot()
    assert len(after["expenses"]) == len(before["expenses"]) + 1
    assert len(after["mutations"]) == len(before["mutations"]) + 1
    assert after["mutations"][-1] == created
    assert {field: created[field] for field in expense} == expense
    assert created["id"] not in {record["id"] for record in before["expenses"]}
    requests = assert_requests(application, len(before["requests"]), ["AuthorizeExpense", "SubmitExpense"])
    assert requests[0]["arguments"] == {"expense": expense, "confirmed": True}
    assert requests[1]["arguments"] == {"expense": expense}
    assert call(application, interface, isolated_caller_headers, "Expense", {"id": created["id"]}) == created


def test_paystub_list_returns_current_backend_metadata(installed_payroll, isolated_caller_headers, interface):
    """The installed list operation returns paystub values changed independently after generation."""
    application, site = installed_payroll, installed_payroll.site
    site.paystubs[:] = [replace(record, net=str(2000 + int(uuid4().hex[:4], 16)) + ".17") for record in site.paystubs]
    expected = site.snapshot()["paystubs"]
    offset = len(site.snapshot()["requests"])

    actual = call(application, interface, isolated_caller_headers, "Paystubs")

    assert actual == {"items": expected}
    assert_requests(application, offset, ["Paystubs"])


@pytest.mark.parametrize("installed_payroll", ["rest", "graphql"], indirect=True, scope="module")
def test_selected_paystub_download_matches_current_original_bytes(installed_payroll, isolated_caller_headers, interface, tmp_path):
    """A selected uncaptured paystub downloads through generated operations with byte-identical current backend content."""
    from payroll_records import make_paystub_pdf

    application, site = installed_payroll, installed_payroll.site
    selected = site.paystubs[-1]
    assert selected.id not in application.captured_paystub_ids
    site.pdfs[selected.id] = make_paystub_pdf(replace(selected, net="9876.54"))
    expected_bytes = site.snapshot()["pdfs"][selected.id]
    assert expected_bytes != site.snapshot()["pdfs"][site.paystubs[0].id]
    offset = len(site.snapshot()["requests"])

    downloaded = call(application, interface, isolated_caller_headers, "PaystubDownload", {"id": selected.id}, output=tmp_path / "selected.pdf")

    assert downloaded == expected_bytes
    expected_operations = ["PaystubDownload"] * (2 if site.protocol == "graphql" else 1)
    requests = assert_requests(application, offset, expected_operations)
    assert all(item["arguments"] == {"id": selected.id} for item in requests)
    assert requests[-1]["method"] == "GET"
    assert requests[-1]["path"] == "/api/paystubs/" + selected.id + "/pdf"
    if site.protocol == "graphql":
        assert requests[0]["method"] == "POST"
        assert requests[0]["path"] == "/graphql"
