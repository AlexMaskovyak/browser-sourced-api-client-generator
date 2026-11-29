#!/bin/sh
# Exercise both payroll websites in a disposable Docker container.
set -eu
cd "$(dirname "$0")/.."

image=website-client-payroll-tests
docker build --tag "$image" --file docker/Dockerfile .
docker run --rm --init --network none --shm-size=1g --cap-drop=ALL \
    --security-opt=no-new-privileges "$image" xvfb-run -a python -m pytest \
    -v --tb=short -p no:cacheprovider tests/acceptance/payroll_site
