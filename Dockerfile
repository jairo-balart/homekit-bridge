# syntax=docker/dockerfile:1

# ---------------------------------------------------------------------------
# Base image pinned by digest for tamper-evident, largely reproducible builds.
# Tag at time of pinning: python:3.12-slim-bookworm
# Refresh with:
#   docker buildx imagetools inspect python:3.12-slim-bookworm
# ---------------------------------------------------------------------------
FROM python@sha256:d50fb7611f86d04a3b0471b46d7557818d88983fc3136726336b2a4c657aa30b AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# tzdata lets the TZ environment variable produce correct local timestamps.
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

# ---------------------------------------------------------------------------
# Builder: install dependencies into an isolated prefix.
# ---------------------------------------------------------------------------
FROM base AS builder

WORKDIR /build

COPY requirements.lock build-requirements.lock ./
# Install the pinned, hash-locked build backend first (the slim base image ships
# no setuptools), then the runtime dependencies. Both are hash-verified.
RUN pip install --no-cache-dir --require-hashes -r build-requirements.lock
RUN pip install --no-cache-dir --prefix=/install --require-hashes -r requirements.lock

COPY pyproject.toml README.md LICENSE ./
COPY hbridge ./hbridge
# ``--no-build-isolation`` builds against the hash-locked setuptools/wheel
# installed above instead of fetching an unpinned build backend from PyPI,
# keeping the Python build inputs pinned and tamper-evident. (The apt ``tzdata``
# package above is not hash-pinned, so the final image is reproducible only up
# to the Debian package repository state at build time.)
RUN pip install --no-cache-dir --prefix=/install --no-deps --no-build-isolation .

# ---------------------------------------------------------------------------
# Runtime: minimal image running as an unprivileged user.
# ---------------------------------------------------------------------------
FROM base AS runtime

LABEL org.opencontainers.image.title="homekit-bridge" \
      org.opencontainers.image.description="HomeKit bridge in Python (Visonic PowerMaster plugin)" \
      org.opencontainers.image.source="https://github.com/jairo-balart/homekit-bridge" \
      org.opencontainers.image.licenses="MIT"

# Non-root runtime user; /app/data is the only writable path it needs.
RUN groupadd --system --gid 10001 hbridge \
    && useradd --system --uid 10001 --gid hbridge --home-dir /app --no-create-home hbridge \
    && mkdir -p /app/data \
    && chown -R hbridge:hbridge /app

COPY --from=builder /install /usr/local

WORKDIR /app

USER hbridge

# HomeKit accessory (HAP) port. Override with HB_HEALTHCHECK_PORT if you change
# the 'port' setting in config.yaml.
ENV HB_HEALTHCHECK_PORT=51826
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-m", "hbridge.healthcheck"]

ENTRYPOINT ["python", "-m", "hbridge"]
CMD ["config.yaml"]
