#!/bin/sh
set -eu

if [ "$#" -gt 0 ]; then
    set -- xvfb-run -a python -m pytest -v --tb=short -p no:cacheprovider "$@"
fi

docker build --tag browser-sourced-api-client-generator-e2e --file docker/Dockerfile .
docker run --rm --init --network none --shm-size=1g --cap-drop=ALL \
    --add-host app.fixture.test:127.0.0.1 --add-host api.fixture.test:127.0.0.1 \
    --security-opt=no-new-privileges browser-sourced-api-client-generator-e2e "$@"
