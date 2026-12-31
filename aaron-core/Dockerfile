FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONOPTIMIZE=1 \
    MALLOC_ARENA_MAX=2 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    postgresql-client \
    default-mysql-client \
    && rm -rf /var/lib/apt/lists/*

COPY aaron-core/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY aaron-core/app ./app
COPY aaron-core/static ./static
COPY perbaikan-iot/backend/perbaikan_iot ./perbaikan_iot
COPY perbaikan-iot/backend/migrations ./perbaikan_migrations
COPY perbaikan-iot/backend/alembic.ini ./perbaikan_alembic.ini

RUN mkdir -p /app/storage/repair-photos

EXPOSE 8090

HEALTHCHECK --interval=30s --timeout=10s --retries=5 --start-period=45s \
  CMD curl -fsS --max-time 6 http://127.0.0.1:8090/api/health || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8090", "--workers", "1", "--limit-concurrency", "40", "--timeout-keep-alive", "15", "--backlog", "64"]
