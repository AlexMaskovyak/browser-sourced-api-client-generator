"""Read and print the records from the wheel installed by the sibling-host test."""

import json
import sys

from record_client import Client

records = Client().list_records(collection_id=sys.argv[1], record_kind=sys.argv[2])
print(json.dumps(records.to_dict()))
