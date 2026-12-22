# Multi-stage image serving either `apps.piolet.app:app` or `apps.medical.app:app`.
FROM ghcr.io/astral-sh/uv:0.9.24 AS uv_bin

FROM python:3.12-slim AS builder
COPY --from=uv_bin /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --extra postgres

FROM python:3.12-slim AS runtime
WORKDIR /app

RUN useradd --create-home --shell /usr/sbin/nologin appuser

COPY --from=builder /app/.venv /app/.venv
COPY shared ./shared
COPY apps ./apps

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PORT=8080 \
    APP_MODULE=apps.piolet.app:app

RUN mkdir -p /app/data && chown -R appuser:appuser /app/data
USER appuser

EXPOSE 8080
CMD ["sh", "-c", "exec uvicorn ${APP_MODULE} --host 0.0.0.0 --port ${PORT}"]
