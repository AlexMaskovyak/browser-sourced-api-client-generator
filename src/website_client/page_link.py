"""Describe one ordinary page link from the authenticated dashboard."""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from .browser import origin
from .discovery import route
from .exploration_policy import clean_navigation


@dataclass(frozen=True)
class PageLink:
    """A literal page path suitable for an OpenAPI GET operation."""

    path: str

    def __post_init__(self) -> None:
        """Reject paths containing parameters, unsafe characters or doubled slashes."""
        if not re.fullmatch(r"/[a-zA-Z0-9._~/\-]*", self.path) or "//" in self.path:
            raise ValueError("A page link needs a literal website path.")

    def openapi_paths(self) -> dict[str, Any]:
        """Describe this linked page in an OpenAPI document.

        Returns:
            A mapping with the literal page path as its only key. The value
            defines a GET named `read_linked_page` with an HTTP 200 HTML
            response represented as a string.
        """
        return {
            self.path: {
                "get": {
                    "operationId": "read_linked_page",
                    "responses": {
                        "200": {
                            "description": "Linked page",
                            "content": {"text/html": {"schema": {"type": "string"}}},
                        }
                    },
                }
            }
        }


def first_page_link(website: str, dashboard: str, hrefs: Iterable[str]) -> PageLink | None:
    """Return the first eligible same-origin link, or None when no link qualifies.

    Args:
        website: Sign-in URL whose origin limits eligible links.
        dashboard: URL the browser reached after sign-in.
        hrefs: Href values in dashboard document order, including relative links.

    Returns:
        A PageLink containing the first eligible literal path in document order.
        Selection skips links with a query, fragment or variable path segment.
        Returns None when the dashboard is on another origin or no link qualifies.
    """
    allowed_origin = origin(website)
    if origin(dashboard.split("#", 1)[0]) != allowed_origin:
        return None
    dashboard_path = urlsplit(dashboard).path
    for href in hrefs:
        address = clean_navigation(dashboard, href, allowed_origin)
        if not address:
            continue
        parsed = urlsplit(address)
        if parsed.query or parsed.fragment or parsed.path == dashboard_path:
            continue
        _, path, parameters = route(address)
        if parameters or path != parsed.path:
            continue
        try:
            return PageLink(path)
        except ValueError:
            continue
    return None
