#!/bin/sh
# Render start command: migrate, start the Celery worker in the background, then serve.
# (The free plan has no background workers, so both run in this one container.)
set -e
cd /app
alembic upgrade head
celery -A app.workers.celery_app.celery_app worker --pool=solo --loglevel=info &
exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --proxy-headers --forwarded-allow-ips '*'
