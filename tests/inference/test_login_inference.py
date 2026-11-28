"""The inferred public names and wire query argument names are deterministic."""

from website_client.login_capture import _public_definition


def definition(paths):
    """Give each supplied path the same upstream operation name to exercise public naming."""
    return {
        "openapi": "3.1.0",
        "info": {"title": "Observed", "version": "1"},
        "paths": {
            path: {
                "get": {
                    "operationId": "upstreamName",
                    "parameters": [
                        {
                            "in": "query",
                            "name": "record_id",
                            "required": True,
                            "schema": {"type": "integer"},
                        }
                    ],
                    "responses": {
                        "200": {
                            "description": "Observed",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {"title": {"type": "string"}},
                                    },
                                }
                            },
                        }
                    },
                }
            }
            for path in paths
        },
    }


def test_names_preserve_route_and_query_string_wire_contract():
    """Public operation names follow routes and retain string query argument names."""
    spec = _public_definition(definition(["/records"]))
    operation = spec["paths"]["/records"]["get"]

    assert operation["operationId"] == "get_records"
    assert operation["parameters"] == [
        {
            "in": "query",
            "name": "record_id",
            "required": False,
            "schema": {"type": "string"},
        }
    ]


def test_colliding_route_names_are_unique_and_independent_of_input_order():
    """Colliding route spellings produce two stable names regardless of input order."""
    first = _public_definition(definition(["/some-records", "/some_records"]))
    second = _public_definition(definition(["/some_records", "/some-records"]))

    assert first == second
    operation_names = {item["get"]["operationId"] for item in first["paths"].values()}

    assert len(operation_names) == 2


def test_observed_json_and_selected_html_link_survive_the_same_generation(
    monkeypatch, tmp_path
):
    """Generation retains both observed JSON and the selected HTML read operation."""
    import json

    from website_client.login_generation import generate_login_client
    from website_client.page_link import PageLink

    generated = []

    def generate(output, name, document, **kwargs):
        """Collect the OpenAPI document handed to generation without building another wheel."""
        generated.append(json.loads(document))
        return {"operations": []}

    monkeypatch.setattr(
        "website_client.login_generation.generate_openapi_client", generate
    )

    generate_login_client(
        "https://example.test",
        tmp_path / "client",
        definition=_public_definition(definition(["/records"])),
        link=PageLink("/help"),
    )
    [specification] = generated

    assert specification["paths"]["/records"]["get"]["operationId"] == "get_records"
    assert specification["paths"]["/help"]["get"]["operationId"] == "read_linked_page"
