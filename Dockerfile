# syntax=docker/dockerfile:1
# Ein Image für Collector und Dashboard. Basis enthält Chromium passend zu Playwright 1.66.0
# (Version muss zu pyproject.toml passen – Test test_playwright_version_matches_image).
FROM mcr.microsoft.com/playwright/python:v1.66.0-noble AS base

RUN python3 -m pip install --no-cache-dir --break-system-packages uv==0.11.32

ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    TZ=Europe/Berlin \
    RMV_MONITOR_CONFIG=/config/monitor.toml \
    RMV_MONITOR_DB=/data/monitor.sqlite \
    RMV_MONITOR_DEBUG_DIR=/data/debug

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable \
 && mkdir -p /data /config /backup && chown pwuser:pwuser /data /backup

# --- Prüf-Image: Entwicklungswerkzeuge + Tests, läuft ebenfalls als Dienst-Benutzer ---
FROM base AS test
RUN uv sync --frozen --no-editable
COPY tests ./tests
COPY config ./config
COPY tools ./tools
COPY Dockerfile compose.yaml .env.beispiel ./
RUN chown -R pwuser:pwuser /app
USER pwuser
CMD ["tools/pruefen.sh"]

# --- Laufzeit-Image ---
FROM base AS runtime
ARG GIT_REV=unbekannt
LABEL org.opencontainers.image.title="rmv-monitor" org.opencontainers.image.revision=$GIT_REV
ENV RMV_MONITOR_REVISION=$GIT_REV
USER pwuser
VOLUME ["/data"]
EXPOSE 8501
CMD ["rmv-monitor", "run"]
