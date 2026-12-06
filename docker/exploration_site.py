"""Serve website assets that exercise real browser exploration and blocked writes."""

from collections.abc import Mapping
from pathlib import Path

SITE_ASSETS = Path(__file__).with_name("exploration_app")
ROUTES = {
    "/create-expense.js": "create-expense.js",
    "/reports-runtime.js": "reports-runtime.js",
    "/worker.js": "worker.js",
    "/app": "app.html",
    "/reports": "reports.html",
    "/reports/details": "report-details.html",
    "/records?page=1": "records-first.html",
    "/records?page=2": "records-next.html",
}


def response(path: str, *, routes: Mapping[str, str] = ROUTES, site_assets: Path = SITE_ASSETS) -> tuple[str, str] | None:
    """Return the media type and content for an exploration fixture, or None for an unknown route.

    Args:
        path: Request path and optional query as sent by the browser.
        routes: Request paths mapped to local fixture filenames.
        site_assets: Directory containing those fixture files.
    """
    asset_name = routes.get(path)
    if asset_name is None:
        return None
    content_type = "application/javascript" if asset_name.endswith(".js") else "text/html"
    return content_type, (site_assets / asset_name).read_text()
