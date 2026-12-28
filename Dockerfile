# syntax=docker/dockerfile:1.7

# ---------------------------------------------------------------------------
# Stage 1: build wheels (the source tree and build toolchain never reach the
# runtime image).
# ---------------------------------------------------------------------------
FROM python:3.12-slim-bookworm AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip wheel --wheel-dir /wheels .

# ---------------------------------------------------------------------------
# Stage 2: minimal non-root runtime
# ---------------------------------------------------------------------------
FROM python:3.12-slim-bookworm

LABEL org.opencontainers.image.title="jlceda-mcp" \
      org.opencontainers.image.description="JLCEDA (EasyEDA Pro) Python API - multi-tenant Streamable HTTP MCP server"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/data \
    JLCEDA_MCP_HEALTH_PORT=8766

# Non-root runtime account (UID/GID 10001) and persistent data roots.
# /data/{config,workspaces,logs} are owned by jlceda so that Docker named
# volumes (which inherit image ownership on first use) are writable even when
# the container runs with `read_only: true` + `cap_drop: [ALL]`.
RUN groupadd --system --gid 10001 jlceda \
    && useradd --system --uid 10001 --gid jlceda --home-dir /data --shell /usr/sbin/nologin jlceda \
    && mkdir -p /data/config /data/workspaces /data/logs \
    && chown -R 10001:10001 /data \
    && chmod 0750 /data /data/config /data/workspaces /data/logs

# Application code stays root-owned (immutable at runtime).
RUN --mount=type=bind,from=builder,source=/wheels,target=/wheels \
    pip install --no-index --find-links=/wheels jlceda-api

WORKDIR /data/workspaces
USER 10001:10001
VOLUME ["/data/workspaces", "/data/logs"]
EXPOSE 8766
STOPSIGNAL SIGTERM

# Probe /health (unauthenticated, exempt from the Host allow-list).
# - Uses https (certificate verification skipped for loopback only) when
#   JLCEDA_MCP_TLS_CERT is set, otherwise http.
# - Port follows JLCEDA_MCP_HEALTH_PORT (default 8766): set it together with
#   `--port` if you override CMD.
# - Any non-2xx response or connection error makes urlopen raise -> exit 1.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import os, ssl, urllib.request as u; tls = bool(os.environ.get('JLCEDA_MCP_TLS_CERT')); port = os.environ.get('JLCEDA_MCP_HEALTH_PORT', '8766'); ctx = ssl._create_unverified_context() if tls else None; r = u.urlopen(('https' if tls else 'http') + '://127.0.0.1:' + port + '/health', timeout=3, context=ctx); raise SystemExit(0 if r.status == 200 else 1)"]

# Provide JLCEDA_MCP_USERS_FILE (recommended) or JLCEDA_MCP_TOKEN at runtime.
# Do NOT bake secrets or raw tokens into the image.
# Exec-form CMD: python is PID 1 and receives SIGTERM directly (use
# `docker run --init` / compose `init: true` to also reap child processes).
CMD ["jlceda", "mcp", "--http", "--host", "0.0.0.0", "--port", "8766", "--allow-remote", "--trust-proxy-headers"]
