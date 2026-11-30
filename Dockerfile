FROM python:3.12.16-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never \
    PATH="/app/.venv/bin:$PATH"
WORKDIR /app
RUN pip install --no-cache-dir uv==0.13.9
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-cache

RUN useradd --create-home app && chown app:app /app \
    && install -d -m 0700 -o app -g app /app/.dev-mail /app/private /app/private/catalog-ingestion /app/private/file-assets
COPY --chown=app:app . .
USER app
