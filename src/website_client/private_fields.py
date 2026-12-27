"""Recognize credential and account field names in package and export checks."""

import re


def private_field(name: str) -> bool:
    """Return whether a field can carry credentials or identify a private account.

    Args:
        name: Wire name or schema name, including mixed case, hyphens and underscores.
            Empty names return False. A match restricts values, not the declaration.
    """
    # Account objects can also contain ordinary properties, such as status.
    account = r"email|(?:account|customer|employee|tenant|user)(?:[-_]?(?:id|name|number))?"
    account_suffix = rf"(?:{account})$"
    return credential_field(name) or re.search(account_suffix, name, re.IGNORECASE) is not None


def credential_field(name: str) -> bool:
    """Return whether a name identifies a credential, including a container for credential data.

    Args:
        name: Wire or schema name, with optional mixed case, hyphens and underscores.
            Empty names return False.
    """
    # Match suffixes so prefixed credentials such as session_token and X-API-Key count.
    credential = r"password|secret|token|cookie|session(?:[-_]?id)?|(?:api|access|private)[-_]?key|authorization"
    credential_suffix = rf"(?:{credential})$"
    return re.search(credential_suffix, name, re.IGNORECASE) is not None
