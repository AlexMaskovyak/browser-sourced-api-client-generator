"""Keep approval documents private until captured business writes corroborate them.

Only input and token hashes survive observation. They remain in memory and are
never exported. A redacted HAR cannot re-establish the transfer; preserve the
original capture manifest for normalization and client generation.
"""

import hashlib
import json
import re
from collections.abc import MutableMapping
from dataclasses import dataclass
from urllib.parse import unquote_plus, urlsplit

from graphql import parse

from .operation_contracts import method_name
from .operation_requests import sanitized_graphql_body

AUTH_OPERATION = re.compile(r"auth|token|password|credential|session|log.?in|sign.?in", re.I)
TOKEN_FIELDS = {"confirmation_token", "approval_token"}
CONFIRMATION_FIELDS = {"confirm", "confirmed", "approve", "approved"}


@dataclass(frozen=True)
class Transfer:
    """Identify a token and input shared by two successful requests at one endpoint."""

    endpoint_hash: str
    object_name: str
    token_name: str
    input_hash: str
    token_hash: str

    def __post_init__(self):
        """Reject malformed correlation records before they can authorize publication."""
        if any(type(value) is not str or not value for value in (self.object_name, self.token_name)):
            raise ValueError("Invalid approval transfer identifiers.")
        if self.token_name not in TOKEN_FIELDS or any(
            type(value) is not str or not re.fullmatch(r"[a-f0-9]{64}", value) for value in (self.endpoint_hash, self.input_hash, self.token_hash)
        ):
            raise ValueError("Invalid approval transfer hashes.")


@dataclass(frozen=True)
class PendingGrant:
    """Retain sanitized grant syntax and references to its redacted report and HAR request."""

    address: str
    declaration: dict
    endpoint: dict
    request: dict
    redacted_payload: str
    transfer: Transfer | None

    def __post_init__(self):
        """Require sanitized publication locations and a valid optional transfer."""
        if type(self.address) is not str or not self.address or any(type(value) is not dict for value in (self.declaration, self.endpoint, self.request)):
            raise ValueError("Invalid pending approval observation.")
        if type(self.redacted_payload) is not str or self.transfer is not None and type(self.transfer) is not Transfer:
            raise ValueError("Invalid pending approval evidence.")

    @property
    def digest(self):
        """Identify the sanitized declaration without retaining request values."""
        return hashlib.sha256(self.declaration["document"].encode()).hexdigest()


class ApprovalCapture:
    """Accumulate bounded observations and resolve them once when capture files are emitted."""

    def __init__(self):
        """Start without pending grants or successful business submissions."""
        self.pending = []
        self.submissions = {}

    def observe(self, declaration, payload, body, status, address, observed_url, endpoint, request):
        """Inspect only approval and submission mutations; retain no raw input or token values."""
        name = method_name(declaration["name"])
        action, _, object_name = name.partition("_")
        if declaration["kind"] != "mutation" or action not in {"authorize", "submit", "create"} or not object_name:
            return
        document = parse(declaration["document"])
        if len(document.definitions) != 1:
            return
        selected = document.definitions[0]
        transfer = observed_transfer(selected, payload, body, status, endpoint_hash(observed_url), object_name, action == "authorize")
        if action == "authorize":
            self.pending.append(PendingGrant(address, declaration, endpoint, request, request["postData"]["text"], transfer))
            return
        if transfer is not None:
            digest = hashlib.sha256(declaration["document"].encode()).hexdigest()
            self.submissions.setdefault(transfer, set()).add(digest)

    def publish(self, documents: MutableMapping[str, str], sources: MutableMapping[str, set[str]]) -> None:
        """Expose only unambiguous grants whose exact token and input reached a stored-object write.

        Args:
            documents: Sanitized GraphQL documents keyed by content digest, updated in place.
            sources: Observed endpoint addresses keyed by document digest, updated in place.
        """
        grants = {}
        for pending in self.pending:
            documents.pop(pending.digest, None)
            sources.pop(pending.digest, None)
            pending.endpoint["graphql"] = None
            pending.endpoint["graphqlUnmodeled"] = True
            pending.request["postData"]["text"] = pending.redacted_payload
            if pending.transfer is not None:
                grants.setdefault(pending.transfer, set()).add(pending.digest)
        for pending in self.pending:
            transfer = pending.transfer
            if transfer is None or len(grants[transfer]) != 1 or len(self.submissions.get(transfer, ())) != 1:
                continue
            declaration = pending.declaration
            documents[pending.digest] = declaration["document"]
            sources.setdefault(pending.digest, set()).add(pending.address)
            pending.endpoint["graphql"] = declaration
            pending.endpoint["graphqlUnmodeled"] = False
            pending.request["postData"]["text"] = sanitized_graphql_body(declaration)


