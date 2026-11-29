"""Run one synthetic payroll website until interrupted, with private local credentials."""

import argparse
import json
import os
import signal
import threading
from pathlib import Path

from payroll_site import PayrollSite


def main():
    """Start the selected protocol on a Docker-accessible port and wait for termination."""
    parser = argparse.ArgumentParser(description="Serve an isolated synthetic payroll demonstration website over HTTPS.")
    parser.add_argument("--protocol", choices=("rest", "graphql"), required=True)
    parser.add_argument("--port", type=int, default=8443)
    parser.add_argument("--state-directory", type=Path, help="Private local directory for TLS files and credentials (default: /tmp/payroll-PROTOCOL).")
    arguments = parser.parse_args()
    if not 1 <= arguments.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    root = arguments.state_directory or Path(f"/tmp/payroll-{arguments.protocol}")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(root, 0o700)
    os.umask(0o077)
    site = PayrollSite(root, protocol=arguments.protocol, bind_address="0.0.0.0", port=arguments.port, trust_browser_ca=False)
    credentials_path = root / "credentials.json"
    credentials = {key: site.secrets[key] for key in ("username", "password", "code")}
    with credentials_path.open("w", encoding="utf-8") as destination:
        os.chmod(credentials_path, 0o600)
        json.dump(credentials, destination, indent=2)
        destination.write("\n")
    stopped = threading.Event()

    def stop(_signal, _frame):
        """Allow the main thread to close the listener after a normal container stop."""
        stopped.set()

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    print(f"Payroll {arguments.protocol} ready: https://localhost:{arguments.port}/app", flush=True)
    print(f"Private credentials: {credentials_path}; trust certificate: {root / 'ca.crt'}", flush=True)
    try:
        stopped.wait()
    finally:
        site.close()
        credentials_path.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
