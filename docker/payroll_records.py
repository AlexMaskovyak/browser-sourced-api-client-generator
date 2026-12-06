"""Typed payroll records and valid synthetic paystub PDF files."""

import re
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from typing import Any


@dataclass(frozen=True)
class ExpenseInput:
    """Validated caller fields that a confirmation authorizes without alteration."""

    merchant: str
    amount: str
    currency: str
    description: str

    def __post_init__(self):
        """Reject missing text, invalid currency and amounts without exact positive cents."""
        for name in ("merchant", "amount", "currency", "description"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip() or len(value) > 500:
                raise ValueError(f"{name} must contain 1 to 500 characters")
        if not re.fullmatch(r"[A-Z]{3}", self.currency):
            raise ValueError("Currency must contain three uppercase letters")
        try:
            amount = Decimal(self.amount)
        except InvalidOperation as error:
            raise ValueError("Amount must contain positive decimal cents") from error
        if not re.fullmatch(r"[0-9]+\.[0-9]{2}", self.amount) or not amount.is_finite() or amount <= 0:
            raise ValueError("Amount must contain positive decimal cents")

    @classmethod
    def from_payload(cls, payload: Any) -> "ExpenseInput":
        """Accept exactly the public expense fields from a JSON object."""
        fields = {"merchant", "amount", "currency", "description"}
        if not isinstance(payload, dict) or set(payload) != fields:
            raise ValueError("Expense requires merchant, amount, currency and description")
        return cls(**payload)


@dataclass(frozen=True)
class Expense:
    """One submitted backend record with details absent from collection summaries."""

    id: str
    merchant: str
    amount: str
    currency: str
    description: str
    receipt_reference: str
    status: str = "submitted"

    def summary(self) -> dict:
        """Return the collection fields without the description or receipt reference."""
        return {key: value for key, value in asdict(self).items() if key not in {"description", "receipt_reference"}}


@dataclass(frozen=True)
class Paystub:
    """Synthetic pay-period metadata whose ID owns a separate PDF file."""

    id: str
    pay_date: str
    gross: str
    net: str
    currency: str = "USD"


@dataclass(frozen=True)
class ExpenseAuthorization:
    """A single-use grant restricted to one signed-in session and expense value."""

    session: str
    expense: ExpenseInput


def make_paystub_pdf(paystub: Paystub) -> bytes:
    """Build a complete one-page synthetic PDF with actual cross-reference byte offsets."""
    text = f"Synthetic payroll demonstration - {paystub.id} - {paystub.pay_date} - Net {paystub.currency} {paystub.net}"
    stream = f"BT /F1 12 Tf 40 740 Td ({text}) Tj ET\n".encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"endstream",
    ]
    pdf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for index, body in enumerate(objects, start=1):
        offsets.append(len(pdf))
        pdf.extend(f"{index} 0 obj\n".encode() + body + b"\nendobj\n")
    xref_offset = len(pdf)
    pdf.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        pdf.extend(f"{offset:010d} 00000 n \n".encode())
    pdf.extend(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode())
    return bytes(pdf)


class PayrollFailure(Exception):
    """Carry the public HTTP status and safe error message for a rejected request."""

    def __init__(self, message: str, status: int):
        """Save a safe response message and its corresponding HTTP status."""
        super().__init__(message)
        self.status = status
