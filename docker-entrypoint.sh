#!/bin/sh
# Roles: web (migrate, then serve), worker (notifications), backup (daily backups).
set -e

case "$1" in
  web)
    flask --app app db upgrade
    exec gunicorn --workers "${WEB_CONCURRENCY:-3}" --bind 0.0.0.0:8000 \
      --forwarded-allow-ips="*" --access-logfile - wsgi:app
    ;;
  worker)
    exec flask --app app notify-worker
    ;;
  backup)
    while true; do
      flask --app app backup-db || echo "backup failed" >&2
      sleep "${BACKUP_INTERVAL_SECONDS:-86400}"
    done
    ;;
  *)
    exec "$@"
    ;;
esac
