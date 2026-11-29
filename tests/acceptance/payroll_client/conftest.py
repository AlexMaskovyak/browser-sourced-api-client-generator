"""Capture ordinary employee actions and install their generated client wheels."""

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.acceptance.message_site.support import BROWSER_PATH
from tests.acceptance.payroll_site.support import complete_sign_in, fill_expense


@dataclass
class InstalledPayroll:
    """Keep a disposable backend, installed package and its public operation inventory."""

    site: object
    root: Path
    python: Path
    cli: Path
    operations: dict
    captured_expense_ids: set
    captured_paystub_ids: set
    failure: str = ""


@pytest.fixture(scope="module", params=["rest", "graphql", "rest-reads"])
def installed_payroll(request, tmp_path_factory):
    """Build real wheels from live browser capture, without supplying a schema or operation document."""
    if not Path(BROWSER_PATH).is_file():
        pytest.skip("Requires the repository Docker image and real Chromium")

    root = tmp_path_factory.mktemp("installed-payroll-" + request.param)
    with pytest.MonkeyPatch.context() as patch:
        patch.syspath_prepend("/work/docker")
        patch.setenv("HOME", str(root))
        patch.setenv("SSL_CERT_FILE", str(root / "ca.crt"))
        from payroll_site import PayrollSite
        from test_login import assert_container_environment, install_generated_wheel

        assert_container_environment()
        site = PayrollSite(root, protocol=request.param.split("-")[0])
        seed_expenses = list(site.expenses)
        try:
            capture_workflows(site, root, reads_only=request.param == "rest-reads")
            # The UI's explicitly authorized capture write is separate from consumer writes.
            site.expenses[:] = seed_expenses
            site.cursors.clear()
            capture_requests = site.snapshot()["requests"]
            captured_expense_ids = {item["arguments"].get("id") for item in capture_requests if item["operation"] == "Expense"}
            captured_paystub_ids = {item["arguments"].get("id") for item in capture_requests if item["operation"] == "PaystubDownload"}
            project, operations, failure = generate_client(site, root)
            environment = root / "installed"
            if not failure:
                install_generated_wheel(project, environment)
            consumer = root / "outside-source"
            consumer.mkdir()
            shutil.copyfile(Path(__file__).with_name("consume.py"), consumer / "consume.py")
            yield InstalledPayroll(
                site, root, environment / "bin/python", environment / "bin/payroll-client", operations, captured_expense_ids, captured_paystub_ids, failure
            )
        finally:
            snapshot = site.snapshot()
            snapshot.pop("pdfs")
            (root / "backend-evidence.json").write_text(json.dumps(snapshot, indent=2))
            site.close()


def capture_workflows(site, root, *, reads_only):
    """Sign in, start supported manual capture, and exercise the site's own employee controls."""
    from terminal_command import Command, eventually
    from test_login import assert_no_credentials

    command = Command(site, args=["discover", "--url", site.url, "--output", str(root / "capture"), "--browser", "chromium", "--browser-path", BROWSER_PATH])
    try:
        eventually(command.ready)
        command.connect()
        page = command.connection.page
        complete_sign_in(page, site)
        os.write(command.terminal, b"\n")

        def capture_ready():
            """Wait until the public command says subsequent browser actions are being recorded."""
            command.pump()
            return "Capture started." in command.output

        eventually(capture_ready)
        if not reads_only:
            page.reload()
        page.get_by_role("link", name="Submitted expenses", exact=True).click()
        page.locator("[data-expense-id]").first.wait_for()
        captured_expense = page.locator("[data-expense-id]").first.get_attribute("data-expense-id")
        page.get_by_role("button", name="Next page", exact=True).click()
        page.get_by_role("button", name="Next page", exact=True).wait_for(state="visible")
        eventually(lambda: page.get_by_role("button", name="Next page", exact=True).is_disabled())
        page.get_by_role("link", name="Submitted expenses", exact=True).click()
        page.get_by_role("link", name="View expense " + captured_expense, exact=True).click()
        page.get_by_text("Receipt reference", exact=True).wait_for()
        if not reads_only:
            fill_expense(page)
            page.get_by_role("button", name="Confirm submission", exact=True).click()
            page.get_by_text("Expense submitted.", exact=True).wait_for()
        page.get_by_role("link", name="Paystubs", exact=True).click()
        page.locator("[data-paystub-id]").first.wait_for()
        if not reads_only:
            with page.expect_download() as download:
                page.locator("[data-paystub-id]").first.get_by_role("link", name="Download PDF", exact=True).click()
            assert download.value.failure() is None
        page.wait_for_load_state("networkidle")
        os.write(command.terminal, b"\n")
        assert command.wait() == 0, "Capture failed: " + command.output
        command.cleanup_verified()
        assert_no_credentials(command.output, site)
        snapshot = site.snapshot()
        expected_operations = {"Expenses", "Expense", "Paystubs"}
        if not reads_only:
            expected_operations |= {"AuthorizeExpense", "SubmitExpense", "PaystubDownload"}
        assert expected_operations <= {item["operation"] for item in snapshot["requests"]}
        assert len(snapshot["mutations"]) == (0 if reads_only else 1), "Only an explicitly confirmed browser expense may be created during capture"
    finally:
        (root / "capture-command.txt").write_text(command.output)
        command.stop()


