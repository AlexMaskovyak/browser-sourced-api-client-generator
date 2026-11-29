"""Call a generated Python method with only endpoint and existing Chrome profile details."""

import json
import sys
from pathlib import Path

import native_profile_client
from native_profile_client import Client

endpoint, application, profile, installed, operation = sys.argv[1:]
assert Path(native_profile_client.__file__).is_relative_to(Path(installed))
with Client(
    endpoint,
    browser_handoff=True,
    login_url=application,
    profile_directory=profile,
    allow_writes=operation == "RenameRecord",
) as client:
    result = client.rename_record() if operation == "RenameRecord" else client.list_records()
print(json.dumps(result))
