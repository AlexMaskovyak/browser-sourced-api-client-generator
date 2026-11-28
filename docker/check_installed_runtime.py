"""Verify that the client environment contains only its runtime dependencies."""

from importlib.util import find_spec


generation_packages = ("website_client", "ariadne_codegen", "openapi_python_client")
for package_name in generation_packages:
    assert find_spec(package_name) is None, (
        f"Generator dependency installed in client environment: {package_name}"
    )