def generate_client(site, root):
    """Generate one captured data service through the supported public command sequence."""
    normalized = root / "normalized.json"
    normalization = subprocess.run(
        ["website-client", "normalize", "--input", str(root / "capture"), "--output", str(normalized)], capture_output=True, text=True, timeout=60
    )
    assert normalization.returncode == 0, normalization.stderr
    manifest = json.loads(normalized.read_text())
    protocol = "graphql" if site.protocol == "graphql" else "openapi"
    services = [item for item in manifest["services"] if item["protocol"] == protocol]
    if len(services) != 1:
        return root / "generated", {}, f"Normalization: expected one {protocol} service from live capture, found {len(services)}"
    return generate_service(services[0], root, normalized, "payroll-client")


def generate_service(service, root, normalized, name):
    """Generate one manifest-selected service and read the actual emitted SDK operation names."""
    project = root / name
    generated = subprocess.run(
        ["website-client", "generate", "--manifest", str(normalized), "--service", service["id"], "--allow-inferred", "--name", name, "--output", str(project)],
        capture_output=True,
        text=True,
        timeout=180,
    )
    (root / (name + "-generation.txt")).write_text(generated.stdout + generated.stderr)
    if generated.returncode:
        return project, {}, "Generation: " + generated.stderr.strip()
    package = name.replace("-", "_")
    metadata = json.loads((project / package / "_operations.json").read_text())
    if service["protocol"] == "graphql":
        return project, {operation_name: {"name": operation_name, "package": package, **item} for operation_name, item in metadata.items()}, ""
    spec = json.loads((project / "openapi.json").read_text())
    operations = {}
    for path, path_item in spec["paths"].items():
        for method, operation in path_item.items():
            if method not in {"get", "post"}:
                continue
            name = operation.get("operationId")
            if name in metadata:
                operations[method.upper() + " " + path] = {
                    "name": name,
                    "package": package,
                    **metadata[name],
                    "parameters": path_item.get("parameters", []) + operation.get("parameters", []),
                }
    return project, operations, ""


@pytest.fixture
def isolated_caller_headers(installed_payroll):
    """Sign in through both forms and restore backend records after each installed caller's scenario."""
    from playwright.sync_api import sync_playwright

    site = installed_payroll.site
    expenses, mutations, paystubs, pdfs = list(site.expenses), list(site.mutations), list(site.paystubs), dict(site.pdfs)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path="/usr/bin/chromium", headless=True, args=["--no-sandbox"])
        context = browser.new_context()
        try:
            complete_sign_in(context.new_page(), installed_payroll.site)
            cookies = context.cookies(installed_payroll.site.url)
            yield {"Cookie": "; ".join(item["name"] + "=" + item["value"] for item in cookies)}
        finally:
            context.close()
            browser.close()
            site.expenses[:], site.mutations[:], site.paystubs[:], site.pdfs = expenses, mutations, paystubs, pdfs
            site.cursors.clear()
