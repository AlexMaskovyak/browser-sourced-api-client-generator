"""Select one reproducible GET path from an authenticated page."""

from website_client.page_link import PageLink, first_page_link


def test_first_eligible_link_on_the_dashboard_wins() -> None:
    """Choose the team guide before the later eligible page."""
    sign_in_url = "https://example.test"
    dashboard_url = sign_in_url + "/app"
    dashboard_links = [
        "https://elsewhere.test/guide",
        "/logout",
        "/team/123",
        "/team?key=private",
        "/app#settings",
        "/app",
        "/team/guide",
        "/another-page",
    ]

    page_link_for_the_client = first_page_link(sign_in_url, dashboard_url, dashboard_links)

    assert page_link_for_the_client == PageLink("/team/guide")


def test_foreign_dashboard_cannot_supply_a_link_back_to_the_login_site() -> None:
    """A foreign dashboard cannot provide a trusted link even when its anchor returns to the login site."""
    sign_in_url = "https://example.test"
    foreign_dashboard_url = "https://elsewhere.test/app"
    link_back_to_the_site = "https://example.test/guide"

    page_link_for_the_client = first_page_link(sign_in_url, foreign_dashboard_url, [link_back_to_the_site])

    assert page_link_for_the_client is None
