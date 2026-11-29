"""HTTP routes and real GraphQL execution for synthetic payroll websites."""

import copy
import json
import secrets
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from string import Template
from urllib.parse import parse_qs, urlsplit

from fixture_site import LOGIN_FORM, VERIFICATION_FORM, SiteRequestHandler
from graphql import GraphQLError, graphql_sync
from payroll_records import PayrollFailure

APP_DIRECTORY = Path(__file__).with_name("payroll_app")
SIGN_IN_INSTRUCTIONS = Template((APP_DIRECTORY / "sign_in_instructions.html").read_text())
RESTART_SIGN_IN = (APP_DIRECTORY / "restart_sign_in.html").read_text()
MAX_REQUEST_BODY_BYTES = 16 * 1024


class PayrollRequestHandler(SiteRequestHandler):
    @property
    def session(self) -> str | None:
        """Read only this protocol's exact named session cookie."""
        return self.cookie_value(self.site.session_cookie_name)

    @property
    def authenticated(self) -> bool:
        """Accept an active session issued by a completed payroll MFA login."""
        return self.session in self.site.sessions

    def cookie_value(self, name: str) -> str | None:
        """Parse the cookie header without substring matches or cross-protocol cookies."""
        cookies = SimpleCookie()
        try:
            cookies.load(self.headers.get("Cookie", ""))
        except CookieError:
            return None
        return cookies[name].value if name in cookies else None

    def do_GET(self):
        """Serve ordinary app pages, static controls and authenticated protocol reads."""
        target = urlsplit(self.path)
        if target.path == "/login":
            self.send_sign_in_form(LOGIN_FORM)
            return
        if target.path == "/mfa":
            with self.site.state_lock:
                if self.cookie_value(self.site.challenge_cookie_name) not in self.site.challenges:
                    self.send_html(RESTART_SIGN_IN)
                    return
            self.send_sign_in_form(VERIFICATION_FORM)
            return
        if target.path in {"/", "/app", "/expenses", "/paystubs", "/expenses/new"} or target.path.startswith("/expenses/"):
            if not self.authenticated:
                self.redirect("/login")
                return
            self.send_html((APP_DIRECTORY / "app.html").read_text().replace("PROTOCOL_VALUE", self.site.protocol))
            return
        if target.path in {"/assets/payroll.js", "/assets/payroll.css", f"/assets/payroll-{self.site.protocol}.js"}:
            self.send_response(200)
            self.send_header("Content-Type", "text/javascript" if target.path.endswith(".js") else "text/css")
            self.end_headers()
            self.wfile.write((APP_DIRECTORY / target.path.rsplit("/", 1)[1]).read_bytes())
            return
        if target.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        if target.path.startswith("/api/paystubs/") and target.path.endswith("/pdf"):
            self.serve_pdf(target.path.split("/")[-2])
            return
        if self.site.protocol == "rest":
            query = parse_qs(target.query)
            if target.path == "/api/expenses":
                self.serve_rest("Expenses", {"cursor": query["cursor"][0]} if "cursor" in query else {})
                return
            if target.path.startswith("/api/expenses/"):
                self.serve_rest("Expense", {"id": target.path.rsplit("/", 1)[1]})
                return
            if target.path == "/api/paystubs":
                self.serve_rest("Paystubs", {})
                return
        self.send_json({"error": "Not found"}, 404)

    def do_POST(self):
        """Validate small request bodies before login, GraphQL execution or REST writes."""
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_json({"error": "Invalid content length"}, 400)
            return
        if not 0 <= length <= MAX_REQUEST_BODY_BYTES:
            self.send_json({"error": "Request body too large"}, 413)
            return
        try:
            text = self.rfile.read(length).decode("utf-8")
        except UnicodeDecodeError:
            self.send_json({"error": "Expected UTF-8"}, 400)
            return
        if self.path in {"/login", "/mfa"}:
            self.sign_in(parse_qs(text))
            return
        try:
            payload = json.loads(text)
            if not isinstance(payload, dict):
                raise ValueError("Expected JSON object")
        except ValueError:
            self.send_json({"error": "Expected a JSON object"}, 400)
            return
        if self.site.protocol == "graphql" and self.path == "/graphql":
            self.serve_graphql(payload)
            return
        operations = {"/api/expense-authorizations": "AuthorizeExpense", "/api/expenses": "SubmitExpense"}
        if self.site.protocol == "rest" and self.path in operations:
            self.serve_rest(operations[self.path], payload)
            return
        self.send_json({"error": "Not found"}, 404)

    def sign_in(self, fields: dict):
        """Issue a new independent session only after correct password and one-time MFA challenge."""
        with self.site.state_lock:
            if self.path == "/login":
                self.verify_password(fields)
                return
            self.verify_code(fields.get("code"))

    def verify_password(self, fields: dict):
        """Start verification only when the supplied credentials match this site's account."""
        valid = all(fields.get(key) == [self.site.secrets[key]] for key in ("username", "password"))
        if not valid:
            self.send_sign_in_form(LOGIN_FORM, "Sign-in failed. Check the username and password for this site and try again.")
            return

        challenge = secrets.token_urlsafe(32)
        self.site.challenges.add(challenge)
        self.site.counts["password"] += 1
        self.redirect("/mfa", f"{self.site.challenge_cookie_name}={challenge}")

    def verify_code(self, submitted_codes: list[str] | None):
        """Allow a code retry on an active challenge and consume it after a successful match."""
        challenge = self.cookie_value(self.site.challenge_cookie_name)
        if challenge not in self.site.challenges:
            self.send_html(RESTART_SIGN_IN)
            return
        if submitted_codes != [self.site.secrets["code"]]:
            self.send_sign_in_form(VERIFICATION_FORM, "That verification code did not match. Check this site's code and try again.")
            return

        self.site.challenges.remove(challenge)
        session = secrets.token_urlsafe(32)
        self.site.sessions.add(session)
        self.site.counts["mfa"] += 1
        self.redirect("/app", f"{self.site.session_cookie_name}={session}")

    def send_sign_in_form(self, form: str, feedback: str = ""):
        """Identify the employee account source and show any retry instructions on the form."""
        protocol = "REST" if self.site.protocol == "rest" else "GraphQL"
        instructions = SIGN_IN_INSTRUCTIONS.substitute(protocol=protocol, feedback=feedback)
        self.send_html(form.replace("<!-- site sign-in instructions -->", instructions))

    def record_request(self, operation: str, arguments: dict, status: int, query: str | None = None):
        """Record actual API attempts while excluding authorization tokens and session values."""
        safe_arguments = {key: value for key, value in arguments.items() if key != "confirmation_token"}
        with self.site.state_lock:
            self.site.requests.append(
                {
                    "method": self.command,
                    "path": urlsplit(self.path).path,
                    "protocol": self.site.protocol,
                    "operation": operation,
                    "arguments": copy.deepcopy(safe_arguments),
                    "authenticated": self.authenticated,
                    "status": status,
                    "query": query,
                }
            )

    def serve_rest(self, operation: str, arguments: dict):
        """Execute one REST operation and record the actual success or rejection status."""
        try:
            result = self.site.execute(operation, arguments, self.session)
            status = 201 if operation == "SubmitExpense" else 200
        except PayrollFailure as error:
            result, status = {"error": str(error)}, error.status
        self.record_request(operation, arguments, status)
        self.send_json(result, status)

    def serve_graphql(self, payload: dict):
        """Validate and execute a real GraphQL document against the backend's typed schema."""
        query = payload.get("query")
        arguments = payload.get("variables") or {}
        operation = payload.get("operationName") or "Unnamed"
        if not isinstance(query, str) or not isinstance(arguments, dict) or not isinstance(operation, str):
            self.send_json({"errors": [{"message": "Invalid GraphQL request"}]}, 400)
            return
        if not self.authenticated:
            self.record_request(operation, arguments, 401, query)
            self.send_json({"errors": [{"message": "Sign-in required", "extensions": {"code": "UNAUTHENTICATED"}}]}, 401)
            return
        root = {
            "expenses": self.resolver("Expenses"),
            "expense": self.resolver("Expense"),
            "paystubs": self.resolver("Paystubs"),
            "paystubDownload": self.resolver("PaystubDownload"),
            "authorizeExpense": self.resolver("AuthorizeExpense"),
            "submitExpense": self.resolver("SubmitExpense"),
        }
        result = graphql_sync(self.site.payroll_schema, query, root_value=root, variable_values=arguments, operation_name=payload.get("operationName"))
        self.record_request(operation, arguments, 200, query)
        self.send_json(result.formatted)

    def resolver(self, operation: str):
        """Adapt one schema field to its owned backend operation and GraphQL error code."""

        def resolve(_info, **arguments):
            """Execute the selected field using validated GraphQL arguments and the current session."""
            try:
                return self.site.execute(operation, arguments, self.session)
            except PayrollFailure as error:
                code = {401: "UNAUTHENTICATED", 403: "FORBIDDEN", 404: "NOT_FOUND"}.get(error.status, "BAD_USER_INPUT")
                raise GraphQLError(str(error), extensions={"code": code}) from error

        return resolve

    def serve_pdf(self, record_id: str):
        """Require authentication and stream the selected backend PDF as an ordinary download."""
        try:
            self.site.execute("PaystubDownload", {"id": record_id}, self.session)
        except PayrollFailure as error:
            self.record_request("PaystubDownload", {"id": record_id}, error.status)
            self.send_json({"error": str(error)}, error.status)
            return
        data = self.site.pdfs[record_id]
        self.record_request("PaystubDownload", {"id": record_id}, 200)
        self.send_response(200)
        self.send_header("Content-Type", "application/pdf")
        self.send_header("Content-Disposition", f'attachment; filename="{record_id}.pdf"')
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
