"""Read a GraphQL operation from an installed wheel outside its source tree."""

import json
import sys
from collections.abc import Sequence
from pathlib import Path

from fidelity_client import Client
from fidelity_client import __file__ as installed_package_file


def main(arguments: Sequence[str] | None = None) -> None:
    """Call the installed client and print its operation result as JSON.

    Args:
        arguments: API address, GraphQL operation name and variables file path.
    """
    api_address, operation_name, variables_path = sys.argv[1:] if arguments is None else arguments
    installed_location = Path(installed_package_file)
    assert installed_location.is_relative_to(Path(sys.prefix)), "The consumer must import the generated client from the clean installation."

    variables = json.loads(Path(variables_path).read_text())
    with Client(api_address) as client:
        read = client.read_status if operation_name == "ReadStatus" else client.find_record
        result = read(**variables)

    print(json.dumps(result))


if __name__ == "__main__":
    main()
