"""Exercise a captured query argument named operation through the installed Python API."""

import sys

from login_client import Client


client = Client()
message = client.get_message(operation=sys.argv[1])
print(message.subject)
