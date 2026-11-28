"""Serve website assets that exercise real browser exploration and blocked writes."""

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


def response(path):
    """Return the content type and text for a known exploration route, or None."""
    asset_name = ROUTES.get(path)
    if asset_name is None:
        return None
    content_type = (
        "application/javascript" if asset_name.endswith(".js") else "text/html"
    )
    return content_type, (SITE_ASSETS / asset_name).read_text()
