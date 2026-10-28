#!/bin/sh
# Starts the Briefcast API inside the container (the Dockerfile's CMD).
#
# On Cloud Run, Litestream runs the API as its child process and keeps the
# SQLite database copied to the Cloud Storage bucket (see litestream.yml).
# Anywhere else (e.g. `docker run` on your Mac) it just starts the API.
set -e

API="uvicorn briefcast.main:app --host 0.0.0.0 --port ${PORT}"

# Cloud Run always sets K_SERVICE; nothing else does.
if [ -z "$K_SERVICE" ]; then
    exec $API
fi

# The bucket is named briefcast-audio-<project id> (DEPLOY.md step 4b). Ask
# Cloud Run's metadata server for the project id, so no setting is needed.
# If this fails, the container stops and Cloud Run keeps the old revision.
if [ -z "$LITESTREAM_BUCKET" ]; then
    PROJECT=$(python -c "import urllib.request as u; print(u.urlopen(u.Request('http://metadata.google.internal/computeMetadata/v1/project/project-id', headers={'Metadata-Flavor': 'Google'}), timeout=5).read().decode())")
    export LITESTREAM_BUCKET="briefcast-audio-$PROJECT"
fi

# `exec` hands Cloud Run's shutdown signal to Litestream, which passes it on to
# the API, waits for it to stop, then uploads the last changes before exiting.
exec litestream replicate -config /app/litestream.yml -exec "$API"
