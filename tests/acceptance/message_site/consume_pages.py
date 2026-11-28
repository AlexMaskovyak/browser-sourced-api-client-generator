"""Read both pages through the installed public models and returned cursor."""

import json

from login_client import Client


def serialize_page(page):
    """Read nested model attributes so dictionary-only responses cannot satisfy the Python contract."""
    return {
        "items": [{"id": item.id, "subject": item.subject, "sender": {"name": item.sender.name, "address": item.sender.address}} for item in page.items],
        "next_cursor": page.next_cursor,
    }


client = Client()
first_page = client.get_messages()
assert isinstance(first_page.next_cursor, str) and first_page.next_cursor
second_page = client.get_messages(cursor=first_page.next_cursor)
assert second_page.next_cursor is None
print(json.dumps([serialize_page(first_page), serialize_page(second_page)]))
