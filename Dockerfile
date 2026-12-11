# Container image for the Briefcast API, built for Google Cloud Run.
#
# Two stages: the first installs dependencies with uv, the second copies only
# the finished virtualenv into a clean image, so uv and build caches don't
# ship. Secrets are never baked in: GEMINI_API_KEY and BRIEFCAST_API_KEYS come
# from environment variables at run time (see DEPLOY.md).

# --- Stage 1: install dependencies -------------------------------------------
FROM python:3.11-slim-bookworm AS build

# Same uv version we use locally, copied from Astral's official image.
COPY --from=ghcr.io/astral-sh/uv:0.13.6 /uv /bin/uv

# Compile .pyc files now (faster startup), copy files instead of hard-linking
# (works across Docker layers), and use the image's Python, never a download.
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# Dependencies first, in their own layer: they change rarely, so rebuilding
# after a code change reuses this (slow) step from Docker's cache.
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-dev --no-install-project

# Then our own code. LICENSE too: pyproject.toml lists it in license-files,
# and the install fails if it's missing.
COPY src ./src
COPY LICENSE ./
RUN uv sync --frozen --no-dev

# --- Stage 2: the image that actually runs ------------------------------------
FROM python:3.11-slim-bookworm

# ffmpeg is a system program (not a Python package); audio.py needs it.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# Litestream keeps the SQLite job database copied to Cloud Storage so it
# survives restarts (see litestream.yml). One static program, copied from the
# official image, pinned like uv above.
COPY --from=litestream/litestream:0.5.17 /usr/local/bin/litestream /usr/local/bin/litestream

# Run as a normal user, not root, so a bug can do less damage.
RUN useradd --create-home --uid 1000 briefcast
WORKDIR /app
COPY --from=build --chown=briefcast:briefcast /app /app
COPY start.sh litestream.yml ./
RUN mkdir -p output data && chown briefcast:briefcast output data
USER briefcast

# Use the virtualenv's Python and programs. PYTHONUNBUFFERED makes log lines
# show up in Cloud Run's logs right away.
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 PORT=8080

# Cloud Run tells the app which port to use in $PORT (8080 by default).
# 0.0.0.0 means "accept connections from outside the container", which is
# needed for Cloud Run to reach it; it's only reachable through Cloud Run.
# One process only: the job queue lives in memory (see jobs.py).
# start.sh runs uvicorn, wrapped in Litestream when on Cloud Run. Run through
# `sh` so the file doesn't need its executable bit set.
CMD ["sh", "/app/start.sh"]