def approval_candidate(document, selected):
    """Recognize private grant candidates without relaxing the public authentication-name filter."""
    name = method_name(selected.name.value)
    action, _, object_name = name.partition("_")
    if len(document.definitions) != 1 or selected.operation.value != "mutation" or action != "authorize" or not object_name:
        return False
    if AUTH_OPERATION.search(object_name) or set(object_name.split("_")) & {"user", "account", "identity", "access", "refresh", "secret", "permission"}:
        return False
    root = matching_root(selected)
    if root is None or root.selection_set is None:
        return False
    results = root.selection_set.selections
    return len(results) == 1 and results[0].kind == "field" and results[0].alias is None and method_name(results[0].name.value) in TOKEN_FIELDS


def matching_root(selected):
    """Require exactly one unaliased field whose name matches the selected mutation."""
    selections = selected.selection_set.selections
    if len(selections) != 1 or selections[0].kind != "field":
        return None
    root = selections[0]
    return root if root.alias is None and method_name(root.name.value) == method_name(selected.name.value) else None


def observed_transfer(selected, payload, body, status, location_hash, object_name, grant):
    """Hash actual matching values only after a successful confirmed grant or stored-object write."""
    if not 200 <= status < 300 or not isinstance(body, dict) or body.get("errors"):
        return None
    root = matching_root(selected)
    data, variables = body.get("data"), payload.get("variables")
    if root is None or not isinstance(data, dict) or not isinstance(variables, dict):
        return None
    result = data.get(root.name.value)
    if not isinstance(result, dict):
        return None
    arguments, typed_inputs = typed_arguments(selected, root)
    inputs = [variables.get(name) for name in arguments.values() if typed_inputs.get(name) == object_name + "_input"]
    if len(inputs) != 1 or not isinstance(inputs[0], dict) or not inputs[0]:
        return None
    token = transferred_token(result, variables, arguments, typed_inputs, grant)
    if token is None:
        return None
    input_hash = hashlib.sha256(json.dumps(inputs[0], sort_keys=True, allow_nan=False, separators=(",", ":")).encode()).hexdigest()
    token_hash = hashlib.sha256(token[1].encode()).hexdigest()
    return Transfer(location_hash, object_name, token[0], input_hash, token_hash)


def typed_arguments(selected, root):
    """Map root arguments to variables and their declared non-list scalar or input types."""
    arguments = {item.name.value: item.value.name.value for item in root.arguments if item.value.kind == "variable"}
    types = {}
    for definition in selected.variable_definitions or ():
        variable_type = definition.type
        if variable_type.kind == "non_null_type":
            variable_type = variable_type.type
        if variable_type.kind == "named_type":
            types[definition.variable.name.value] = method_name(variable_type.name.value)
    return arguments, types


def transferred_token(result, variables, arguments, typed_inputs, grant):
    """Select a confirmed grant token or the token consumed by a successful stored-object write."""
    if grant:
        confirmed = any(
            method_name(name) in CONFIRMATION_FIELDS and typed_inputs.get(name) == "boolean" and variables.get(name) is True for name in arguments.values()
        )
        if not confirmed:
            return None
        tokens = [(method_name(name), value) for name, value in result.items() if method_name(name) in TOKEN_FIELDS]
    else:
        if type(result.get("id")) not in {str, int} or not str(result["id"]):
            return None
        tokens = [(method_name(name), variables.get(variable)) for name, variable in arguments.items() if method_name(name) in TOKEN_FIELDS]
    if len(tokens) != 1 or type(tokens[0][1]) is not str or not tokens[0][1] or tokens[0][1] == "[REDACTED]":
        return None
    return tokens[0]


def endpoint_hash(url):
    """Correlate exact routes and routing queries privately, ignoring only the operation selector."""
    parsed = urlsplit(url)
    query = "&".join(field for field in parsed.query.split("&") if unquote_plus(field.partition("=")[0]) != "operationName")
    address = parsed._replace(netloc=parsed.netloc.lower(), query=query, fragment="").geturl()
    return hashlib.sha256(address.encode()).hexdigest()
