"""Runtime packaging preserves the upstream SDK metadata and unrelated settings."""

from pathlib import Path
import tomllib

import pytest

from website_client.generation import configure_openapi_package, render_template


@pytest.mark.parametrize("public_client", [False, True])
def test_openapi_metadata_preserves_upstream_settings_and_comments(
    tmp_path, public_client
):
    """Package adaptation retains upstream metadata and comments while adding the selected runtime dependencies."""
    metadata_path = tmp_path / "pyproject.toml"
    upstream_metadata = (
        Path(__file__).resolve().parents[1] / "fixtures/upstream-pyproject.toml"
    )
    metadata_path.write_bytes(upstream_metadata.read_bytes())
    original_metadata = tomllib.loads(metadata_path.read_text())

    configure_openapi_package(
        tmp_path, "example-client", "example_client", public_client=public_client
    )

    updated_metadata_text = metadata_path.read_text()
    updated_metadata = tomllib.loads(updated_metadata_text)
    poetry = updated_metadata["tool"]["poetry"]
    dependencies = poetry["dependencies"]
    assert updated_metadata["build-system"] == original_metadata["build-system"]
    assert poetry["description"] == original_metadata["tool"]["poetry"]["description"]
    assert dependencies["httpx"] == {"version": ">=0.28,<0.29", "extras": ["http2"]}
    assert dependencies["python"] == ">=3.11,<4"
    assert dependencies["playwright"] == ">=1.58,<2"
    assert poetry["scripts"]["upstream-command"] == "example_client.upstream:main"
    cli_module = "public_cli" if public_client else "_cli"
    assert (
        poetry["scripts"]["example-client"] == f"example_client.{cli_module}:entrypoint"
    )
    if public_client:
        assert dependencies["filelock"] == ">=3.20,<4"
        assert dependencies["platformdirs"] == ">=4,<5"
    else:
        assert "filelock" not in dependencies
        assert "platformdirs" not in dependencies
    for comment in (
        "# Upstream build metadata must survive adaptation.",
        "# This table has an inline comment and unusual spacing.",
        "# Retain extras.",
        "# Retain upstream commands.",
    ):
        assert comment in updated_metadata_text


@pytest.mark.parametrize(
    ("template", "protocol_dependency"),
    [
        ("graphql_pyproject.toml.tmpl", "pydantic"),
        ("operations_pyproject.toml.tmpl", "graphql-core"),
    ],
)
def test_graphql_templates_declare_their_complete_runtime(
    template, protocol_dependency
):
    """Each GraphQL package template declares shared and protocol-specific runtime dependencies and its CLI."""
    rendered_metadata = tomllib.loads(
        render_template(template, name="example-client", package="example_client")
    )
    dependencies = rendered_metadata["project"]["dependencies"]
    for dependency in ("httpx", "playwright", protocol_dependency):
        assert any(value.startswith(dependency + ">=") for value in dependencies)
    assert rendered_metadata["project"]["scripts"] == {
        "example-client": "example_client._cli:entrypoint"
    }
