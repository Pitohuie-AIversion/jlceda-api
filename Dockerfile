# syntax=docker/dockerfile:1.7
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    PIP_NO_CACHE_DIR=1

# Non-root runtime account and persistent data root
RUN groupadd --system --gid 10001 jlceda \
    && useradd --system --uid 10001 --gid jlceda --home-dir /data --shell /usr/sbin/nologin jlceda \
    && mkdir -p /data/config /data/workspaces /data/logs /app \
    && chown -R jlceda:jlceda /data /app

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --upgrade pip \
    && pip install --no-cache-dir .

USER jlceda:jlceda
VOLUME ["/data"]
EXPOSE 8766

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, ssl, urllib.request; scheme='https' if os.environ.get('JLCEDA_MCP_TLS_CERT') else 'http'; ctx=ssl._create_unverified_context() if scheme=='https' else None; urllib.request.urlopen(f'{scheme}://127.0.0.1:8766/health', timeout=3, context=ctx).read()"

# Provide JLCEDA_MCP_USERS_FILE (recommended) or JLCEDA_MCP_TOKEN at runtime.
# Do NOT bake secrets or raw tokens into the image.
CMD ["jlceda", "mcp", "--http", "--host", "0.0.0.0", "--port", "8766", "--allow-remote", "--trust-proxy-headers"]
