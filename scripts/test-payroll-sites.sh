#!/bin/sh
# Test the payroll websites and the clients generated from them.
set -eu
cd "$(dirname "$0")/.."

case "$#:${1-}" in
    0:) set -- tests/acceptance/payroll_site tests/acceptance/payroll_client ;;
    1:--sites) set -- tests/acceptance/payroll_site ;;
    1:--clients) set -- tests/acceptance/payroll_client ;;
    *) echo "Usage: $0 [--sites|--clients]" >&2; exit 2 ;;
esac

image=website-client-payroll-tests
docker build --tag "$image" --file docker/Dockerfile .
docker run --rm --init --network none --shm-size=1g --cap-drop=ALL \
    --security-opt=no-new-privileges "$image" xvfb-run -a python -m pytest \
    -v --tb=short -p no:cacheprovider "$@"
