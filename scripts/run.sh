#!/bin/bash
set -euo pipefail

: "${DJANGO_SETTINGS_MODULE:=config.settings}"
: "${DJANGO_PORT:=8333}"
: "${DJANGO_WORKERS:=4}"
: "${DJANGO_THREADS:=8}"
: "${DJANGO_TIMEOUT:=360}"
: "${DJANGO_AUTO_MAKEMIGRATIONS:=1}"

echo ">>> Bootstrapping Django (settings=${DJANGO_SETTINGS_MODULE})"

cd /doctor-performance

# Wait for DB
# For the default sqlite setup this succeeds immediately; if the project is moved to
# an external database later, the same readiness check remains valid.
echo ">>> Waiting for database..."
until python3 - <<'PY'
import os
import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", os.getenv("DJANGO_SETTINGS_MODULE", "config.settings"))
django.setup()

from django.db import connections

with connections["default"].cursor() as cursor:
    cursor.execute("SELECT 1")

print("DB OK")
PY
do
  echo "   ... retrying in 2s"
  sleep 2
done

echo ">>> Collecting static..."
python3 manage.py collectstatic --noinput

if [ "${DJANGO_AUTO_MAKEMIGRATIONS}" = "1" ]; then
  echo ">>> Creating migrations for ALL apps..."

  if ! python3 manage.py makemigrations --noinput; then
    echo ">>> makemigrations failed (possible new NON-NULL field)"
    echo ">>> continuing..."
  fi

  python3 manage.py makemigrations --merge --noinput || true
else
  echo ">>> Skipping makemigrations"
fi

echo ">>> Applying migrations..."
python3 manage.py migrate --noinput

# Warm the projection cache in the background. The heavy aggregates (/module2/*, /kpis/{uid},
# /ask/query) cost 2-30s cold against a 60s client timeout; warm they are single-digit ms.
# Backgrounded so a slow warm never delays the port from opening -- requests that arrive first
# just compute normally and populate the same keys.
if [ "${DJANGO_WARM_CACHE:=1}" = "1" ]; then
  echo ">>> Warming EDNS projection cache in the background..."
  ( python3 manage.py warm_edns_cache --quiet || echo ">>> cache warm failed (non-fatal)" ) &
fi

echo ">>> Starting Gunicorn (WSGI) on 0.0.0.0:${DJANGO_PORT} with ${DJANGO_WORKERS} workers and ${DJANGO_THREADS} threads"

exec gunicorn config.wsgi:application \
  --bind 0.0.0.0:"${DJANGO_PORT}" \
  --workers "${DJANGO_WORKERS}" \
  --threads "${DJANGO_THREADS}" \
  --timeout "${DJANGO_TIMEOUT}" \
  --access-logfile - \
  --error-logfile -
