"""Recognize credential and account field names in package and export checks."""

import re


def private_field(name: str) -> bool:
    """Return whether a field can carry credentials or identify a private account.

    Args:
        name: Wire name or schema name, including mixed case, hyphens and underscores.
            Empty names return False. A match restricts values, not the declaration.
    """
    # Match suffixes so prefixed credentials such as session_token and X-API-Key count.
    credential = r"password|secret|token|cookie|session(?:[-_]?id)?|(?:api|access|private)[-_]?key|authorization"
    account = r"email|(?:account|customer|employee|tenant|user)(?:[-_]?(?:id|name|number))?"
    private_suffix = rf"(?:{credential}|{account})$"
    return re.search(private_suffix, name, re.IGNORECASE) is not None
