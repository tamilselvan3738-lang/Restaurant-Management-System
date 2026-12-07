#!/bin/sh
set -e

# Apply all pending Django database migrations before starting the web server.
# Retries briefly in case PostgreSQL is still starting up.
ATTEMPTS=0
MAX_ATTEMPTS=10
until python manage.py migrate --noinput; do
    ATTEMPTS=$((ATTEMPTS + 1))
    if [ "$ATTEMPTS" -ge "$MAX_ATTEMPTS" ]; then
        echo "[ENTRYPOINT ERROR] Database migration failed after $MAX_ATTEMPTS attempts." >&2
        exit 1
    fi
    echo "[ENTRYPOINT] Waiting for database to apply migrations (attempt $ATTEMPTS/$MAX_ATTEMPTS)..."
    sleep 2
done

python -c "import os, django; os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'restaurant_management.settings'); django.setup(); from restaurant_management.db_bootstrap import ensure_database_ready; ensure_database_ready()"

exec "$@"
