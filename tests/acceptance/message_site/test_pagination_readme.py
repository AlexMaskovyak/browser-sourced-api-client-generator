"""Execute the delivered pagination examples without inventing caller inputs."""

import copy
import re

import pytest

from . import test_pagination
from .support import install_application

pagination_site = test_pagination.pagination_site


@pytest.mark.parametrize("interface,language,operation", [("python", "python", "get_messages("), ("cli", "sh", "get-messages")], ids=["python", "cli"])
def test_rendered_readme_reads_both_pages_without_extra_requests(pagination_site, tmp_path, interface, language, operation):
    """The delivered example preserves both fresh pages in two reads when the opaque cursor starts with a dash."""
    site = pagination_site
    generated = test_pagination.generate_from_dashboard(site, tmp_path)
    application = install_application(generated, tmp_path)
    readme = (generated.project_directory / "README.md").read_text()
    fenced_examples = re.findall(r"```" + language + r"\n(.*?)\n```", readme, re.DOTALL)
    read_examples = [example for example in fenced_examples if operation in example]
    assert len(read_examples) == 1, f"Expected one complete {interface} read example in the delivered README"
    script = application.working_directory / ("readme.py" if interface == "python" else "readme.sh")
    script.write_text(read_examples[0] + "\n")
    arguments = [str(application.python_executable), "-I", str(script)] if interface == "python" else ["/bin/sh", str(script)]
    site.cursor_prefix = "-c_"
    site.replace_records(f"README {interface}")
    expected_records = copy.deepcopy(site.records)
    requests_before = len(site.page_requests)
    login_counts = site.counts.copy()

    actual_pages = test_pagination.run_consumer(application, arguments)

    actual_requests = site.page_requests[requests_before:]
    assert actual_pages[0]["next_cursor"].startswith("-c_")
    test_pagination.assert_page_pair(actual_requests, actual_pages, expected_records, stage=f"Delivered README {interface}")
    assert site.cursor_offsets == {actual_pages[0]["next_cursor"]: site.page_size}
    assert site.counts == login_counts, "The documented read reopened sign-in or the dashboard."
    proof = tmp_path / "readme-pagination-proof.txt"
    test_pagination.save_consumer_proof(proof, f"README {interface}", expected_records, actual_pages, actual_requests)
    print(proof.read_text())
