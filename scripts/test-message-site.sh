#!/bin/sh
# Run the public client contract against a disposable site with no external network.
set -eu
cd "$(dirname "$0")/.."

case "$#:${1-}" in
    0:|1:--require-message-get) set -- tests/acceptance/message_site ;;
    1:--pagination) set -- -s tests/acceptance/message_site/test_pagination.py tests/acceptance/message_site/test_pagination_readme.py ;;
    *) echo "Usage: $0 [--require-message-get|--pagination]" >&2; exit 2 ;;
esac

image=website-client-message-site
docker build --tag "$image" --file docker/Dockerfile .
docker run --rm --init --network none --shm-size=1g --cap-drop=ALL \
    --add-host app.fixture.test:127.0.0.1 \
    --security-opt=no-new-privileges "$image" xvfb-run -a python -m pytest \
    -v --tb=short -p no:cacheprovider "$@"
