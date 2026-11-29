"""Isolated synthetic payroll backends with real REST or GraphQL websites."""

import copy
import secrets
import threading
from dataclasses import asdict
from pathlib import Path
from typing import Any, Literal

from fixture_site import Site
from graphql import build_schema
from payroll_http import PayrollRequestHandler
from payroll_records import Expense, ExpenseAuthorization, ExpenseInput, PayrollFailure, Paystub, make_paystub_pdf

APP_DIRECTORY = Path(__file__).with_name("payroll_app")
PAGE_SIZE = 2


class PayrollSite(Site):
    """Own one protocol's backend records, sessions, grants and actual request history."""

    def __init__(self, root: Path, *, protocol: Literal["rest", "graphql"], bind_address: str = "127.0.0.1", port: int = 0, trust_browser_ca: bool = True):
        """Start an isolated HTTPS website with random credentials and fresh backend state."""
        if protocol not in {"rest", "graphql"}:
            raise ValueError("Protocol must be rest or graphql")
        self.protocol = protocol
        self.session_cookie_name = f"payroll_{protocol}_session"
        self.challenge_cookie_name = f"payroll_{protocol}_challenge"
        self.sessions: set[str] = set()
        self.challenges: set[str] = set()
        self.authorizations: dict[str, ExpenseAuthorization] = {}
        self.state_lock = threading.RLock()
        self.requests: list[dict] = []
        self.mutations: list[Expense] = []
        self.expenses = [
            Expense("expense-101", "Juniper Stationery", "24.50", "USD", "Pens and notebooks for the office", "SYNTHETIC-RECEIPT-101"),
            Expense("expense-102", "Cedar Transit", "18.00", "USD", "Local travel to the training workshop", "SYNTHETIC-RECEIPT-102"),
            Expense("expense-103", "Willow Books", "63.20", "USD", "Reference books for team learning", "SYNTHETIC-RECEIPT-103"),
            Expense("expense-104", "Maple Supplies", "42.75", "USD", "Cable organizers for the shared desk", "SYNTHETIC-RECEIPT-104"),
        ]
        self.paystubs = [Paystub("paystub-201", "2026-10-16", "3200.00", "2480.00"), Paystub("paystub-202", "2026-10-30", "3300.00", "2555.00")]
        self.pdfs = {record.id: make_paystub_pdf(record) for record in self.paystubs}
        self.cursors: dict[str, int] = {}
        self.payroll_schema = build_schema((APP_DIRECTORY / "schema.graphql").read_text())
        super().__init__(root, handler=PayrollRequestHandler, bind_address=bind_address, port=port, trust_browser_ca=trust_browser_ca)

    def snapshot(self) -> dict:
        """Return independent backend records and request evidence without session credentials."""
        with self.state_lock:
            return copy.deepcopy(
                {
                    "expenses": [asdict(expense) for expense in self.expenses],
                    "paystubs": [asdict(paystub) for paystub in self.paystubs],
                    "pdfs": self.pdfs,
                    "requests": self.requests,
                    "mutations": [asdict(expense) for expense in self.mutations],
                }
            )

    def execute(self, operation: str, arguments: dict, session: str | None) -> Any:
        """Read current state or enforce a session-bound confirmation before one creation."""
        with self.state_lock:
            if session not in self.sessions:
                raise PayrollFailure("Sign-in required", 401)
            if operation == "Expenses":
                cursor = arguments.get("cursor")
                if cursor is not None and cursor not in self.cursors:
                    raise PayrollFailure("Unknown expense cursor", 400)
                offset = self.cursors[cursor] if cursor else 0
                next_offset = offset + PAGE_SIZE
                next_cursor = None
                if next_offset < len(self.expenses):
                    next_cursor = secrets.token_urlsafe(24)
                    self.cursors[next_cursor] = next_offset
                return {"items": [expense.summary() for expense in self.expenses[offset:next_offset]], "next_cursor": next_cursor}
            if operation == "Expense":
                record = next((expense for expense in self.expenses if expense.id == arguments.get("id")), None)
                if record is None:
                    raise PayrollFailure("Expense not found", 404)
                return asdict(record)
            if operation == "Paystubs":
                return {"items": [asdict(paystub) for paystub in self.paystubs]}
            if operation == "PaystubDownload":
                record_id = arguments.get("id")
                if record_id not in self.pdfs:
                    raise PayrollFailure("Paystub not found", 404)
                return {"url": f"/api/paystubs/{record_id}/pdf"}
            if operation not in {"AuthorizeExpense", "SubmitExpense"}:
                raise PayrollFailure("Unknown operation", 404)
            try:
                expense = ExpenseInput.from_payload(arguments.get("expense"))
            except ValueError as error:
                raise PayrollFailure(str(error), 400) from error
            if operation == "AuthorizeExpense":
                if arguments.get("confirmed") is not True:
                    raise PayrollFailure("Explicit confirmation required", 403)
                token = secrets.token_urlsafe(32)
                self.authorizations[token] = ExpenseAuthorization(session, expense)
                return {"confirmation_token": token}
            token = arguments.get("confirmation_token")
            grant = self.authorizations.get(token) if isinstance(token, str) else None
            if grant is None or grant.session != session or grant.expense != expense:
                raise PayrollFailure("A matching unused confirmation is required", 403)
            del self.authorizations[token]
            record_id = "expense-" + secrets.token_hex(8)
            created = Expense(id=record_id, **asdict(expense), receipt_reference="SYNTHETIC-" + record_id)
            self.expenses.append(created)
            self.mutations.append(created)
            return asdict(created)
