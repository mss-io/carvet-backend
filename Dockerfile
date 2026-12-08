# python:3.14-slim, pinned by digest (tag: 3.14-slim)
FROM python:3.14-slim@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604

# libgomp1: OpenMP runtime for XGBoost
RUN apt-get update \
    && apt-get install --no-install-recommends -y libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# uv 0.13.10 is the version that wrote uv.lock
COPY --from=ghcr.io/astral-sh/uv:0.13.10 /uv /usr/local/bin/uv

# The container runs read-only with only /tmp writable, so uv must not write elsewhere.
ENV UV_PYTHON_DOWNLOADS=never \
    UV_CACHE_DIR=/tmp/uv-cache \
    UV_LINK_MODE=copy \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# Dependencies first, so this layer is cached until the lock changes.
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --locked --no-dev --no-install-project

COPY app ./app
COPY models ./models
COPY migrations ./migrations
COPY scripts ./scripts

RUN useradd --system --uid 10001 --no-create-home carvet
USER carvet

EXPOSE 8000 9000
CMD ["uv", "run", "--no-sync", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--proxy-headers", "--no-access-log"]
